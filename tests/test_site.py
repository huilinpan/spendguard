"""公开演示入口与可复现记录保持一致。"""

import json

from spendguard.app.pages import PAGES, ROOT, render_page


def test_public_navigation():
    assert set(PAGES) == {"/", "/ingest", "/installment", "/evidence", "/contract-demo", "/evaluation", "/cases"}
    for path in PAGES:
        html = render_page(path).decode()
        assert html.count('aria-current="page"') == 2  # desktop and mobile menus
        assert f'href="{path}" aria-current="page"' in html
        assert 'href="/site.css"' in html
        assert all(f'href="{url}"' in html for url in PAGES)
    assert 'href="/ingest?book=empty"' in render_page("/").decode()


def test_installment_replay():
    html = render_page("/installment").decode()
    records, _ = json.JSONDecoder().raw_decode(html.split("const data=", 1)[1])
    assert records == json.loads((ROOT / "docs/分期额度复现.json").read_text(encoding="utf-8"))
    assert (ROOT / "docs/审核架构.svg").read_text(encoding="utf-8").strip() in html


def test_evidence_replay():
    html = render_page("/evidence").decode()
    groups, _ = json.JSONDecoder().raw_decode(html.split("const sets=", 1)[1])
    assert set(groups) == {"dev", "holdout"}
    for group in groups.values():
        assert len(group["rows"]) == 24
        assert all(len(row["picks"]) == 3 for row in group["rows"])
    rows = groups["holdout"]["rows"]

    def correct(row, method):
        pick = row["picks"][method]
        return pick in row["refs"] if row["refs"] else not pick

    assert [sum(correct(row, i) for row in rows) for i in (1, 2)] == [20, 20]
    assert sum(correct(row, 1) != correct(row, 2) for row in rows) == 6
