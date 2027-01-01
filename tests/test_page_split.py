"""SG-18（V4.1）混合多页扫描件自动拆页分类、跨采购归组与错归率评测回归测试（PS01–PS10）。

验收标准（依据 01-产品与版本路线.md 与 03-架构与实验约束.md）：
1. 识别与审批彼此独立：auto_approved 恒为 False，只读预分拣不改写草稿或账本；
2. 跨采购混合扫描件能按合同号/订单号/发票号/申请号传递归组，跨采购串组污染数为 0；
3. 支持多页合同续页延续、空白/分隔页过滤、重复扫描页检出；
4. 双单混扫、跨合同双号、弱信号乱码显式退避人工（ambiguous=True），绝不静默错归；
5. 缺任何业务编号的孤立页划入 unassigned_pages 待人工核对；
6. 定量错归率评测器严格按 Decimal 产出 misroute_rate 与 cross_procurement_contamination_count；
7. HTTP 接口访客 403、企业只读 200、输入校验 400。
"""
from __future__ import annotations

from decimal import Decimal
import json
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app.workspace import Workspace
from spendguard.contracts.page_split import PageGoldLabel, PageInput
from spendguard.ingest.page_split import evaluate_misrouting, parse_bundled_pages, split_and_group


def _sample_mixed_bundle() -> tuple[list[PageInput], list[PageGoldLabel]]:
    """构造 14 页跨两笔采购的混合扫描包：
    - 采购 A（HT-2026-A01 / PO-A01 / INV-A01 / REQ-A01）：合同 2 页（含续页）+ 订单 + 收货单 + 发票 + 付款申请（共 6 页）
    - 采购 B（HT-2026-B02 / PO-B02 / INV-B02 / REQ-B02）：合同 + 订单 + 收货单 + 发票 + 付款申请（共 5 页，乱序交错）
    - 噪声与边界页：第 6 页空白分隔页、第 11 页双单混扫歧义页、第 14 页跨合同双号冲突页
    """
    raw_pages = [
        (1, "采购合同\n合同编号：HT-2026-A01\n甲方：澄海设备有限公司\n乙方：向远设备有限公司\n第一条 合同总金额：120000.00元。\n付款条件：首期30%。"),
        (2, "合同续页（第二页）\n第四条 违约责任与验收标准。\n第五条 双方签字盖章页。"),
        (3, "采购订单\n订单编号：PO-A01\n合同编号：HT-2026-A01\n供应商：向远设备有限公司\n订单总额：120000.00元，订购数量：10台。"),
        (4, "增值税专用发票\n发票号码：INV-B02001\n订单编号：PO-B02\n销方名称：蓝海精密有限公司\n价税合计：56500.00元，税率：13%。"),
        (5, "收货验收单\n订单编号：PO-A01\n实收数量：10台，验收合格，收货日期：2026-06-15。"),
        (6, "扫描件封面 / 空白页"),
        (7, "采购合同\n合同编号：HT-2026-B02\n甲方：澄海设备有限公司\n乙方：蓝海精密有限公司\n合同总金额：56500.00元，合同生效日：2026-06-01。"),
        (8, "增值税专用发票\n发票号码：INV-A01001\n订单编号：PO-A01\n销方名称：向远设备有限公司\n价税合计：120000.00元，税率：13%。"),
        (9, "采购订单\n订单编号：PO-B02\n合同编号：HT-2026-B02\n供应商：蓝海精密有限公司\n订单总额：56500.00元，下单日期：2026-06-05。"),
        (10, "付款申请单\n申请单号：REQ-A01\n发票号码：INV-A01001\n本次申请金额：36000.00元，收款单位：向远设备有限公司。"),
        (11, "增值税专用发票 发票号码：INV-MIX999 价税合计：1000元\n同时扫描到 收货验收单 实收数量：5台 验收合格"),
        (12, "收货验收单\n订单编号：PO-B02\n实收数量：5台，验收合格，仓库签收完成。"),
        (13, "付款申请单\n申请单号：REQ-B02\n发票号码：INV-B02001\n本次申请金额：56500.00元，收款单位：蓝海精密有限公司。"),
        (14, "付款申请单\n合同编号：HT-2026-A01\n另关联 合同编号：HT-2026-B02\n本次申请金额：9999.00元。"),
    ]
    pages = [PageInput(page_no=p, text=t, filename="mixed_14p.pdf") for p, t in raw_pages]
    gold = [
        PageGoldLabel(page_no=1, expected_type="contract", expected_group_key="HT-2026-A01"),
        PageGoldLabel(page_no=2, expected_type="contract", expected_group_key="HT-2026-A01"),
        PageGoldLabel(page_no=3, expected_type="purchase_order", expected_group_key="HT-2026-A01"),
        PageGoldLabel(page_no=4, expected_type="invoice", expected_group_key="HT-2026-B02"),
        PageGoldLabel(page_no=5, expected_type="goods_receipt", expected_group_key="HT-2026-A01"),
        PageGoldLabel(page_no=6, expected_type="blank_or_noise", expected_group_key=None),
        PageGoldLabel(page_no=7, expected_type="contract", expected_group_key="HT-2026-B02"),
        PageGoldLabel(page_no=8, expected_type="invoice", expected_group_key="HT-2026-A01"),
        PageGoldLabel(page_no=9, expected_type="purchase_order", expected_group_key="HT-2026-B02"),
        PageGoldLabel(page_no=10, expected_type="payment_request", expected_group_key="HT-2026-A01"),
        PageGoldLabel(page_no=11, expected_type="unknown", expect_ambiguous=True),
        PageGoldLabel(page_no=12, expected_type="goods_receipt", expected_group_key="HT-2026-B02"),
        PageGoldLabel(page_no=13, expected_type="payment_request", expected_group_key="HT-2026-B02"),
        PageGoldLabel(page_no=14, expected_type="unknown", expect_ambiguous=True),
    ]
    return pages, gold


