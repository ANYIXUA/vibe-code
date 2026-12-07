from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import sys
from typing import Any

from app.core.config import load_settings
from app.core.logging import JsonFormatter
from app.core.network_policy import install_offline_socket_guard
from app.core.runtime import bind_runtime, create_runtime_resources
from app.services.codeagent_sandbox_tools import close_sandbox_tool_executor
from app.services.codeagent_mcp_tools import (
    CODEAGENT_EXECUTION_CONTEXT_KEY,
    CODEAGENT_MCP_DEADLINE_KEY,
    DEADLINE_TOOL_NAMES,
    GET_TOOL_RESULT,
    REPOSITORY_TOOLS,
    SANDBOX_TOOL_NAMES,
    execute_mcp_tool,
    mcp_tool_definitions_as_dicts,
    mcp_tool_result_to_dict,
)
from app.services.model_governance import MODEL_CONTEXT_TRANSPORT_KEY, current_model_context, received_model_context


SERVER_NAME = "codeagent-tools"


# 复制公开工具目录，并为内部 stdio 传输补充预算、执行上下文和截止时间字段。
def build_tool_catalog() -> list[dict[str, Any]]:
    catalog = copy.deepcopy([tool for tool in mcp_tool_definitions_as_dicts() if tool["name"] != GET_TOOL_RESULT])
    for tool in catalog:
        tool['input_schema'].setdefault('properties', {})[MODEL_CONTEXT_TRANSPORT_KEY] = {'type': 'object'}
        if tool.get("name") in DEADLINE_TOOL_NAMES:
            tool["input_schema"]["properties"][CODEAGENT_MCP_DEADLINE_KEY] = {
                "type": "number", "exclusiveMinimum": 0,
            }
        if tool["name"] in REPOSITORY_TOOLS:
            tool["input_schema"]["properties"][CODEAGENT_EXECUTION_CONTEXT_KEY] = {
                "type": "object", "properties": {"binding_id": {"type": "string"}},
                "required": ["binding_id"], "additionalProperties": False,
            }
        if tool.get("name") not in SANDBOX_TOOL_NAMES:
            continue
        schema = tool["input_schema"]
        properties = schema.setdefault("properties", {})
        properties[CODEAGENT_EXECUTION_CONTEXT_KEY] = {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "minLength": 1},
                "parent_task_id": {"type": ["string", "null"]},
                "sandbox_binding_id": {"type": "string", "minLength": 1},
                "tenant_id": {"type": "string", "minLength": 1},
            },
            "required": ["task_id", "sandbox_binding_id", "tenant_id"],
            "additionalProperties": False,
        }
    return catalog


def call_tool_for_mcp(tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """把 MCP 协议请求转换为统一的工具结果结构，方便前端渲染执行轨迹。"""
    payload = dict(arguments or {})
    metadata = payload.pop(MODEL_CONTEXT_TRANSPORT_KEY, None)
    try:
        with received_model_context(metadata):
            # 先移出仅用于内部传输的预算元数据，再按统一工具目录执行。
            result = execute_mcp_tool(tool_name, payload)
            return mcp_tool_result_to_dict(result, include_archive=current_model_context().tool_call_id is not None)
    except ValueError:
        return {'tool_name': tool_name, 'payload': payload, 'status': 'failed',
                'result': {'error_code': 'MCP_INVALID_ARGUMENTS', 'summary': 'Invalid task model budget context.'}}


# 创建 MCP 服务，并注册工具目录与统一调用处理器。
def create_mcp_server():
    try:
        from mcp.server import Server
        from mcp.types import TextContent, Tool
    except ImportError as exc:
        raise RuntimeError(
            "The official MCP Python SDK is not installed. Install requirements.txt, "
            "or run `pip install \"mcp>=1,<2\"` before starting this server."
        ) from exc

    server = Server(SERVER_NAME)

    # 将内部工具定义转换为 MCP 协议使用的工具列表。
    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [
            Tool(
                name=str(tool["name"]),
                description=str(tool.get("description") or ""),
                inputSchema=dict(tool.get("input_schema") or {}),
            )
            for tool in build_tool_catalog()
        ]

    # 执行协议层工具调用，并将统一结果编码为 JSON 文本内容。
    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any] | None = None) -> list[TextContent]:
        if name == "deepresearch_retrieval" or name in REPOSITORY_TOOLS:
            # 同步图移出协议事件循环，使取消消息可被处理；线程仍依赖 deadline 协作退出。
            payload = await asyncio.to_thread(call_tool_for_mcp, name, arguments)
        else:
            payload = call_tool_for_mcp(name, arguments)
        # 标准输入输出传输只返回文本内容；统一编码为 JSON，保持客户端解析契约稳定。
        return [
            TextContent(
                type="text",
                text=json.dumps(payload, ensure_ascii=False),
            )
        ]

    return server


# 在标准输入输出传输上启动 MCP 会话并处理协议请求。
async def run_stdio_server() -> None:
    try:
        from mcp.server.stdio import stdio_server
    except ImportError as exc:
        raise RuntimeError(
            "The official MCP Python SDK stdio transport is not installed. "
            "Install requirements.txt before starting this server."
        ) from exc

    server = create_mcp_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


# 校验配置并绑定进程资源后运行 MCP，退出时清理沙盒执行器和连接资源。
def main(argv: list[str] | None = None) -> None:
    install_offline_socket_guard()
    parser = argparse.ArgumentParser(description="Run the CodeAgent MCP tool server.")
    parser.add_argument(
        "--list-tools",
        action="store_true",
        help="Print registered tool definitions as JSON and exit.",
    )
    args = parser.parse_args(argv)

    if args.list_tools:
        print(json.dumps(build_tool_catalog(), ensure_ascii=False, indent=2))
        return

    settings = load_settings()
    settings.validate_runtime_security()
    # stdout 只承载 MCP 帧；关联日志写 stderr，并保留结构化身份字段。
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=settings.log_level.upper(), handlers=[handler], force=True)
    runtime = create_runtime_resources(settings)
    try:
        with bind_runtime(runtime):
            asyncio.run(run_stdio_server())
    finally:
        try:
            # 先释放 MCP 持有的沙盒执行会话，再关闭进程级连接资源。
            close_sandbox_tool_executor()
        finally:
            runtime.close()


if __name__ == "__main__":
    main()
