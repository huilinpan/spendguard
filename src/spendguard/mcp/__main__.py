"""`python -m spendguard.mcp`：默认 stdio；`--http` 起 Streamable HTTP。

    python -m spendguard.mcp                      # stdio（客户端拉起）
    python -m spendguard.mcp --http --port 8099   # HTTP
"""

from __future__ import annotations

import argparse
import os
import sys

from .security import from_env
from .server import MCPServer
from .transport.stdio import serve_stdio


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="spendguard.mcp", description="SpendGuard MCP server")
    parser.add_argument("--http", action="store_true", help="起 Streamable HTTP 服务（默认 stdio）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--token", default=None, help="HTTP 模式令牌，默认取 SPENDGUARD_MCP_TOKEN 或 demo")
    args = parser.parse_args(argv)

    server = MCPServer()
    guard, auditor = from_env()
    server.guard = guard

    if args.http:
        from .transport.http import serve_http

        token = args.token or os.environ.get("SPENDGUARD_MCP_TOKEN") or "demo"
        serve_http(server, host=args.host, port=args.port, token=token)
        return 0

    print(
        f"spendguard.mcp {server.server_version} 已启动（stdio）\n"
        f"工具 {len(server.registry.tools())} / 资源 {len(server.registry.resources())} / "
        f"提示词 {len(server.registry.prompts())} · 审计 "
        f"{'落盘 ' + str(auditor.path) if auditor.path else '内存'}",
        file=sys.stderr,
    )
    serve_stdio(server)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
