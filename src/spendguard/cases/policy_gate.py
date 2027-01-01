"""候选策略专用的本地拆单对照。使用实际匹配引擎，不读取企业单据。"""
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import json

from ..contracts import History, Money, PaidRecord
from ..match.engine import default_config, evaluate_with_coverage
from ..testing.factories import make_document_set, make_payment


def digest(data) -> str:
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False).encode()).hexdigest()


def _samples():
    # 两个不重合的集合。金额总计分别达到和超过基准线，含跨合同与在途。
    for group, amount, prior, days in (
        ("regression", "900", "1100", (0, 1, 7, 14, 30)),
        ("holdout", "1050", "1000", (2, 6, 15, 25, 29)),
    ):
        for status in ("paid", "in_flight"):
            for day in days:
                yield group, amount, prior, day, status, "same", True
        for kind in ("other_supplier", "self", "future", "below"):
            yield group, amount, "10" if kind == "below" else prior, -1 if kind == "future" else 3, "paid", kind, False


def compare_split_policies(base, threshold: Decimal, window: int) -> tuple[str, dict, dict]:
    """冻结合成样本的实际输入和期望，分别计算基准和候选的召回及误报。"""
    samples = []
    for group, amount, prior, day, status, kind, expected in _samples():
        docs = make_document_set(payment_request=make_payment(requested_amount=Money.of(amount)))
        row = PaidRecord(amount=Money.of(prior), status=status, paid_on=docs.as_of-timedelta(days=day),
                         supplier="另一供应商" if kind == "other_supplier" else docs.contract.supplier.normalized,
                         request_no=docs.payment_request.request_no if kind == "self" else "PRIOR",
                         invoice_no="PREVIOUS", contract_no=docs.contract.contract_no if kind == "self" else "OTHER")
        samples.append((group, docs, History(records=(row,)), expected))
    fingerprint = digest([(g, ds.model_dump(mode="json"), h.model_dump(mode="json"), hit)
                          for g, ds, h, hit in samples])

    def run(line, days):
        config = default_config().model_copy(update={"split_approval_line": line, "split_window_days": days})
        scores = {name: {"hits": 0, "total": 0, "false_positives": 0, "normal": 0}
                  for name in ("regression", "holdout")}
        for group, ds, history, expected in samples:
            _, checks = evaluate_with_coverage(ds, history, config)
            check, = (item for item in checks if item.code == "split_payment")
            score = scores[group]
            score["total" if expected else "normal"] += 1
            score["hits" if expected else "false_positives"] += int(check.hit)
        return scores

    return fingerprint, run(base.split_threshold_cny, base.split_window_days), run(threshold, window)
