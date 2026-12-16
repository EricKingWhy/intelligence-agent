"""S3 SDK 边界测试与 Fake/S3 共用契约。"""

import ast
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_harness.config import Settings
from agent_harness.storage.artifact import FakeArtifactStore
from agent_harness.storage.s3_artifact import S3ArtifactStore


@pytest.fixture
def s3_sdk(monkeypatch):
    pytest.importorskip("botocore")
    objects = {}
    client = AsyncMock()

    async def put_object(**kwargs):
        objects[kwargs["Key"]] = kwargs

    async def get_object(**kwargs):
        obj = objects[kwargs["Key"]]
        body = AsyncMock()
        body.read.return_value = obj["Body"]
        body.__aenter__.return_value = body
        client.last_body = body
        return {"Body": body, "Metadata": obj["Metadata"], "ContentType": obj["ContentType"]}

    client.put_object.side_effect = put_object
    client.get_object.side_effect = get_object
    client.__aenter__.return_value = client
    sdk_session = Mock()
    sdk_session.client.return_value = client
    monkeypatch.setitem(sys.modules, "aioboto3", SimpleNamespace(Session=lambda: sdk_session))
    return sdk_session, client, objects


def settings():
    return Settings(
        _env_file=None, artifact_store_endpoint="https://s3.example.test",
        artifact_store_bucket="test-bucket", artifact_store_region="cn-east-1",
        artifact_store_access_key="test-access", artifact_store_secret_key="test-secret",
    )


@pytest.mark.asyncio
async def test_s3_roundtrip_survives_new_provider_instance(s3_sdk):
    sdk_session, client, objects = s3_sdk
    store = S3ArtifactStore(settings(), session_id="s1")
    saved = await store.save("s1", "第一行\nsecond", mime_type="text/plain",
                             source_tool="bash", tool_call_id="c1")
    obj = objects[f"s1/{saved.artifact_id}"]
    assert obj["Bucket"] == "test-bucket"
    assert obj["Body"] == "第一行\nsecond".encode()
    assert saved.content is None
    loaded = await S3ArtifactStore(settings(), session_id="s1").load(saved.artifact_id)
    assert loaded.model_copy(update={"content": None}) == saved
    assert loaded.content == "第一行\nsecond"
    assert sdk_session.client.call_args.kwargs["endpoint_url"] == "https://s3.example.test"
    assert sdk_session.client.call_args.kwargs["aws_secret_access_key"] == "test-secret"
    assert sdk_session.client.call_args.kwargs["region_name"] == "cn-east-1"
    assert sdk_session.client.call_args.kwargs["config"].signature_version == "s3v4"
    assert sdk_session.client.call_args.kwargs["config"].s3 == {"addressing_style": "path"}
    client.get_object.assert_awaited_once_with(Bucket="test-bucket", Key=f"s1/{saved.artifact_id}")
    client.last_body.__aexit__.assert_awaited_once()
    assert client.__aexit__.await_count == 2


@pytest.fixture(params=["fake", "s3"])
def store(request, s3_sdk):
    return (FakeArtifactStore() if request.param == "fake" else
            S3ArtifactStore(settings(), session_id="s1"))


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["", "first\n中文\nlast\n"])
async def test_provider_save_load_contract(store, content):
    saved = await store.save("s1", content, mime_type="text/plain",
                             source_tool="工具", tool_call_id="c1")
    loaded = await store.load(saved.artifact_id)
    assert loaded.content == content
    assert loaded.size == len(content.encode())
    assert loaded.model_copy(update={"content": None}) == saved
    duplicate = await store.save("s1", content, mime_type="text/plain",
                                 source_tool="read", tool_call_id="c2")
    assert duplicate.artifact_id == saved.artifact_id
    assert (await store.load(saved.artifact_id)).tool_call_id == "c2"


@pytest.mark.asyncio
async def test_provider_inspect_contract(store):
    saved = await store.save("s1", "first\nneedle\nlast needle", mime_type="text/plain",
                             source_tool="bash", tool_call_id="c1")
    ranged = await store.inspect(saved.artifact_id, start_line=2, end_line=2)
    assert ranged.lines == [{"line_number": 2, "text": "needle"}]
    assert ranged.total_lines == 3 and not ranged.truncated
    selected = await store.inspect(saved.artifact_id, keyword="needle", max_lines=1)
    assert selected.lines == [{"line_number": 2, "text": "needle"}]
    assert selected.truncated and selected.returned_lines == 1


