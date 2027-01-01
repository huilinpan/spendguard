"""SG-78：容量基线与查询优化（三轮对照 p50/p95/锁等待/失败率/SQL 次数，逐项金额权限一致，严禁跨企业共享缓存）。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_bench():
    spec = importlib.util.spec_from_file_location("sg78_capacity_baseline", ROOT / "scripts" / "sg78_capacity_baseline.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_sg78_three_round_optimization_reduces_queries_and_preserves_exact_parity() -> None:
    """验收：同一批合成数据与并发度下三轮对照，SQL 次数显著下降、延迟改善、输出逐字一致且跨企业零串数。"""
    bench = _load_bench()
    rep = bench.run_benchmark(suppliers=16, concurrency=4, calls_per_round=6)

    assert rep["local_hardware_only_not_production_capacity"] is True
    assert rep["shared_cross_company_cache_used"] is False
    assert rep["parity_verified"] is True
    assert rep["cross_company_isolation_verified"] is True
    assert len(rep["rounds_before"]) == 3 and len(rep["rounds_after"]) == 3

    # N+1 预加载优化后单次 SQL 查询次数显著降低（至少降低 50% 以上）
    assert rep["queries_after"] < rep["queries_before"]
    assert rep["query_reduction_pct"] >= 50.0
    assert all(r["failure_rate"] == 0.0 for r in rep["rounds_after"])
    assert all(r["p50_ms"] >= 0 and r["p95_ms"] >= r["p50_ms"] and r["max_lock_wait_ms"] >= 0 for r in rep["rounds_after"])
    assert rep["optimization_gain_verified"] is True
    assert rep["recommend_revert"] is False
