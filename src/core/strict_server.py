"""严格 MCP 服务端：取代 FastMCP，让我们**自己决定错误长什么样**。

为什么不用 FastMCP（2026-12-01 定）
----------------------------------
FastMCP 在**调用函数之前**就完成了参数校验，所以：

- 写错参数名 → pydantic 抛 Extra inputs are not permitted（不告诉我们正确用法）
- 少传必填   → pydantic 抛 Missing required argument + 一条 pydantic 文档链接

两条都**没有信息量**：模型看完不知道该写什么。而 FastMCP 没有「校验失败时返回什么」的钩子。

本模块保留装饰器写法（@mcp.tool），但把 list_tools / call_tool 握在自己手里：
schema 由签名生成、调用前自己校验、错误统一渲染成**用法卡**（完整用法 + 参数表 +
本 server 的其他工具）。

用法（与 FastMCP 逐字兼容）：

    from src.core.strict_server import StrictServer, stdio_server
    mcp = StrictServer("memoria-del-hielo")

    @mcp.tool                     # 也支持 @mcp.tool()
    def search_docs(query: str, limit: int = 10) -> str:
        # 一句话用途（会自动加签名前缀，≤160 字符）
        ...

    async def main():
        async with stdio_server() as (read, write):
            await mcp.run(read, write, mcp.create_initialization_options())
"""
from __future__ import annotations

import inspect
import typing
from typing import Any, Callable

from mcp.server import Server as _McpRawServer
import mcp.types as _mcp_types

if hasattr(_McpRawServer, "list_tools"):  # mcp 1.x：原样透传
    Server = _McpRawServer
else:  # mcp 2.x：装饰器 → on_* 构造参数的适配
    class Server:  # type: ignore[no-redef]
        """把 mcp 2.x 适配回 mcp 1.x 的注册写法。"""

        def __init__(self, name: str, **kw):
            self._raw = _McpRawServer(name, **kw)
            self._on_list_tools = None
            self._on_call_tool = None

        def list_tools(self):
            def _deco(fn):
                self._on_list_tools = fn
                return fn
            return _deco

        def call_tool(self):
            def _deco(fn):
                self._on_call_tool = fn
                return fn
            return _deco

        def create_initialization_options(self):
            return self._raw.create_initialization_options()

        def _bind(self) -> None:
            """旧装饰器攒下的 handler，在 run 之前一次性注册到真 Server。"""
            if self._on_list_tools is not None:
                async def _h_list(ctx, params):
                    return _mcp_types.ListToolsResult(
                        tools=list(await self._on_list_tools()))
                self._raw.add_request_handler(
                    "tools/list", _mcp_types.PaginatedRequestParams, _h_list)
            if self._on_call_tool is not None:
                async def _h_call(ctx, params):
                    res = await self._on_call_tool(
                        params.name, params.arguments or {})
                    # 旧代码返回 list[TextContent]；新版要求 CallToolResult，
                    # 但也容忍调用方已经自己包好。
                    if isinstance(res, _mcp_types.CallToolResult):
                        return res
                    return _mcp_types.CallToolResult(content=list(res))
                self._raw.add_request_handler(
                    "tools/call", _mcp_types.CallToolRequestParams, _h_call)

        async def run(self, read_stream, write_stream, options, *a, **kw):
            self._bind()
            return await self._raw.run(
                read_stream, write_stream, options, *a, **kw)
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

__all__ = ["StrictServer", "stdio_server"]

_SIMPLE_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean"}


_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def _type_ok(expected: str | None, value: Any) -> bool:
    """宽松但明确的类型判据：不认识的类型一律放行（宁可漏，不要误拦）。"""
    check = _TYPE_CHECKS.get(expected or "")
    return True if check is None else check(value)


def _is_blank(value: Any) -> bool:
    """必填参数的判据：缺键 / None / 纯空白字符串都算没给。

    为什么把空串也算缺：模型"把参数写出来了但忘了填值"和"没写"是同一件事，
    而空串往往会让工具静默返回无关结果（2026-11-30 那次就是漏传 tags 拿到了无关命中）。
    """
    return value is None or (isinstance(value, str) and not value.strip())