def test_ps01_to_ps06_mixed_two_procurements_continuation_ambiguity_and_zero_misrouting():
    """PS01-PS06: 14 页跨两笔采购乱序混扫拆页、续页延续、空白页过滤、双单/双号退避与 0 错归率验证。"""
    pages, gold = _sample_mixed_bundle()
    res = split_and_group(pages)

    # PS01: 识别与审批独立，auto_approved 恒为 False
    assert res.auto_approved is False
    assert res.total_pages == 14

    # PS02: 第 2 页识别为第 1 页合同的续页并继承 HT-2026-A01
    by_page = {c.page_no: c for c in res.page_classifications}
    assert by_page[2].predicted_type == "contract" and by_page[2].is_continuation is True
    assert by_page[2].extracted_contract_no == "HT-2026-A01"

    # PS03: 第 6 页识别为空白/封面噪声页；第 11 页双单混扫、第 14 页跨合同双号均退避人工
    assert res.blank_or_noise_pages == (6,)
    assert res.ambiguous_pages == (11, 14)
    assert by_page[11].needs_manual_review is True and by_page[14].needs_manual_review is True

    # PS04: 准确归为 2 组完整五单采购（A 含续页共 6 页，B 共 5 页），零跨采购串组污染
    assert len(res.groups) == 2
    by_key = {g.procurement_key: g for g in res.groups}
    assert set(by_key) == {"HT-2026-A01", "HT-2026-B02"}
    assert by_key["HT-2026-A01"].all_pages == (1, 2, 3, 5, 8, 10)
    assert by_key["HT-2026-A01"].complete_five_docs is True
    assert by_key["HT-2026-B02"].all_pages == (4, 7, 9, 12, 13)
    assert by_key["HT-2026-B02"].complete_five_docs is True

    # PS05-PS06: 定量错归率评测严格 Decimal，misroute_rate == 0.0000，contamination == 0
    metrics = evaluate_misrouting(res, gold, max_allowed_misroute_rate=Decimal("0.0500"))
    assert metrics.misrouted_pages == 0
    assert metrics.misroute_rate == Decimal("0.0000")
    assert metrics.abstained_ambiguous_pages == 2 and metrics.expected_ambiguous_pages == 2
    assert metrics.cross_procurement_contamination_count == 0
    assert metrics.groups_exact_match == 2 and metrics.total_expected_groups == 2
    assert metrics.meets_threshold is True


