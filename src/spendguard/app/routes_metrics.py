"""只读财务指标。"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter
from . import http_models as schema, metrics as financial_metrics
from .routing import Space


def register(router: APIRouter):
    @router.get("/metrics/catalog", tags=["只读财务指标与问答"], summary="查看已授权只读财务指标字典及口径定义")
    def get_metrics_catalog(space: Space):
        return financial_metrics.list_catalog(space)


    @router.get("/metrics/query", tags=["只读财务指标与问答"], summary="按企业权限、时间与账本版本查询单条可逐项重算指标")
    def query_financial_metric(
        space: Space,
        metric_id: schema.MetricId,
        as_of: date | None = None,
        horizon_days: int = 7,
        scenario_mode: str = "delayed",
        match_branch: str = "matched",
        partial_ar_amount: str | None = None,
    ):
        return financial_metrics.query_metric_view(
            space,
            metric_id=metric_id,
            as_of=as_of,
            horizon_days=horizon_days,
            scenario_mode=scenario_mode,
            match_branch=match_branch,
            partial_ar_amount=partial_ar_amount,
        )
