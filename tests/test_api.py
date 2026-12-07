"""审核台 API 的测试（不依赖 HTTP 服务，直接测函数）。"""

from __future__ import annotations

import pytest

from spendguard.app import api


def test_stats_counts() -> None:
    s = api.stats()
    assert s["total"] == 150
    assert s["by_group"] == {"normal": 45, "anomaly": 105}


def test_list_cases_shape() -> None:
    cases = api.list_cases()
    assert len(cases) == 150
    first = cases[0]
    assert set(first) >= {"case_id", "group", "difficulty", "expected", "blocking", "amount"}
    assert all(c["amount"].count(".") == 1 for c in cases)


def test_get_case_matches_ground_truth() -> None:
    d = api.get_case("W3-H008")
    assert sorted(d["actual"]) == sorted(d["expected"])
    assert d["match"] is True
    assert d["can_pay"] is False
    assert d["disposition"] == "reject"


def test_get_case_has_evidence_with_page() -> None:
    d = api.get_case("W3-H004")  # 缺验收 + 付款条件
    assert d["evidence"], "缺验收应引出条款"
    assert any(e["page"] for e in d["evidence"])


def test_get_case_has_audit() -> None:
    d = api.get_case("W3-N001")
    assert d["audit"]
    assert all(a["ok"] for a in d["audit"])


def test_unknown_case_raises() -> None:
    with pytest.raises(KeyError):
        api.get_case("NOPE-000")


def test_narrative_falls_back_without_key(monkeypatch) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    n = api.run_narrative("W3-H001")
    assert n["status"] in {"fallback", "ok"}
    assert n["text"]
