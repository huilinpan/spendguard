"""审核台四个页面，复现记录和架构图均从仓库读取。"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _static_dir() -> Path:
    """兼容两种布局：仓库根 = 项目根，或仓库根 = 项目根的上一层。"""
    for base in (ROOT, ROOT / 'scripts'):
        for cand in (base / "static", base / "app" / "static"):
            if (cand / "index.html").exists():
                return cand
    raise FileNotFoundError("找不到 app/static/index.html")


STATIC = _static_dir()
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
