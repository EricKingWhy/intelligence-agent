"""S3 ArtifactStore（七牛云 Kodo S3 兼容）；SDK 仅在构造 Provider 时加载。

#933 M-01：**字节路径不再按会话命名空间寻址**——字节对象落全局内容寻址根，
本会话另存一份回执对象作为归属事实（字节契约见 `storage/remote_byte_store.py` 的
`RemoteByteStoreMixin`）。文本路径
（`{session_id}/{artifact_id}`）语义一字未动，仍是会话命名空间。
"""

import importlib
import json
from datetime import UTC, datetime

from pydantic import ValidationError

from agent_harness.config import Settings
from agent_harness.storage.artifact import (
    ARTIFACT_ID_PATTERN,
    SESSION_KEY_PATTERN,
    Artifact,
    ArtifactSlice,
    ArtifactStore,
    compute_artifact_id,
    slice_artifact,
)
from agent_harness.storage.remote_byte_store import RemoteByteStoreMixin

#: artifact user metadata 的键名；发送时 boto3 映射为 `x-amz-meta-<key>` 头，
#: 计长与 `put_object(..., Metadata=...)` 共用这一份定义。
_ARTIFACT_METADATA_KEY = "artifact"
#: 发送头名（`x-amz-meta-` + 键名），19 B，计入下面公式。
_ARTIFACT_METADATA_HEADER = "x-amz-meta-" + _ARTIFACT_METADATA_KEY

#: 单个 user metadata 头（键名 + JSON 值）的字节上限。依据：AWS S3 文档口径
#: "user-defined metadata ≤ 2KB，按每个键和值的 UTF-8 字节数之和计"（PUT 头
#: ≤8KB）；真实 MinIO 实测（#1542 §6，session_id=session-1542sz / content="abcde"）
#: 序列化值 2029 B 接受、2030 B 拒（MetadataTooLarge）。头名 x-amz-meta-artifact
#: 占 19 B（`_ARTIFACT_METADATA_HEADER`），故 19 + 2029 = 2048（值侧 ≤2029 B，
#: 边界含端点）。计算口径：
#: len(_ARTIFACT_METADATA_HEADER) + len(json.dumps(
#: artifact.model_dump(exclude={"content"}), ensure_ascii=True).encode("utf-8"))
#: <= ARTIFACT_METADATA_MAX_BYTES。
ARTIFACT_METADATA_MAX_BYTES = 2048


class ArtifactMetadataTooLargeError(RuntimeError):
    """Artifact user metadata 超过对象存储服务端可接受大小，在发请求前抛出。

    metadata JSON（含头名）超限时不截断 tool_call_id/source_tool（截断会伪造归属），
    交上层按 fail-open/fail-closed 决定保留原文或报错。
    """


