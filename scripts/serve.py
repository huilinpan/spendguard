"""零依赖 HTTP 服务：stdlib `http.server` 起一个审核台。

    python scripts/serve.py --port 8080
    python scripts/serve.py --host 0.0.0.0 --port $PORT   # 云平台

为什么不用 FastAPI + uvicorn：当前环境没有 uvicorn，且不想为了 demo 卡在依赖上。
业务逻辑全在 `app/api.py`，换框架只改这一个文件。
"""

from __future__ import annotations

import json
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.app import api  # noqa: E402


def _static_dir() -> Path:
    """兼容两种布局：仓库根 = 项目根，或仓库根 = 项目根的上一层。"""
    for base in (Path(__file__).resolve().parent, Path(__file__).resolve().parents[1]):
        for cand in (base / "static", base / "app" / "static"):
            if (cand / "index.html").exists():
                return cand
    raise FileNotFoundError("找不到 app/static/index.html")


STATIC = _static_dir()


class Handler(BaseHTTPRequestHandler):
    server_version = "SpendGuard/0.4"

    def log_message(self, fmt: str, *args) -> None:  # 静音默认访问日志
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: object, code: int = 200) -> None:
        self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        path = unquote(urlparse(self.path).path)
        try:
            if path in ("/", "/index.html"):
                html = (STATIC / "index.html").read_bytes()
                self._send(HTTPStatus.OK, html, "text/html; charset=utf-8")
            elif path == "/api/health":
                self._json({"ok": True})
            elif path == "/api/stats":
                self._json(api.stats())
            elif path == "/api/cases":
                self._json(api.list_cases())
            elif path.startswith("/api/cases/"):
                cid = path[len("/api/cases/") :]
                if cid.endswith("/narrative"):
                    self._json(api.run_narrative(cid[: -len("/narrative")]))
                else:
                    self._json(api.get_case(cid))
            else:
                self._json({"error": "not found", "path": path}, 404)
        except KeyError as exc:
            self._json({"error": f"unknown case: {exc}"}, 404)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": str(exc)}, 500)


def serve(host: str = "127.0.0.1", port: int = 8080) -> None:
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"SpendGuard 审核台: http://{host}:{port}  (Ctrl+C 退出)", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
    port = int(os.environ.get("PORT", "8080"))
    argv = sys.argv[1:]
    if "--host" in argv:
        host = argv[argv.index("--host") + 1]
    if "--port" in argv:
        port = int(argv[argv.index("--port") + 1])
    serve(host, port)