def test_ps07_ps08_orphan_missing_id_duplicate_pages_and_bundled_text_parser():
    """PS07-PS08: 缺编号孤立页进 unassigned、重复扫描页标冲突与 [[PAGE N]] 文本解析。"""
    bundled = (
        "[[PAGE 1]]\n采购合同\n合同编号：HT-DUP-01\n甲方：甲公司\n乙方：乙公司\n合同总金额：50000元。\n"
        "[[PAGE 2]]\n采购合同\n合同编号：HT-DUP-01\n甲方：甲公司\n乙方：乙公司\n合同总金额：50000元。\n"
        "[[PAGE 3]]\n增值税专用发票\n价税合计：50000元，税率：13%，销方名称：无编号公司。\n"
        "[[PAGE 4]]\n乱码扫描 %%% ### ??? 无法辨认文本内容\n"
    )
    pages = parse_bundled_pages(bundled, filename="dup_orphan.pdf")
    assert len(pages) == 4
    res = split_and_group(pages)

    # 第 2 页与第 1 页重复，组内标记冲突与人工复核
    assert res.duplicate_pages == (2,)
    assert len(res.groups) == 1
    assert res.groups[0].needs_manual_review is True
    assert any("重复扫描页" in f for f in res.groups[0].conflict_flags)
    assert len(res.groups[0].missing_doc_types) == 4

    # 第 3 页虽识别为发票但缺所有单据编号 → 划入 unassigned_pages；第 4 页弱信号 → ambiguous + unassigned
    by_p = {c.page_no: c for c in res.page_classifications}
    assert by_p[3].predicted_type == "invoice" and not by_p[3].ambiguous
    assert by_p[4].ambiguous is True
    assert res.unassigned_pages == (3, 4)


@pytest.fixture
def company_http(live_app, monkeypatch):
    state, base = live_app
    sessions: dict[str, Workspace] = {}
    orig_resolve = state.database.resolve
    monkeypatch.setattr(state.database, "resolve", lambda tok: sessions.get(tok, orig_resolve(tok)))

    def make_client(company: str | None = None):
        token = ""
        if company is not None:
            token = "c." + secrets.token_hex(12)
            sessions[token] = Workspace(state.database, "owner-" + secrets.token_hex(6), company)
        opener = build_opener(ProxyHandler({}))

        def request(path: str, payload=None):
            data = json.dumps(payload).encode() if payload is not None else None
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Cookie"] = f"sg_workspace={token}"
            req = Request(f"{base}/api/" + path, data, headers)
            with opener.open(req, timeout=10) as resp:
                return json.load(resp)

        return request

    return state, make_client


def _http_err(fn):
    with pytest.raises(HTTPError) as exc:
        fn()
    return exc.value.code, json.load(exc.value)["error"]


def test_ps09_ps10_http_split_pages_guest_403_validation_and_readonly(company_http):
    """PS09-PS10: HTTP 接口访客 403、空输入 400、已登录企业 200 且只读不改写账本。"""
    _, make_client = company_http
    guest = make_client(None)
    assert _http_err(lambda: guest("ingest/split-pages", {"bundled_text": "[[PAGE 1]]\n采购合同"}))[0] == 403

    co = make_client("拆页测试企业")
    assert _http_err(lambda: co("ingest/split-pages", {"filename": "empty.pdf"}))[0] == 400

    res = co("ingest/split-pages", {
        "filename": "batch_mix.pdf",
        "bundled_text": (
            "[[PAGE 1]]\n采购合同 合同编号：HT-API-1 甲方：A 乙方：B 合同总金额：10000元\n"
            "[[PAGE 2]]\n采购订单 订单编号：PO-API-1 合同编号：HT-API-1 订单总额：10000元\n"
        ),
    })
    assert res["company"] == "拆页测试企业"
    assert res["auto_approved"] is False
    assert len(res["groups"]) == 1
    assert res["groups"][0]["procurement_key"] == "HT-API-1"
    assert res["groups"][0]["all_pages"] == [1, 2]
