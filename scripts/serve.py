"""兼容本机与 Render 的 SpendGuard 启动入口。"""
import argparse
import os
from pathlib import Path
import sys

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from spendguard.app.web import create_app  # noqa: E402


def serve(host: str = "127.0.0.1", port: int = 8080) -> None:
    uvicorn.run(create_app(), host=host, port=port, access_log=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="SpendGuard 审核台")
    parser.add_argument("--host", default=os.getenv("HOST", "0.0.0.0" if os.getenv("PORT") else "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8080")))
    serve(**vars(parser.parse_args()))
