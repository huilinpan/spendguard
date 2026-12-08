"""红队用例回归：断言"已知缺陷仍在复现"，修复后会主动报警。

规则：
- `known_issue=True`  → 断言缺陷**仍被放行**（期望码未被命中）
- `known_issue=False` → 断言缺陷**已被拦住**（期望码全部命中）

所以修复的顺序必须是：改代码 → 这条测试变红 → 把 `known_issue` 改 False → 变绿。
没有人能"悄悄修好"，也没有人能"悄悄改坏"。
"""

from __future__ import annotations

import pytest

from spendguard.cases.redteam import BY_ID, REDTEAM_CASES
from spendguard.match.engine import evaluate

IDS = [c.case_id for c in REDTEAM_CASES]


def _hits(case) -> set[str]:
    actual = {f.code for f in evaluate(case.document_set, case.history).findings}
    return set(case.expected_codes) & actual


def test_six_redteam_cases() -> None:
    assert len(REDTEAM_CASES) == 6
    assert {c.defect for c in REDTEAM_CASES} == {"P0-1", "P0-3", "P1-4", "P2-8", "P2-9", "P1-5"}


def test_ids_unique() -> None:
    assert len({c.case_id for c in REDTEAM_CASES}) == len(REDTEAM_CASES)


def test_every_case_has_a_batch() -> None:
    for c in REDTEAM_CASES:
        assert c.fix_batch in {1, 2, 3, 4}, c.case_id


@pytest.mark.parametrize("case", REDTEAM_CASES, ids=IDS)
def test_known_issue_state(case) -> None:
    hit = _hits(case)
    if case.known_issue:
        assert not hit, (
            f"{case.case_id}（{case.defect}）似乎已经修好了：命中 {sorted(hit)}。"
            f"请把 known_issue 改为 False，并把它转成正常回归。"
        )
    else:
        assert hit == set(case.expected_codes), (
            f"{case.case_id}（{case.defect}）应被拦住，实际只命中 {sorted(hit)}"
        )


def test_batch1_defects_are_the_four() -> None:
    batch1 = {c.defect for c in REDTEAM_CASES if c.fix_batch == 1}
    assert batch1 == {"P0-1", "P0-3", "P1-4", "P2-8"}


def test_fixed_branch_works() -> None:
    """验证"修复后"分支：确实能断言命中。

    用一个引擎本来就拦得住的场景，构造 known_issue=False 的用例，
    证明这种用例会通过——否则"转正"机制是假的。
    """
    from decimal import Decimal

    from spendguard.cases.redteam import RedTeamCase
    from spendguard.contracts import History, Money
    from spendguard.testing.factories import invoice_amounts, make_document_set, make_invoice

    ds = make_document_set(invoice=make_invoice(**invoice_amounts("100000.00")))
    case = RedTeamCase(
        case_id="RT-FAKE",
        defect="P0-1",
        title="演示用例",
        document_set=ds,
        history=History(),
        expected_codes=("amount_mismatch",),
        fix_batch=1,
        known_issue=False,
    )
    assert Decimal("100000.00") != ds.purchase_order.total_amount.amount
    assert _hits(case) == {"amount_mismatch"}


def test_defect_ids_appear_in_review_doc() -> None:
    """缺陷编号必须与评审文档一致，避免文档和代码对不上。"""
    from pathlib import Path

    doc = Path(__file__).resolve().parents[1] / "docs" / "红队评审.md"
    text = doc.read_text(encoding="utf-8")
    for c in REDTEAM_CASES:
        assert c.defect in text, f"{c.defect} 未出现在 docs/红队评审.md"
