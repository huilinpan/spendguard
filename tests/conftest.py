import json
import socket
import sys
import threading
import time
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))


@pytest.fixture
def live_app(monkeypatch):
    """启动真实 Uvicorn 监听临时端口。测试不继承本机数据库、模型或代理配置。"""
    import uvicorn
    from spendguard.app.web import create_app

    for key in ("DATABASE_URL", "ZHIPU_API_KEY", "GLM_API_KEY", "RENDER", "SG_SIGNUP_CODE",
                "SG_GUEST_OCR_PAGES", "SG_COMPANY_OCR_PAGES"):
        monkeypatch.delenv(key, raising=False)
    app = create_app()
    config = uvicorn.Config(app, log_config=None, access_log=False, ws="none", lifespan="on")
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 12
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield app.state, base
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


@pytest.fixture
def http(live_app):
    state, base = live_app

    def client():
        opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

        def request(path, payload=None):
            data = json.dumps(payload).encode() if payload is not None else None
            req = Request(f"{base}/api/" + path, data, {"Content-Type": "application/json"})
            with opener.open(req, timeout=10) as resp:
                return json.load(resp)
        return request

    return state, client
