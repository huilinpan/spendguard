"""SG-78：容量基线与查询优化三轮对比基准脚本（禁止跨企业共享缓存，不可外推生产容量）。

在同一批合成数据（默认每企 24 供应商、48 发票、24 未结项，共 2 企业）与固定并发度下，
连续运行 3 轮对照优化前（逐供应商 N+1 扫描）与优化后（单事务本企业预加载）的：
- 单次驾驶舱查询 SQL 次数
- p50 / p95 延迟（ms）
- 最大锁等待（ms）
- 失败率与峰值内存（KiB）
- 逐项金额、权限、期间与证据逐字一致性验证
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
import platform
import sys
import time
import tracemalloc
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from payment_story import TODAY, story  # noqa: E402
from test_obligations import _submit_main  # noqa: E402
from spendguard.app import cockpit, http_models as schema, invoices, obligations, payees, reconciliation, supplier_risk  # noqa: E402
from spendguard.app.workspace import Database  # noqa: E402


from spendguard.app.report_snapshot import consistent_report  # noqa: E402


def _seed_synthetic_scale(db: Database, *, suppliers: int = 24, group: str = "A") -> list:
    users = story(db)
    op, app1, cash, auditor = users[1], users[2], users[4], users[5]
    open_items = []
    for i in range(1, suppliers + 1):
        sname = f"合成基准供应商-{group}-{i:02d}"
        cno = f"CT-BM-{i:02d}"
        # 登记合成合同义务（供争议案例归属校验）与收款账户备案（覆盖 sg_payees 预加载核对）
        obligations.submit(op, _submit_main(contract_no=cno, supplier=sname))
        payees.append(
            op,
            schema.PayeeProposal(
                supplier=sname,
                version=0,
                account=schema.AccountInput(
                    bank_name="合成基准银行",
                    account_name=sname,
                    account_no=f"622202000000{i:04d}",
                ),
                effective_from=TODAY - timedelta(days=30),
            ),
        )
        # 2 张采购发票（含 SKU 单价）
        for j in (1, 2):
            invoices.record(
                op,
                invoices.Invoice(
                    invoice_no=f"INV-BM-{i:02d}-{j}",
                    supplier=sname,
                    net="1000.00",
                    tax="0.00",
                    total="1000.00",
                    purpose="purchase",
                    issued_on=TODAY - timedelta(days=10 - j),
                    original_ref=f"ORIG-{i}-{j}",
                    contract_no=cno,
                    acceptance_ref=f"GR-BM-{i:02d}-{j}",
                    due_on=TODAY,
                    sku=f"SKU-{i:02d}",
                    unit_price="100.00",
                ),
            )
        # 1 条供应商争议案例
        supplier_risk.dispute(
            op,
            supplier_risk.Dispute(
                supplier=sname,
                contract_no=cno,
                reference=f"DISP-BM-{i:02d}",
                reason="基准合成价格核查",
            ),
        )
        open_items.append(
            schema.OpenItemInput(
                counterparty=sname,
                direction="payable",
                source_type="invoice",
                source_ref=f"OI-BM-{i:02d}",
                original_amount="1000.00",
                issued_on=TODAY - timedelta(days=5),
                due_on=TODAY,
            )
        )
    reconciliation.import_open_items(op, schema.OpenItemImportRequest(batch_id="BM-OI", items=open_items))
    return users


class _MeasuredDatabase:
    """Measure the actual transaction of one call without patching a shared connection."""

    def __init__(self, db):
        self.db = db
        self.queries = 0
        self.wait_ms = 0.0

    def __getattr__(self, name):
        return getattr(self.db, name)

    @contextmanager
    def transaction(self):
        start = time.perf_counter()
        with self.db.transaction() as q:
            self.wait_ms = max(self.wait_ms, (time.perf_counter() - start) * 1000)

            def counted(sql, args=()):
                self.queries += 1
                return q(sql, args)

            yield counted


@consistent_report
def _legacy(space):
    return cockpit._build_cockpit_overview(space, as_of=TODAY, preload_supplier_risk=False)


def _overview(space, optimized):
    return cockpit.get_cockpit_overview(space, as_of=TODAY) if optimized else _legacy(space)


def _digest(result):
    return sha256(json.dumps(result, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _percentile(values, p):
    return round(sorted(values)[max(0, (p * len(values) + 99) // 100 - 1)], 3)


def _measure_mode(auditors, expected, *, optimized, concurrency, calls):
    def one(i):
        label = "AB"[i % 2]
        user = auditors[label]
        db = _MeasuredDatabase(user.db)
        started = time.perf_counter()
        try:
            result = _overview(replace(user, db=db), optimized)
            elapsed = (time.perf_counter() - started) * 1000
            digest = _digest(result)
        except Exception:
            elapsed = (time.perf_counter() - started) * 1000
            digest = None
        return dict(company=label, sha256=digest, matches=digest == expected[label], queries=db.queries,
                    latency_ms=round(elapsed, 3), lock_wait_ms=round(db.wait_ms, 3))

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        samples = list(pool.map(one, range(calls)))
    # Profile a separate call. Global allocation tracing distorts concurrent timings.
    tracemalloc.start()
    try:
        sample = _overview(auditors["A"], optimized)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    latencies = [s["latency_ms"] for s in samples]
    failures = sum(s["sha256"] is None for s in samples)
    return {
        "queries_per_call": max(s["queries"] for s in samples),
        "p50_ms": _percentile(latencies, 50), "p95_ms": _percentile(latencies, 95),
        "max_lock_wait_ms": max(s["lock_wait_ms"] for s in samples),
        "failure_rate": round(failures / calls, 4), "failures": failures,
        "peak_memory_kib": round(peak_bytes / 1024, 1),
        "samples": samples, "profile_matches": _digest(sample) == expected["A"],
    }


def _gain_verified(before, after):
    return (len(before) == len(after) == 3
            and all(not r["failures"] and not r["failure_rate"] and r["profile_matches"]
                    and r["samples"] and all(s["matches"] and s["queries"] > 0 for s in r["samples"])
                    for r in before + after)
            and all(a["queries_per_call"] < b["queries_per_call"]
                    and len(a["samples"]) == len(b["samples"])
                    and all(x["company"] == y["company"] and x["queries"] < y["queries"]
                            for x, y in zip(a["samples"], b["samples"]))
                    for b, a in zip(before, after))
            and all(sum(r[key] for r in after) < sum(r[key] for r in before)
                    for key in ("p50_ms", "p95_ms")))


def run_benchmark(*, suppliers: int = 24, concurrency: int = 4, calls_per_round: int = 8) -> dict[str, Any]:
    if suppliers < 1 or concurrency < 1 or calls_per_round < 2:
        raise ValueError("需要两家企业各至少一次请求、正供应商数和正并发度")
    db = Database()
    try:
        users = {k: _seed_synthetic_scale(db, suppliers=suppliers, group=k) for k in "AB"}
        auditors = {k: group[5] for k, group in users.items()}
        refs = {k: _legacy(aud) for k, aud in auditors.items()}
        expected = {k: _digest(res) for k, res in refs.items()}
        markers_ok = all(
            {s["supplier"] for s in res["high_risk_suppliers"]}
            == {f"合成基准供应商-{k.lower()}-{i:02d}" for i in range(1, suppliers + 1)}
            and res["open_risk_case_count"] == suppliers for k, res in refs.items()
        )
        rounds_before, rounds_after = [], []
        for r in range(1, 4):
            for optimized in ((False, True) if r % 2 else (True, False)):
                measured = _measure_mode(auditors, expected, optimized=optimized,
                                         concurrency=concurrency, calls=calls_per_round)
                (rounds_after if optimized else rounds_before).append({"round": r, **measured})
        samples = [s for rnd in rounds_before + rounds_after for s in rnd["samples"]]
        parity_ok = all(s["matches"] for s in samples) and all(
            r["profile_matches"] for r in rounds_before + rounds_after)
        # Mutate only A after the timed rounds. Re-read B first to catch cross-owner or stale reuse.
        supplier_risk.dispute(users["A"][1], supplier_risk.Dispute(
            supplier="合成基准供应商-A-01", contract_no="CT-BM-01", reference="DISP-DELTA", reason="合成增量"))
        fresh = {k: _legacy(auditors[k]) for k in "BA"}
        observed = {k: _digest(_overview(auditors[k], True)) for k in "BA"}
        fresh_expected = {k: _digest(res) for k, res in fresh.items()}
        delta_ok = (fresh["A"]["open_risk_case_count"] == suppliers + 1
                    and expected["A"] != fresh_expected["A"] and expected["B"] == fresh_expected["B"]
                    and observed == fresh_expected)
        foreign = any(s["sha256"] == expected["B" if s["company"] == "A" else "A"] for s in samples)
        foreign |= observed["A"] == expected["B"] or observed["B"] in (expected["A"], fresh_expected["A"])
        isolation_ok = markers_ok and delta_ok and parity_ok and not foreign

        avg_p50_before = round(sum(x["p50_ms"] for x in rounds_before) / 3.0, 3)
        avg_p50_after = round(sum(x["p50_ms"] for x in rounds_after) / 3.0, 3)
        avg_p95_before = round(sum(x["p95_ms"] for x in rounds_before) / 3.0, 3)
        avg_p95_after = round(sum(x["p95_ms"] for x in rounds_after) / 3.0, 3)
        q_before = rounds_before[0]["queries_per_call"]
        q_after = rounds_after[0]["queries_per_call"]
        gain_verified = isolation_ok and _gain_verified(rounds_before, rounds_after)

        return {
            "benchmark": "SG-78-cockpit-n-plus-1-preload",
            "local_hardware_only_not_production_capacity": True,
            "environment": {
                "python": platform.python_version(),
                "os": platform.platform(),
                "suppliers_company_a": suppliers, "suppliers_company_b": suppliers,
                "peak_memory_scope": "separate_single_call", "lock_wait_scope": "transaction_entry",
                "concurrency": concurrency,
                "calls_per_round": calls_per_round,
            },
            "parity_verified": parity_ok,
            "cross_company_isolation_verified": isolation_ok,
            "shared_cross_company_cache_used": foreign,
            "cache_check_scope": "observed_foreign_response_digest_only",
            "expected_sha256": expected, "equal_size_distinct_details": markers_ok,
            "mutation_probe": {"expected": fresh_expected, "observed": observed, "passed": delta_ok},
            "queries_before": q_before,
            "queries_after": q_after,
            "query_reduction_pct": round((q_before - q_after) / q_before * 100.0, 2) if q_before else 0.0,
            "avg_p50_before_ms": avg_p50_before,
            "avg_p50_after_ms": avg_p50_after,
            "avg_p95_before_ms": avg_p95_before,
            "avg_p95_after_ms": avg_p95_after,
            "optimization_gain_verified": gain_verified,
            "recommend_revert": not gain_verified,
            "rounds_before": rounds_before,
            "rounds_after": rounds_after,
        }
    finally:
        db.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--suppliers", type=int, default=24)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--calls", type=int, default=8)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    report = run_benchmark(suppliers=args.suppliers, concurrency=args.concurrency, calls_per_round=args.calls)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
