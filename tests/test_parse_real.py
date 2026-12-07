"""真实合同抽取的回归测试（依赖 ContractGuard 里的公开 PDF，缺失则跳过）。

这条测试的价值不在"抽得多准"，而在**锁住我们唯一抽对的那几份**——
一旦改正则把已知正确的抽崩了，这里会红。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from spendguard.parse.contract_extract import extract

PDF_DIR = Path(__file__).resolve().parents[2] / "contractguard" / "data" / "pdf_contracts"

pytestmark = pytest.mark.skipif(not (PDF_DIR / "fujian_frame_goods.pdf").exists(), reason="缺少真实 PDF 素材")


def test_real_contract_fields() -> None:
    r = extract(PDF_DIR / "fujian_frame_goods.pdf")
    assert r.contract_no == "HW-ZJXD-032209"
    assert r.sign_date is not None and r.sign_date.isoformat() == "2025-11-06"
    assert str(r.total_amount) == "23800.00"
    assert r.party_a == "周宁县医院"
    assert r.party_b == "宁德市睿威信息科技有限公司"


def test_scan_without_text_layer_is_reported_not_guessed() -> None:
    """扫描件抽不出来时必须留空 + 记 note，而不是瞎猜一个值。"""
    r = extract(PDF_DIR / "shaanxi_lease_scan.pdf")
    assert r.total_amount is None
    assert r.contract_no is None
    assert r.notes, "抽不到字段就该记录原因"


def test_line_item_amount_is_a_known_failure() -> None:
    """已知缺陷：多明细行合同的"总金额"是行级字段，我们抽的是第一行。

    这条测试不是为了通过，而是把缺陷**钉在代码里**，防止有人误以为它是准的。
    """
    r = extract(PDF_DIR / "fujian_lab.pdf")
    assert str(r.total_amount) == "135000.00"  # 第一行明细，不是合同总额
