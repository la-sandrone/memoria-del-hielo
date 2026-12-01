"""工具面契约：首行带签名且 ≤160、空参数回用法卡。

由来（2026-12-01）：PTC 呈现下模型看不到 inputSchema，只看得到**描述首行**
（按需加载目录也只取首行、截 160 字符）。而 2026-11-30 的事故是"忘了传 tags"导致
一次"库里没有原神剧情库"的假否定 —— 参数面必须自己会喊。
"""
from __future__ import annotations

import asyncio

import pytest


@pytest.fixture(scope="module")
def server():
    from src import mcp_server  # noqa: PLC0415
    return mcp_server


def _tools(server):
    return sorted(asyncio.run(server.mcp.list_tools()), key=lambda t: t.name)


def test_first_line_has_signature_and_fits_catalog(server):
    for tool in _tools(server):
        first = (tool.description or "").split("\n")[0].strip()
        assert first.startswith(tool.name + "("), f"{tool.name} 首行没带签名: {first[:60]}"
        assert "→" in first, f"{tool.name} 首行缺 →"
        assert len(first) <= 160, f"{tool.name} 首行 {len(first)} 字符，超目录上限"


def _call(server, name, args):
    from mcp.types import TextContent  # noqa: PLC0415

    out = asyncio.run(server.mcp.call_tool(name, args))
    assert isinstance(out[0], TextContent)
    return out[0].text


def test_empty_query_returns_usage_card(server):
    out = _call(server, "search_docs", {"query": ""})
    assert "[E_ARGS]" in out and "用法:" in out, out[:200]
    assert "find_books" in out, "用法卡里应该列出兄弟工具"


def test_unknown_argument_returns_usage_card(server):
    """FastMCP 时代这里只会抛 Extra inputs are not permitted —— 没有信息量。"""
    out = _call(server, "search_docs", {"query": "x", "bogus": 1})
    assert "[E_ARGS]" in out and "多余 bogus" in out, out[:200]


def test_wrong_type_returns_usage_card(server):
    out = _call(server, "search_docs", {"query": "x", "tags": ["a"]})
    assert "参数类型不对" in out, out[:200]


def test_empty_guid_returns_usage_card(server):
    out = _call(server, "read_book_chunk", {"book_guid": "", "chunk_seq": 0})
    assert "[E_ARGS]" in out and "用法:" in out, out[:200]


def test_missing_required_reaches_our_card(server):
    """缺必填**必须**走到我们的用法卡 —— 所以 schema 里故意不写 required。

    写进 schema 的话，客户端会提前拒掉，模型只拿到一句
    "missing required property"，看不到正确用法（这正是要摆脱的行为）。
    """
    out = _call(server, "search_docs", {})
    assert "[E_ARGS]" in out and "缺少 query" in out, out[:200]

    tools = {t.name: t for t in _tools(server)}
    tool = tools["search_docs"]
    schema = getattr(tool, "parameters", None) or getattr(tool, "input_schema", None) or {}
    assert not schema.get("required"), "schema.required 会把错误拦在客户端，破坏用法卡"