@pytest.mark.asyncio
async def test_s3_missing_key_maps_to_contract_error_but_access_denied_propagates(s3_sdk):
    from botocore.exceptions import ClientError

    _, client, _ = s3_sdk
    store = S3ArtifactStore(settings(), session_id="s1")
    client.get_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
    with pytest.raises(KeyError):
        await store.load("0" * 16)
    client.get_object.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
    with pytest.raises(ClientError):
        await store.load("0" * 16)


@pytest.mark.asyncio
async def test_session_namespace_cannot_be_changed_or_traversed(s3_sdk):
    _, client, _ = s3_sdk
    store = S3ArtifactStore(settings(), session_id="s1")
    with pytest.raises(ValueError):
        await store.save("s2", "data", mime_type="text/plain", source_tool="bash", tool_call_id="c")
    with pytest.raises(KeyError):
        await store.load("../s2/0123456789abcdef")
    with pytest.raises(ValueError):
        S3ArtifactStore(settings(), session_id="../s2")
    client.put_object.assert_not_awaited()
    client.get_object.assert_not_awaited()


@pytest.mark.asyncio
async def test_upload_failure_propagates_without_returning_artifact(s3_sdk):
    _, client, _ = s3_sdk
    client.put_object.side_effect = ConnectionError("offline")
    with pytest.raises(ConnectionError):
        await S3ArtifactStore(settings(), session_id="s1").save(
            "s1", "data", mime_type="text/plain", source_tool="bash", tool_call_id="c",
        )
    client.__aexit__.assert_awaited_once()


def test_optional_sdk_missing_has_actionable_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "aioboto3", None)
    with pytest.raises(RuntimeError, match="intelligence-agent\\[artifact\\]"):
        S3ArtifactStore(settings(), session_id="s1")


# ── #1724：artifact user metadata 体积上限常量与超限错误码 ──

_FIXED_NOW = datetime(2026, 12, 2, 17, 48, 20, tzinfo=UTC)
_FIXED_CREATED_AT = "2026-12-02T17:48:20.000+00:00"
_METADATA_HEADER = "x-amz-meta-artifact"


def _freeze_now(monkeypatch):
    from agent_harness.storage import s3_artifact

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return _FIXED_NOW

    monkeypatch.setattr(s3_artifact, "datetime", FixedDateTime)


def _metadata_payload(
    session_id: str,
    content: str,
    *,
    source_tool: str,
    tool_call_id: str,
    mime_type: str = "text/plain",
) -> str:
    from agent_harness.storage.artifact import Artifact, compute_artifact_id

    artifact = Artifact(
        artifact_id=compute_artifact_id(content),
        session_id=session_id,
        size=len(content.encode("utf-8")),
        mime_type=mime_type,
        source_tool=source_tool,
        tool_call_id=tool_call_id,
        created_at=_FIXED_CREATED_AT,
    )
    return json.dumps(
        artifact.model_dump(exclude={"content"}), ensure_ascii=True
    )


def _call_id_and_payload_for_value_bytes(
    target_value_bytes: int,
    *,
    session_id: str = "session-1542sz",
    content: str = "abcde",
    source_tool: str = "bash",
    call_id_prefix: str = "",
) -> tuple[str, str]:
    base = len(
        _metadata_payload(
            session_id, content, source_tool=source_tool,
            tool_call_id=call_id_prefix,
        ).encode("utf-8")
    )
    call_id = call_id_prefix + "x" * (target_value_bytes - base)
    payload = _metadata_payload(
        session_id, content, source_tool=source_tool, tool_call_id=call_id
    )
    assert len(payload.encode("utf-8")) == target_value_bytes
    return call_id, payload