def _json_type(annotation: Any) -> dict:
    """把 Python 注解翻成温和的 JSON Schema（不认识就退化成空 schema）。"""
    if annotation is inspect.Parameter.empty or annotation is Any:
        return {}
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    import types as _types
    if origin in (typing.Union, _types.UnionType):
        inner = [a for a in args if a is not type(None)]
        return _json_type(inner[0]) if len(inner) == 1 else {}
    if origin in (list, tuple):
        item = _json_type(args[0]) if args else {}
        return {"type": "array", "items": item}
    if origin is dict:
        return {"type": "object"}
    if annotation in _SIMPLE_TYPES:
        return {"type": _SIMPLE_TYPES[annotation]}
    if annotation is list:
        return {"type": "array"}
    if annotation is dict:
        return {"type": "object"}
    return {}


class StrictServer:
    """装饰器收集工具、自己校验、自己渲染错误。"""

    def __init__(self, name: str, instructions: str | None = None, version: str = "1.0.0"):
        self.name = name
        self.instructions = instructions
        self._specs: dict[str, dict] = {}
        try:
            self._raw = Server(name, instructions=instructions)
        except TypeError:  # pragma: no cover
            self._raw = Server(name)
        self._bind()

    # ── 装饰器 ──────────────────────────────────────────────────────────
    def tool(self, name: str | None = None, description: str | None = None):
        """支持三种写法：@mcp.tool / @mcp.tool() / @mcp.tool(name=...)。"""

        def register(fn: Callable[..., Any]) -> Callable[..., Any]:
            tool_name = name or fn.__name__
            try:
                sig = inspect.signature(fn, eval_str=True)   # 解析字符串注解（PEP 563）
            except Exception:  # pragma: no cover —— 注解里有无法求值的名字
                sig = inspect.signature(fn)
            props: dict[str, dict] = {}
            for pname, param in sig.parameters.items():
                if pname in ("self", "cls"):
                    continue
                props[pname] = _json_type(param.annotation)
                if param.default is not inspect.Parameter.empty and param.default is not None:
                    props[pname]["default"] = param.default
            required = [p for p in props if sig.parameters[p].default is inspect.Parameter.empty]
            doc = (description or inspect.getdoc(fn) or "").strip()
            self._specs[tool_name] = {
                "fn": fn, "sig": sig, "props": props, "required": required, "doc": doc,
            }
            return fn

        if callable(name):          # @mcp.tool 不带括号
            fn = name
            name = None
            return register(fn)
        return register

    # ── 描述首行：自动补签名前缀 ─────────────────────────────────────────
    def _first_line(self, tool: str) -> str:
        spec = self._specs[tool]
        req = ", ".join(spec["required"])
        opt = [p for p in spec["props"] if p not in spec["required"]]
        inner = req + (", 可选: " + ", ".join(opt) if opt else "")
        summary = spec["doc"].splitlines()[0].strip() if spec["doc"] else ""
        if summary.startswith(tool + "("):       # docstring 里已经手写了签名
            line = summary
        else:
            line = f"{tool}({inner}) → {summary}" if summary else f"{tool}({inner})"
        return line if len(line) <= 160 else line[:157] + "…"

    # ── 用法卡 ──────────────────────────────────────────────────────────
    def usage(self, tool: str | None, *, missing=(), unknown=(), note: str = "", hint: str = "") -> str:
        lines: list[str] = []
        if tool is None:
            lines.append(f"[E_TOOL] 未知工具 {self.name}")
            lines.append("")
            lines.append("本 server 提供:")
            lines.extend("  - " + self._first_line(t) for t in self._specs)
            return "\n".join(lines)
        spec = self._specs[tool]
        title = f"[E_ARGS] {tool}"
        if missing:
            title += "：缺少 " + ", ".join(missing)
        if unknown:
            title += "：多余 " + ", ".join(unknown)
        lines.append(title)
        if note:
            lines.append(note)
        lines.append("")
        lines.append("用法: " + self._first_line(tool))
        props = spec["props"]
        if props:
            lines.append("参数（按需给；标「必填」的不能省）:")
            for pname, schema in props.items():
                flag = "必填" if pname in spec["required"] else "可选"
                extra = ""
                if "default" in schema:
                    extra = f"，默认 {schema['default']!r}"
                lines.append(f"  {pname}: {schema.get('type', 'any')}  （{flag}{extra}）")
        others = [t for t in self._specs if t != tool]
        if others:
            lines.append("本 server 的其他工具（参数写错时可能你要的是它们）:")
            lines.extend("  - " + self._first_line(t) for t in others)
        if hint:
            lines.append("")
            lines.append("提示: " + hint)
        return "\n".join(lines)

    def _tool_list(self) -> list[Tool]:
        """构建面向模型的工具列表（schema 由签名生成，首行自动带签名）。"""
        out = []
        for tool_name, spec in self._specs.items():
            schema = {
                "type": "object",
                "properties": spec["props"],
                # 开放：未知键要能到我们手里，才好回用法卡（别让客户端提前拦掉）
                "additionalProperties": True,
            }
            # ⚠️ **故意不写 schema.required**：客户端（DSH）会拿它提前拒绝，
            # 于是模型只能拿到一句 terse 的 "missing required property"，看不到用法。
            # 必填由 call_tool 自己判（_is_blank），错误才走用法卡。
            # 代价：工具声明里看不出"必填"——但描述首行把必填参数排在前面，卡里也标了。
            out.append(Tool(
                name=tool_name,
                description=self._first_line(tool_name) + "\n" + spec["doc"],
                inputSchema=schema,
            ))
        return out

    async def list_tools(self) -> list[Tool]:
        """给测试 / 自检用；协议层的 tools/list 走同一个构建函数。"""
        return self._tool_list()

    # ── 协议绑定 ────────────────────────────────────────────────────────
    def _bind(self) -> None:
        server = self._raw

        @server.list_tools()
        async def _list_tools(ctx=None):  # noqa: ANN001, ARG001
            return self._tool_list()

        @server.call_tool()
        async def _call_tool(name, arguments):  # noqa: ANN001
            return await self.call_tool(name, arguments)

    async def call_tool(self, name: str, arguments: dict | None = None) -> list[TextContent]:
        """唯一入口：校验 → 用法卡 / 派发。测试与协议层走同一条路。"""
        if name not in self._specs:
            return [TextContent(type="text", text=self.usage(None))]
        spec = self._specs[name]
        args = dict(arguments or {})
        unknown = [k for k in args if k not in spec["props"]]
        missing = [k for k in spec["required"] if _is_blank(args.get(k))]
        if unknown or missing:
            return [TextContent(type="text", text=self.usage(
                name, missing=missing, unknown=unknown, note="参数不完整或写错了。"))]
        wrong = [k for k in args if not _type_ok(spec["props"][k].get("type"), args[k])]
        if wrong:
            detail = "；".join(
                f"{k} 期望 {spec['props'][k].get('type')}，给的是 {type(args[k]).__name__}" for k in wrong)
            return [TextContent(type="text", text=self.usage(
                name, note=f"参数类型不对：{detail}"))]
        try:
            result = spec["fn"](**args)
            if inspect.isawaitable(result):
                result = await result
        except (TypeError, ValueError, KeyError) as exc:
            return [TextContent(type="text", text=self.usage(
                name, note=f"执行时出错：{type(exc).__name__}: {exc}"))]
        if isinstance(result, list):
            return result
        return [TextContent(type="text", text=str(result))]

    # ── 运行 ────────────────────────────────────────────────────────────
    def create_initialization_options(self):
        return self._raw.create_initialization_options()

    async def run(self, read_stream, write_stream, options, *a, **kw):
        return await self._raw.run(read_stream, write_stream, options, *a, **kw)