class S3ArtifactStore(RemoteByteStoreMixin, ArtifactStore):
    """绑定 Session 命名空间，无需内存索引即可恢复 artifact_id 的 key。

    **文本** artifact 的 key 是 `{session_id}/{artifact_id}`（会话命名空间，未变）；
    **字节** artifact 走全局内容寻址 + 会话回执（#933 M-01，见 `RemoteByteStoreMixin`）。
    """

    def __init__(self, settings: Settings, *, session_id: str) -> None:
        # 键段形态用共享定义（`storage/artifact.py`）：这条规则三个 Provider 与
        # session 层共用一份，各写一个正则字面量迟早漂移（#192 审查发现这里曾是第二份）。
        if not SESSION_KEY_PATTERN.fullmatch(session_id):
            raise ValueError("session_id must be a single safe key segment")
        # SecretStr('') 为 falsy（truthiness 基于密钥值长度）："是否已配置"
        # 判断可直接用字段本身（与 str 时代语义一致）。
        access_key = settings.artifact_store_access_key.get_secret_value()
        secret_key = settings.artifact_store_secret_key.get_secret_value()
        if not all((settings.artifact_store_endpoint, settings.artifact_store_bucket,
                    access_key, secret_key,
                    settings.artifact_store_region)):
            raise ValueError("S3ArtifactStore requires artifact_store_* configuration")
        try:
            sdk = importlib.import_module("aioboto3")
        except ModuleNotFoundError as error:
            raise RuntimeError("S3ArtifactStore requires pip install 'intelligence-agent[artifact]'") from error
        self._sdk_session = sdk.Session()
        self._client_error = importlib.import_module("botocore.exceptions").ClientError
        config_type = importlib.import_module("botocore.config").Config
        self._session_id = session_id
        self._bucket = settings.artifact_store_bucket
        self._client_kwargs = {
            "endpoint_url": settings.artifact_store_endpoint,
            "region_name": settings.artifact_store_region,
            "aws_access_key_id": access_key,
            "aws_secret_access_key": secret_key,
            "config": config_type(signature_version="s3v4", s3={"addressing_style": "path"}),
        }

    async def save(
        self, session_id: str, content: str, *, mime_type: str,
        source_tool: str, tool_call_id: str,
    ) -> Artifact:
        if session_id != self._session_id:
            raise ValueError("save session_id must match the store namespace")
        body = content.encode("utf-8")
        artifact = Artifact(
            artifact_id=compute_artifact_id(content), session_id=session_id,
            size=len(body), mime_type=mime_type, source_tool=source_tool,
            tool_call_id=tool_call_id,
            created_at=datetime.now(UTC).isoformat(timespec="milliseconds"),
        )
        metadata_json = json.dumps(
            artifact.model_dump(exclude={"content"}), ensure_ascii=True
        )
        metadata_bytes = (
            len(_ARTIFACT_METADATA_HEADER) + len(metadata_json.encode("utf-8"))
        )
        if metadata_bytes > ARTIFACT_METADATA_MAX_BYTES:
            raise ArtifactMetadataTooLargeError(
                f"Artifact user metadata is {metadata_bytes} bytes, "
                f"exceeds the {ARTIFACT_METADATA_MAX_BYTES} byte limit"
            )
        async with self._sdk_session.client("s3", **self._client_kwargs) as client:
            await client.put_object(
                Bucket=self._bucket, Key=f"{session_id}/{artifact.artifact_id}",
                Body=body, ContentType=mime_type,
                Metadata={_ARTIFACT_METADATA_KEY: metadata_json},
            )
        return artifact

    async def load(self, artifact_id: str) -> Artifact:
        if not ARTIFACT_ID_PATTERN.fullmatch(artifact_id):
            raise KeyError(f"Artifact '{artifact_id}' does not exist")
        async with self._sdk_session.client("s3", **self._client_kwargs) as client:
            try:
                response = await client.get_object(
                    Bucket=self._bucket, Key=f"{self._session_id}/{artifact_id}",
                )
            except self._client_error as error:
                if error.response.get("Error", {}).get("Code") == "NoSuchKey":
                    raise KeyError(f"Artifact '{artifact_id}' does not exist") from error
                raise
            async with response["Body"] as stream:
                body = await stream.read()
        # 顺序：先解元数据，再 decode 并做内容哈希自证。这几步的失败都收敛成
        # KeyError（与 id 非法/对象缺失同一契约），不让 UnicodeDecodeError /
        # pydantic ValidationError 逃到 Web 层变成 500（#1723）。
        #
        # 元数据缺失/损坏是**合法的服务端状态**（别的写入方没发 user metadata：MinIO
        # 适配器写的对象被本适配器读；或对象被带外改写），但它不在契约内——裸
        # `KeyError('artifact')` 与 pydantic `ValidationError` 会让 Web 层分别显示
        # "不存在"与 500（#1723）。这里统一映射成与 not-found 同形的错误契约。
        metadata_json = (response.get("Metadata") or {}).get(_ARTIFACT_METADATA_KEY)
        try:
            artifact = Artifact.model_validate_json(metadata_json or "")
        except ValidationError as error:
            raise KeyError(
                f"Artifact '{artifact_id}' metadata is missing or corrupted "
                "(object has no user metadata, or it was modified out-of-band)"
            ) from error
        try:
            content = body.decode("utf-8")
        except UnicodeDecodeError as error:
            raise KeyError(
                f"Artifact '{artifact_id}' is not valid UTF-8 "
                "(object modified or corrupted out-of-band)"
            ) from error
        # 内容寻址自验证：artifact_id 就是 sha256(content)[:16]，读回时重算比对。
        # S3 对象可能被带外覆盖/截断——静默把错误内容当 artifact 交给模型违背
        # "内容寻址 = id 可验证"的承诺（不验证的 hash 只是摆设）。
        if compute_artifact_id(content) != artifact_id:
            raise KeyError(
                f"Artifact '{artifact_id}' content hash mismatch "
                "(object modified or corrupted out-of-band)"
            )
        return artifact.model_copy(update={"content": content})

    async def inspect(
        self, artifact_id: str, *, start_line: int | None = None,
        end_line: int | None = None, keyword: str | None = None, max_lines: int = 200,
        max_chars_per_line: int = 2000,
    ) -> ArtifactSlice:
        artifact = await self.load(artifact_id)
        assert artifact.content is not None
        return slice_artifact(
            artifact_id,
            artifact.content,
            start_line=start_line,
            end_line=end_line,
            keyword=keyword,
            max_lines=max_lines,
            max_chars_per_line=max_chars_per_line,
        )
