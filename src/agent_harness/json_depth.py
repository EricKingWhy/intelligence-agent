"""JSON 容器嵌套深度的非递归计数与产品配额（issue #1745）。

## 为什么放在中性顶层模块

原实现是 `agent_harness.web.wire_safety.json_container_depth`（#562 RL-04），只服务
HTTP/WS 入站请求。`skills.inspection` / `mcp_precheck` / `plugin_inspection` /
`skills.package_manager` 的包内 JSON 解析点同样需要**版本无关**的深度上限：CPython
3.13 的 `json.loads` 在约 10k 层抛 `RecursionError`，3.14 移除 `Py_C_RECURSION_LIMIT`
后 65k 层内照样解析成功（本票实测），只靠解析器异常会让同一份输入在不同版本落到
不同错误分支。把解析前的显式配额放到既不属于 `web` 也不属于 `skills`/`plugins`
的中性模块，四处解析点复用同一份非递归实现（`web.wire_safety` 也改为从这里导入，
对外符号不变）。

**不新写第二份解析器**：本模块不做 JSON 解析、不递归，只数 `{`/`[` 的容器层数，对
任意输入都是全函数，绝不 `RecursionError`。100 的配额远低于两个版本各自的解析器
递归上限（3.13 实测 9,998；3.14 实测 65,159），所以它在解析器爆栈之前稳定触发；
解析点的 `except RecursionError` 保留为最后防线（解析器上限更低时仍不裸崩）。
"""

from __future__ import annotations

#: 包内 JSON 清单/描述的产品嵌套深度上限。**独立于** `web.wire_safety.BODY_MAX_DEPTH`：
#: 前者是包内 JSON 清单/描述的解析前配额，后者是 HTTP/WS 入站请求体契约（各自演进、
#: 不要求相等；两处都取 100 只因同一默认依据——protobuf 默认深度 / 2026-10-03 拍板，#1745
#: 每题单独定值，改一处不改另一处）。正常 package.json / mcp.json / install manifest
#: 深度是个位数，100 层只拦恶意构造。
MAX_JSON_DEPTH = 100

_OPEN_BYTES = frozenset(b"{[")
_CLOSE_BYTES = frozenset(b"}]")


def json_container_depth(raw: bytes | str) -> int:
    """一次性、非递归、字符串感知地数出 JSON 容器（object/array）的最大嵌套深度。

    - 最外层容器记 1：``{"a":1}`` → 1；``{"a":{"b":1}}`` → 2；
      ``{"n":[[0]]}`` → 3；空输入 / 标量 → 0。
    - 字符串内与反斜杠转义后的字符不计：``{"a":"[{["}`` → 1。
    - 不配对的多余闭合不计成负（``{"a":}}}`` → 1）。

    **不做 JSON 解析、不递归**——对任意输入都是全函数，绝不 ``RecursionError``。
    ``str`` 输入按 UTF-8 编成字节后计数（非 ASCII 字节不参与 ``{ [ } ]`` 判定）。
    """
    if isinstance(raw, str):
        raw = raw.encode("utf-8", "surrogatepass")
    depth = 0
    deepest = 0
    in_string = False
    escaped = False
    for byte in raw:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:  # backslash
                escaped = True
            elif byte == 0x22:  # double quote
                in_string = False
            continue
        if byte == 0x22:
            in_string = True
        elif byte in _OPEN_BYTES:
            depth += 1
            deepest = max(deepest, depth)
        elif byte in _CLOSE_BYTES and depth > 0:
            depth -= 1
    return deepest
