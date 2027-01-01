"""Shared application shell and local exhibits."""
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
    "/": ("index.html", "首页"),
    "/evaluation": ("evaluation.html", "模型评测"),
    "/contract-demo": ("contract-demo.html", "合同调查"),
    "/cases": ("cases.html", "样例库"),
    "/ingest": ("ingest.html", "审核工作台"),
    "/installment": ("installment.html", "分期案例"),
    "/evidence": ("evidence.html", "取证实验"),
}

NAV_ORDER = ("/", "/ingest", "/contract-demo", "/evaluation", "/cases", "/installment", "/evidence")


def _shell(path: str) -> tuple[str, str]:
    """共享导航与页脚；页面自己保留 <main id="main-content">。"""
    links = []
    mobile_links = []
    for url in NAV_ORDER:
        label = PAGES[url][1]
        active = ' aria-current="page"' if url == path else ""
        links.append(f'<a href="{url}"{active}>{label}</a>')
        mobile_links.append(f'<a href="{url}"{active}>{label}</a>')
    badge = '<a class="sg-local" href="/enterprise">企业工作区</a>'
    nav = (
        '<a class="skip-link" href="#main-content">跳到主内容</a>'
        '<nav class="site-nav" aria-label="主导航">'
        '<div class="site-nav-inner">'
        '<a class="site-brand" href="/" aria-label="SpendGuard 首页">'
        '<span class="site-brand-mark" aria-hidden="true"></span><span>SpendGuard</span></a>'
        '<div class="site-nav-links">' + "".join(links) + "</div>"
        + badge +
        '<details class="site-nav-mobile"><summary>菜单</summary>'
        '<div class="site-nav-mobile-panel">' + "".join(mobile_links)
        + '</div></details>'
        "</div></nav>"
    )
    footer = (
        '<footer class="site-footer"><div class="site-footer-inner">'
        '<div class="site-footer-top"><div><div class="site-footer-brand">SpendGuard</div>'
        '<p>把每一笔付款，放回证据里。规则决定是否阻断，模型只做辅助，不发起付款。</p></div>'
        '<nav class="site-footer-links" aria-label="页脚导航">'
        '<a href="/">首页</a><a href="/ingest">审核工作台</a><a href="/cases">样例库</a>'
        '<a href="/installment">分期案例</a><a href="/evidence">取证实验</a>'
        '<a href="/contract-demo">合同调查</a><a href="/evaluation">模型评测</a>'
        '<a href="/enterprise">企业工作区</a></nav></div>'
        '<p class="site-footer-note">SpendGuard 提供审核建议，不发起付款，也不替代人工复核。'
        '本演示使用合成或脱敏数据；真实模型能力以当前授权与系统状态为准。</p>'
        "</div></footer>"
    )
    return nav, footer


def render_page(path: str, *, preview=False, local_tools=False) -> bytes:
    # The standalone reader is a local tool, separate from the public navigation.
    filename = "contract-review.html" if local_tools and path == "/contract-review" else PAGES[path][0]
    html = (STATIC / filename).read_text(encoding="utf-8")
    if "<!--LOCAL_REVIEW-->" in html:
        before, rest = html.split("<!--LOCAL_REVIEW-->", 1)
        link, after = rest.split("<!--/LOCAL_REVIEW-->", 1)
        html = before + (link if local_tools else "") + after
    nav, footer = _shell(path)
    if path == "/evaluation":
        data = Path(__file__).with_name("assessment.json").read_text("utf8")
        html = html.replace("/*ASSESSMENT*/", data.replace("<", r"\u003c"))
    if path == "/installment":
        docs = ROOT / "docs"
        records = json.loads((docs / "分期额度复现.json").read_text(encoding="utf-8"))
        html = html.replace("/*CASE_DATA*/", json.dumps(records).replace("<", r"\u003c"))
        html = html.replace("<!--FLOW-->", (docs / "审核架构.svg").read_text(encoding="utf-8"))
    html = html.replace("</head>", '<link rel="stylesheet" href="/showcase.css"></head>')
    html = html.replace("<!--NAV-->", nav).replace("<!--FOOTER-->", footer)
    if preview:
        html = html.replace('href="/docs">API 文档', 'href="/evaluation">模型评测')
        html = html.replace("本演示使用合成或脱敏数据；真实模型能力以当前授权与系统状态为准。",
                            "请仅用合成数据。公开演示不调用外部模型，演示草稿与企业工作区隔离。")
        if path == "/ingest":
            html = html.replace("<body>", '<body data-preview="local">')
    return html.encode("utf-8")
