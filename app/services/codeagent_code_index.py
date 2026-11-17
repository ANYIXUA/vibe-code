from __future__ import annotations

import ast
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
SKIP_DIRS = {".git", ".idea", ".venv", "__pycache__", ".codeagent-attachments"}


# API 路由索引用于把“接口报错”快速定位到具体 handler。
@dataclass(frozen=True)
class ApiRouteInfo:
    method: str
    path: str
    full_path: str
    handler: str
    handler_path: str
    citation: str


@dataclass(frozen=True)
class CodeSymbolInfo:
    # 函数、类和路由处理器都会变成符号，calls 用于构建局部调用图。
    name: str
    qualified_name: str
    kind: str
    path: str
    line_start: int
    line_end: int
    citation: str
    calls: list[str]
    api_routes: list[dict[str, str]]


@dataclass(frozen=True)
class CodeIndex:
    symbols: list[CodeSymbolInfo]
    api_routes: list[ApiRouteInfo]
    edges: list[dict[str, str]]


# 生成仓库相对路径，供索引和证据引用使用。
def _relative(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


# 枚举 app 下的 Python 源码，并跳过缓存和开发环境目录。
def _iter_python_files() -> list[Path]:
    files = []
    for root in (REPO_ROOT / "app",):
        if not root.exists():
            continue
        for path in root.rglob("*.py"):
            if path.is_file() and not any(part in SKIP_DIRS for part in path.parts):
                files.append(path)
    return files


# 从普通函数调用或属性调用中提取末级名称。
def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


# 遍历语法树，汇总当前节点内调用过的名称并去重。
def _extract_calls(node: ast.AST) -> list[str]:
    calls = []
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            name = _call_name(child.func)
            if name:
                calls.append(name)
    return sorted(set(calls))


# 识别 HTTP 路由装饰器，记录接口与源码处理函数的对应关系。
def _extract_routes(decorators: list[ast.expr], relative_path: str, handler: str, line: int) -> list[dict[str, str]]:
    # 识别 FastAPI 装饰器，如 @router.get("/path")，建立接口到函数的映射。
    routes: list[dict[str, str]] = []
    for decorator in decorators:
        if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
            continue
        method = decorator.func.attr.upper()
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            continue
        if not decorator.args or not isinstance(decorator.args[0], ast.Constant):
            continue
        path = str(decorator.args[0].value)
        routes.append(
            {
                "method": method,
                "path": path,
                "full_path": path,
                "handler": handler,
                "handler_path": relative_path,
                "citation": f"{relative_path}:{line}",
            }
        )
    return routes


# 解析源码中的函数、类和路由，建立符号索引与局部调用边并缓存。
@lru_cache(maxsize=1)
def build_code_index() -> CodeIndex:
    # AST 索引是只读静态分析，不执行项目代码，因此适合内网安全沙盒。
    symbols: list[CodeSymbolInfo] = []
    api_routes: list[ApiRouteInfo] = []
    for path in _iter_python_files():
        relative_path = _relative(path)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            kind = "class" if isinstance(node, ast.ClassDef) else "function"
            line_start = getattr(node, "lineno", 1)
            line_end = getattr(node, "end_lineno", line_start)
            routes = _extract_routes(getattr(node, "decorator_list", []), relative_path, node.name, line_start)
            symbol = CodeSymbolInfo(
                name=node.name,
                qualified_name=node.name,
                kind=kind,
                path=relative_path,
                line_start=line_start,
                line_end=line_end,
                citation=f"{relative_path}:{line_start}-{line_end}",
                calls=_extract_calls(node),
                api_routes=routes,
            )
            symbols.append(symbol)
            api_routes.extend(ApiRouteInfo(**route) for route in routes)
    known = {symbol.name: symbol for symbol in symbols}
    edges = []
    for symbol in symbols:
        for call in symbol.calls:
            if call in known:
                edges.append({"source": symbol.qualified_name, "target": known[call].qualified_name})
    return CodeIndex(symbols=symbols, api_routes=api_routes, edges=edges)


# 按查询词在符号名称、类型和路径中的命中数量计算相关度。
def _score(query: str, symbol: CodeSymbolInfo) -> float:
    haystack = f"{symbol.name} {symbol.qualified_name} {symbol.path} {symbol.kind}".lower()
    tokens = [token.lower() for token in query.split()]
    return sum(1 for token in tokens if token in haystack)


# 检索静态符号索引，返回按相关度排序且带源码引用的结果。
def search_symbols(query: str, top_k: int = 10) -> list[dict[str, object]]:
    scored = [(symbol, _score(query, symbol)) for symbol in build_code_index().symbols]
    scored = [(symbol, score) for symbol, score in scored if score > 0]
    scored.sort(key=lambda item: item[1], reverse=True)
    return [
        {**asdict(symbol), "score": score, "match_reason": "symbol/path match"}
        for symbol, score in scored[:top_k]
    ]


# 将索引中的 API 路由转换成可序列化的字典列表。
def list_api_routes() -> list[dict[str, object]]:
    return [asdict(route) for route in build_code_index().api_routes]


# 统计已索引的符号、接口路由和调用边数量。
def get_code_index_summary() -> dict[str, object]:
    index = build_code_index()
    return {
        "symbol_count": len(index.symbols),
        "api_route_count": len(index.api_routes),
        "call_edge_count": len(index.edges),
    }


# 以检索命中的符号为起点，提取相邻调用边及关联节点。
def build_call_graph(query: str, top_k: int = 3, max_related: int = 8) -> dict[str, object]:
    # 先找命中的符号作为种子，再展开与这些符号相邻的调用边。
    index = build_code_index()
    seeds = search_symbols(query, top_k=top_k)
    seed_names = {str(seed["qualified_name"]) for seed in seeds}
    nodes = [
        {"id": symbol.qualified_name, "label": symbol.name, "path": symbol.path, "citation": symbol.citation}
        for symbol in index.symbols
        if symbol.qualified_name in seed_names
    ]
    edges = [
        edge
        for edge in index.edges
        if edge["source"] in seed_names or edge["target"] in seed_names
    ][:max_related]
    related_names = {name for edge in edges for name in (edge["source"], edge["target"])}
    for symbol in index.symbols:
        if symbol.qualified_name in related_names and not any(node["id"] == symbol.qualified_name for node in nodes):
            nodes.append({"id": symbol.qualified_name, "label": symbol.name, "path": symbol.path, "citation": symbol.citation})
    return {"nodes": nodes, "edges": edges}


# 清除静态索引缓存，使后续检索重新扫描当前源码。
def clear_code_index_cache() -> None:
    build_code_index.cache_clear()