def test_metadata_limit_constant_single_definition_with_documented_basis():
    from agent_harness.storage import s3_artifact

    assert s3_artifact.ARTIFACT_METADATA_MAX_BYTES == 2048
    assert s3_artifact._ARTIFACT_METADATA_KEY == "artifact"
    assert s3_artifact._ARTIFACT_METADATA_HEADER == "x-amz-meta-artifact"
    assert len(s3_artifact._ARTIFACT_METADATA_HEADER) == 19
    source = Path(s3_artifact.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    definitions = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name)
            and target.id == "ARTIFACT_METADATA_MAX_BYTES"
            for target in node.targets
        )
    ]
    assert len(definitions) == 1, "上限常量必须有且只有一个模块级定义处"
    literal_2048 = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value == 2048
    ]
    assert len(literal_2048) == 1, "2048 只允许出现在常量定义处，校验必须引用常量"
    # 实测分界数字（#1542 §6）与头名字面量是结构化事实：改写注释措辞不该红，
    # 但删掉/改错这两个数字或头名必须红。
    assert "2029" in source and "2030" in source
    # 键名字面量只允许出现在 `_ARTIFACT_METADATA_KEY` 定义处，计长与发送共用同一来源。
    artifact_literals = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value == "artifact"
    ]
    assert len(artifact_literals) == 1, "metadata 键名只允许在常量处出现一次字面量"
    header_prefix_literals = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value == "x-amz-meta-"
    ]
    assert len(header_prefix_literals) == 1, "头名前缀字面量只允许在常量定义处出现一次"
    header_def = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name)
            and target.id == "_ARTIFACT_METADATA_HEADER"
            for target in node.targets
        )
    ]
    assert len(header_def) == 1, "头名常量必须有且只有一个模块级定义处"
    metadata_dicts = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.keyword)
        and node.arg == "Metadata"
        and isinstance(node.value, ast.Dict)
        and len(node.value.keys) == 1
        and isinstance(node.value.keys[0], ast.Name)
        and node.value.keys[0].id == "_ARTIFACT_METADATA_KEY"
    ]
    assert len(metadata_dicts) == 1, "发送 Metadata 必须引用 _ARTIFACT_METADATA_KEY"
    save_defs = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "save"
    ]
    assert len(save_defs) == 1, "save 方法必须有且只有一个定义"
    metadata_bytes_assignments = [
        node
        for node in save_defs[0].body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "metadata_bytes"
            for target in node.targets
        )
    ]
    assert len(metadata_bytes_assignments) == 1, "save 内 metadata_bytes 必须且只能赋值一次"
    header_len_calls = [
        node
        for node in ast.walk(metadata_bytes_assignments[0].value)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "len"
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "_ARTIFACT_METADATA_HEADER"
    ]
    assert len(header_len_calls) == 1, "计长必须引用 _ARTIFACT_METADATA_HEADER"


@pytest.mark.asyncio
async def test_metadata_value_2029_bytes_is_accepted_at_limit(s3_sdk, monkeypatch):
    from agent_harness.storage.s3_artifact import ARTIFACT_METADATA_MAX_BYTES

    _sdk_session, client, objects = s3_sdk
    _freeze_now(monkeypatch)
    call_id, payload = _call_id_and_payload_for_value_bytes(2029)
    assert (
        len(_METADATA_HEADER) + len(payload.encode("utf-8"))
        == ARTIFACT_METADATA_MAX_BYTES
        == 2048
    )
    store = S3ArtifactStore(settings(), session_id="session-1542sz")
    saved = await store.save(
        "session-1542sz",
        "abcde",
        mime_type="text/plain",
        source_tool="bash",
        tool_call_id=call_id,
    )
    stored = objects[f"session-1542sz/{saved.artifact_id}"]["Metadata"]["artifact"]
    assert stored == payload
    assert len(_METADATA_HEADER) + len(stored.encode("utf-8")) == 2048
    client.put_object.assert_awaited_once()


def _rejected_case_inputs(case: str) -> tuple[str, str, str, str, str]:
    """(session_id, content, source_tool, tool_call_id, expected_payload)"""
    if case == "exact_2030":
        call_id, payload = _call_id_and_payload_for_value_bytes(2030)
        return "session-1542sz", "abcde", "bash", call_id, payload
    if case == "arbitrary_oversized":
        call_id = "x" * 2000
        payload = _metadata_payload(
            "s1", "abcde", source_tool="bash", tool_call_id=call_id
        )
        return "s1", "abcde", "bash", call_id, payload
    if case == "oversized_source_tool":
        source_tool = "tool-" + "x" * 2000
        payload = _metadata_payload(
            "session-1542sz", "abcde", source_tool=source_tool, tool_call_id="c1"
        )
        return "session-1542sz", "abcde", source_tool, "c1", payload
    raise AssertionError(case)


