"""零依赖 HTTP 服务：stdlib `http.server` 起一个审核台。

    python scripts/serve.py --port 8080
    python scripts/serve.py --host 0.0.0.0 --port $PORT   # 云平台

为什么不用 FastAPI + uvicorn：当前环境没有 uvicorn，且不想为了 demo 卡在依赖上。
业务逻辑全在 `app/api.py` 与 `app/ingest_api.py`，换框架只改这一个文件。
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from http.cookies import SimpleCookie
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.app import api, ingest_api  # noqa: E402
from spendguard.app.workspace import COOKIE_TTL, Database, WorkspaceError  # noqa: E402
from spendguard.ingest.loader import IngestError  # noqa: E402


def _static_dir() -> Path:
    """兼容两种布局：仓库根 = 项目根，或仓库根 = 项目根的上一层。"""
    for base in (Path(__file__).resolve().parent, Path(__file__).resolve().parents[1]):
        for cand in (base / "static", base / "app" / "static"):
            if (cand / "index.html").exists():
                return cand
    raise FileNotFoundError("找不到 app/static/index.html")


STATIC = _static_dir()
MAX_BODY = 25 * 1024 * 1024  # base64 后会比原文件大 1/3
PAGES = {
    "/": ("index.html", "审核台"),
    "/ingest": ("ingest.html", "五单审核"),
    "/installment": ("installment.html", "分期案例"),
    "/evidence": ("evidence.html", "取证实验"),
}


def render_page(path: str) -> bytes:
    filename, _ = PAGES[path]
    html = (STATIC / filename).read_text(encoding="utf-8")
    links = []
    for url, (_, label) in PAGES.items():
        active = ' aria-current="page"' if url == path else ""
        links.append(f'<a href="{url}"{active}>{label}</a>')
    nav = (
        '<nav class="site-nav" aria-label="主导航"><strong>SpendGuard</strong>'
        + "".join(links) + "</nav>"
    )
    if path == "/installment":
        docs = ROOT / "docs"
        records = json.loads((docs / "分期额度复现.json").read_text(encoding="utf-8"))
        html = html.replace("/*CASE_DATA*/", json.dumps(records).replace("<", r"\u003c"))
        html = html.replace("<!--FLOW-->", (docs / "审核架构.svg").read_text(encoding="utf-8"))
    return html.replace("<!--NAV-->", nav).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "SpendGuard/0.6"

    def log_message(self, fmt: str, *args) -> None:  # 静音默认访问日志
        pass

    def _identity(self):
        cookie = SimpleCookie(self.headers.get("Cookie", "")).get("sg_workspace")
        return cookie.value if cookie else ""

    def _workspace(self):
        token = self._identity()
        if not token:
            token = self.new_token = "g." + secrets.token_urlsafe(32)
        space = self.server.database.resolve(token)
        if not space.company and not token.startswith("g."):
            self.new_token = ""
            raise WorkspaceError("登录已过期，请刷新页面重新登录", 401)
        return space

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if hasattr(self, "new_token"):
            secure = "; Secure" if os.getenv("RENDER") or self.headers.get("X-Forwarded-Proto") == "https" else ""
            age = COOKIE_TTL if self.new_token else 0
            self.send_header("Set-Cookie", f"sg_workspace={self.new_token}; Path=/; HttpOnly; "
                             f"SameSite=Lax; Max-Age={age}{secure}")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: object, code: int = 200) -> None:
        self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    # ------------------------------------------------------------ GET
    def do_GET(self) -> None:  # noqa: N802
        path = unquote(urlparse(self.path).path)
        try:
            path = {"/index.html": "/", "/ingest.html": "/ingest"}.get(path, path)
            if path in PAGES:
                if path == "/ingest" and not self._identity():
                    self.new_token = "g." + secrets.token_urlsafe(32)
                self._send(HTTPStatus.OK, render_page(path), "text/html; charset=utf-8")
            elif path == "/workspace.js":
                self._send(HTTPStatus.OK, (STATIC / "workspace.js").read_bytes(), "text/javascript; charset=utf-8")
            elif path == "/api/workspace":
                space = self._workspace()
                ocr = bool(os.getenv("ZHIPU_API_KEY") or os.getenv("GLM_API_KEY"))
                self._json({**space.status(), "ocr": ocr, "reports": space.recent()})
            elif path.startswith("/api/reports/"):
                self._json(self._workspace().read_report(path.removeprefix("/api/reports/")))
            elif path == "/site.css":
                self._send(HTTPStatus.OK, (STATIC / "site.css").read_bytes(), "text/css; charset=utf-8")
            elif path == "/coverage.js":
                self._send(HTTPStatus.OK, (STATIC / "coverage.js").read_bytes(), "text/javascript; charset=utf-8")
            elif path == "/api/health":
                self._json({"ok": True, "ocr": bool(os.environ.get("ZHIPU_API_KEY") or os.environ.get("GLM_API_KEY"))})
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
            elif path.startswith("/api/ingest/session/"):
                self._json(ingest_api.get_session(path[len("/api/ingest/session/") :], store=self._workspace()))
            else:
                self._json({"error": "not found", "path": path}, 404)
        except KeyError as exc:
            self._json({"error": f"unknown case: {exc}"}, 404)
        except IngestError as exc:
            self._json({"error": str(exc)}, 400)
        except WorkspaceError as exc:
            self._json({"error": str(exc)}, exc.status)
        except Exception as exc:
            self._failure(exc)

    def _failure(self, exc):
        print(f"request failed: {type(exc).__name__}", file=sys.stderr)
        self._json({"error": "请求未完成，请稍后重试"}, 500)

    # ------------------------------------------------------------ POST
    def do_POST(self) -> None:  # noqa: N802
        path = unquote(urlparse(self.path).path)
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return self._json({"error": "请从本站提交"}, 403)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0:
                raise ValueError
        except ValueError:
            return self._json({"error": "无效的请求长度"}, 400)
        if length > MAX_BODY:
            self._json({"error": "请求体过大"}, 413)
            return
        if length and self.headers.get_content_type() != "application/json":
            return self._json({"error": "请使用 JSON 提交"}, 415)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError
        except ValueError:
            self._json({"error": "请求体不是合法 JSON"}, 400)
            return

        try:
            if path in ("/api/login", "/api/register"):
                self.new_token = self.server.database.authenticate(payload, create=path == "/api/register")
                return self._json({"ok": True})
            if path == "/api/logout":
                self.server.database.logout(self._identity())
                self.new_token = ""
                return self._json({"ok": True})
            space = self._workspace()
            if path == "/api/ingest/sample":
                result = ingest_api.sample_bundle(store=space)
            elif path == "/api/ingest/extract":
                result = ingest_api.extract_document(
                    filename=str(payload.get("filename") or "upload.bin"),
                    content_b64=str(payload.get("content_b64") or ""),
                    doc_type=str(payload.get("doc_type") or "contract"),
                    store=space, manual=payload.get("manual") is True,
                )
            elif path == "/api/ingest/confirm":
                if not isinstance(payload.get("values"), dict):
                    raise IngestError("请提交单据字段")
                result = ingest_api.confirm_document(
                    str(payload.get("session_id") or ""),
                    payload["values"], store=space, revision=payload.get("revision"),
                )
            elif path == "/api/ingest/bundle":
                from datetime import date

                try:
                    as_of = date.fromisoformat(payload["as_of"]) if payload.get("as_of") else date.today()
                except (ValueError, TypeError) as exc:
                    raise IngestError("审核日期应为 YYYY-MM-DD") from exc
                if not isinstance(payload.get("sessions"), dict):
                    raise IngestError("请提交五单")
                result = ingest_api.audit_bundle(payload["sessions"], as_of=as_of, store=space)
                result["report_id"] = space.archive(result)
            elif path == "/api/ingest/audit":
                result = ingest_api.audit_uploaded(str(payload.get("session_id") or ""), store=space)
            else:
                self._json({"error": "not found", "path": path}, 404)
                return
            self._json(result)
        except IngestError as exc:
            self._json({"error": str(exc)}, 400)
        except WorkspaceError as exc:
            self._json({"error": str(exc)}, exc.status)
        except Exception as exc:
            self._failure(exc)


def serve(host: str = "127.0.0.1", port: int = 8080) -> None:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.database = Database.from_env()
    print(f"SpendGuard 审核台: http://{host}:{port}  (上传: /ingest)", flush=True)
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