async def _assert_rejected_before_request(
    s3_sdk, monkeypatch, case: str,
) -> None:
    from agent_harness.storage.s3_artifact import (
        ARTIFACT_METADATA_MAX_BYTES,
        ArtifactMetadataTooLargeError,
    )

    sdk_session, client, objects = s3_sdk
    _freeze_now(monkeypatch)
    session_id, content, source_tool, call_id, payload = _rejected_case_inputs(case)
    total = len(_METADATA_HEADER) + len(payload.encode("utf-8"))
    assert total > ARTIFACT_METADATA_MAX_BYTES
    if case == "exact_2030":
        assert total == 2049
    store = S3ArtifactStore(settings(), session_id=session_id)
    with pytest.raises(ArtifactMetadataTooLargeError) as excinfo:
        await store.save(
            session_id,
            content,
            mime_type="text/plain",
            source_tool=source_tool,
            tool_call_id=call_id,
        )
    assert isinstance(excinfo.value, RuntimeError)
    message = str(excinfo.value)
    assert str(total) in message and "2048" in message
    sdk_session.client.assert_not_called()
    client.put_object.assert_not_awaited()
    assert objects == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["exact_2030", "arbitrary_oversized", "oversized_source_tool"],
)
async def test_metadata_over_limit_is_rejected_before_request(s3_sdk, monkeypatch, case):
    await _assert_rejected_before_request(s3_sdk, monkeypatch, case)


@pytest.mark.asyncio
@pytest.mark.parametrize("target_value_bytes", [2029, 2030])
async def test_non_ascii_metadata_boundary_uses_ascii_escaped_bytes(
    s3_sdk, monkeypatch, target_value_bytes,
):
    """非 ASCII（中文/emoji）按 ensure_ascii=True 的 \\uXXXX 转义计长。"""
    from agent_harness.storage.s3_artifact import ArtifactMetadataTooLargeError

    sdk_session, client, objects = s3_sdk
    _freeze_now(monkeypatch)
    call_id, payload = _call_id_and_payload_for_value_bytes(
        target_value_bytes, call_id_prefix="中文😀",
    )
    assert "\\u4e2d" in payload and "\\ud83d" in payload
    assert len(_METADATA_HEADER) + len(payload.encode("utf-8")) == (
        2048 if target_value_bytes == 2029 else 2049
    )
    store = S3ArtifactStore(settings(), session_id="session-1542sz")
    if target_value_bytes == 2029:
        saved = await store.save(
            "session-1542sz", "abcde", mime_type="text/plain",
            source_tool="bash", tool_call_id=call_id,
        )
        stored = objects[f"session-1542sz/{saved.artifact_id}"]["Metadata"]["artifact"]
        assert stored == payload
        client.put_object.assert_awaited_once()
    else:
        with pytest.raises(ArtifactMetadataTooLargeError) as excinfo:
            await store.save(
                "session-1542sz", "abcde", mime_type="text/plain",
                source_tool="bash", tool_call_id=call_id,
            )
        assert "2049" in str(excinfo.value) and "2048" in str(excinfo.value)
        sdk_session.client.assert_not_called()
        client.put_object.assert_not_awaited()
        assert objects == {}


@pytest.mark.asyncio
async def test_short_tool_call_id_metadata_payload_is_unchanged(s3_sdk, monkeypatch):
    from agent_harness.storage.s3_artifact import ARTIFACT_METADATA_MAX_BYTES

    _sdk_session, client, objects = s3_sdk
    _freeze_now(monkeypatch)
    store = S3ArtifactStore(settings(), session_id="s1")
    saved = await store.save(
        "s1", "abcde", mime_type="text/plain", source_tool="bash",
        tool_call_id="c1",
    )
    expected = _metadata_payload(
        "s1", "abcde", source_tool="bash", tool_call_id="c1"
    )
    stored = objects[f"s1/{saved.artifact_id}"]["Metadata"]["artifact"]
    assert stored == expected
    assert len(_METADATA_HEADER) + len(stored.encode("utf-8")) <= ARTIFACT_METADATA_MAX_BYTES
    client.put_object.assert_awaited_once()
