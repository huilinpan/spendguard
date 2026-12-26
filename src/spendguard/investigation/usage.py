"""调查模型额度（A05 返修）：全局 + 企业双层预算。

- 查重、预扣、扣额在**单一事务**内完成；固定顺序锁全局、企业当日行，失败整体回滚；
- 幂等计费键先占位；并发相同 charge_key 只扣一次，重复请求零额外费用；
- 计费键持久化请求摘要与结算状态；结算/释放条件更新，只生效一次；
- 已知未发送才释放；未知结果保留预留，禁止自动重发；
- 任一维度上限为 0 时禁用真实请求（08）；SQLite 仅离线快测，并发以 PostgreSQL 为准。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any

from .store import Conflict

GLOBAL_BUCKET = "__global__"


class BudgetExceeded(RuntimeError):
    """任一桶不足或未配置上限时整体拒绝（不得部分预扣）。"""


@dataclass(frozen=True)
class Limits:
    global_calls: int = 0
    global_tokens: int = 0
    company_calls: int = 0
    company_tokens: int = 0


@dataclass(frozen=True)
class Reservation:
    company: str
    day: str
    calls: int
    tokens: int
    charge_key: str | None = None


def _now(now: int | None) -> int:
    return int(now if now is not None else time.time())


def _day(now: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def _unique_violation(exc: BaseException) -> bool:
    return type(exc).__name__ in {"UniqueViolation", "IntegrityError"} or "duplicate key" in str(exc).lower()


class UsageLedger:
    def __init__(self, db: Any) -> None:
        self.db = db

    def _lock(self, sql: str) -> str:
        return sql + " FOR UPDATE" if getattr(self.db, "url", None) else sql

    def _init_rows(self, query: Any, company: str, day: str, ts: int) -> None:
        for bucket in (GLOBAL_BUCKET, company):
            query(
                "INSERT INTO sg_inv_usage(bucket,utc_day,calls,reserved_tokens,reported_tokens,updated) "
                "VALUES (?,?,0,0,0,?) ON CONFLICT(bucket,utc_day) DO NOTHING",
                (bucket, day, ts),
            )

    def _ensure_usage_rows(self, company: str, day: str, ts: int) -> None:
        """短事务预建空桶，避免并发首个预扣时在行初始化上互相阻塞。"""
        for bucket in (GLOBAL_BUCKET, company):
            with self.db.transaction() as query:
                query(
                    "INSERT INTO sg_inv_usage(bucket,utc_day,calls,reserved_tokens,reported_tokens,updated) "
                    "VALUES (?,?,0,0,0,?) ON CONFLICT(bucket,utc_day) DO NOTHING",
                    (bucket, day, ts),
                )

    def _usage_row(self, query: Any, bucket: str, day: str) -> tuple[int, int, int]:
        row = query(
            self._lock("SELECT calls,reserved_tokens,reported_tokens FROM sg_inv_usage WHERE bucket=? AND utc_day=?"),
            (bucket, day),
        ).fetchone()
        if not row:
            raise RuntimeError("额度行缺失")
        return int(row[0]), int(row[1]), int(row[2])

    def _check(self, calls: int, reserved: int, reported: int, limits: Limits, *, requested: int,
               tokens: int, side: str) -> None:
        call_limit = limits.global_calls if side == "全局" else limits.company_calls
        token_limit = limits.global_tokens if side == "全局" else limits.company_tokens
        if call_limit <= 0 or token_limit <= 0:
            raise BudgetExceeded("未配置模型调用或 token 上限，禁用真实请求")
        if calls + requested > call_limit:
            raise BudgetExceeded(f"{side}调用次数超出上限")
        if reserved + reported + tokens > token_limit:
            raise BudgetExceeded(f"{side}token 预算不足")

    def _set_usage(self, query: Any, bucket: str, day: str, calls: int, reserved: int, reported: int, ts: int) -> None:
        query(
            "UPDATE sg_inv_usage SET calls=?,reserved_tokens=?,reported_tokens=?,updated=? "
            "WHERE bucket=? AND utc_day=?",
            (calls, reserved, reported, ts, bucket, day),
        )

    # ---------------------------------------------------------------- reserve
    def reserve(
        self,
        company: str,
        *,
        calls: int,
        tokens: int,
        limits: Limits,
        now: int | None = None,
    ) -> Reservation:
        return self._reserve_charge(
            company, charge_key=f"auto:{uuid.uuid4().hex}", request_hash="auto",
            calls=calls, tokens=tokens, limits=limits, now=now,
        )

    def reserve_request(
        self,
        company: str,
        *,
        charge_key: str,
        calls: int,
        tokens: int,
        limits: Limits,
        now: int | None = None,
        request_hash: str | None = None,
    ) -> Reservation:
        if not charge_key:
            raise ValueError("charge_key 不能为空")
        return self._reserve_charge(
            company, charge_key=charge_key, request_hash=request_hash or charge_key,
            calls=calls, tokens=tokens, limits=limits, now=now,
        )

    def _reserve_charge(
        self,
        company: str,
        *,
        charge_key: str,
        request_hash: str,
        calls: int,
        tokens: int,
        limits: Limits,
        now: int | None,
    ) -> Reservation:
        if calls < 0 or tokens < 0:
            raise ValueError("预扣不能为负")
        if calls != 1:
            raise ValueError("每个计费键只支持 calls=1；多次调用必须分别预扣")
        ts = _now(now)
        day = _day(ts)
        self._ensure_usage_rows(company, day, ts)
        try:
            return self._reserve_in_transaction(
                company, charge_key=charge_key, request_hash=request_hash, calls=calls,
                tokens=tokens, limits=limits, ts=ts, day=day,
            )
        except Exception as exc:  # 同一计费键竞争：另一事务已提交，读回原结果
            if not _unique_violation(exc):
                raise
        with self.db.transaction() as query:
            row = query(
                "SELECT request_hash,utc_day,calls,tokens FROM sg_inv_charges WHERE owner=? AND charge_key=?",
                (company, charge_key),
            ).fetchone()
            if not row:
                raise Conflict("计费键竞争未读取到结果")
            if row[0] != request_hash:
                raise Conflict("相同计费键但请求摘要不同")
            if (row[1], int(row[2]), int(row[3])) != (day, calls, tokens):
                raise Conflict("相同计费键但预留参数不同")
            return Reservation(company=company, day=row[1], calls=row[2], tokens=row[3], charge_key=charge_key)

    def _reserve_in_transaction(
        self,
        company: str,
        *,
        charge_key: str,
        request_hash: str,
        calls: int,
        tokens: int,
        limits: Limits,
        ts: int,
        day: str,
    ) -> Reservation:
        with self.db.transaction() as query:
            # 幂等键预读（并发同步点）：同键并发只有一个事务能插入成功
            query(
                "SELECT utc_day,calls,tokens FROM sg_inv_charges WHERE owner=? AND charge_key=?",
                (company, charge_key),
            ).fetchone()
            cur = query(
                "INSERT INTO sg_inv_charges(owner,charge_key,request_hash,utc_day,calls,tokens,created) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(owner,charge_key) DO NOTHING",
                (company, charge_key, request_hash, day, calls, tokens, ts),
            )
            inserted = int(cur.rowcount or 0) == 1
            row = query(
                "SELECT request_hash,utc_day,calls,tokens FROM sg_inv_charges WHERE owner=? AND charge_key=?",
                (company, charge_key),
            ).fetchone()
            if not row:
                raise Conflict("计费键占位失败")
            if row[0] != request_hash:
                raise Conflict("相同计费键但请求摘要不同")
            if not inserted:
                # 已存在的计费键：参数必须完全一致，直接返回原预留（幂等）
                if (row[1], int(row[2]), int(row[3])) != (day, calls, tokens):
                    raise Conflict("相同计费键但预留参数不同")
                return Reservation(company=company, day=row[1], calls=row[2], tokens=row[3], charge_key=charge_key)
            # 2) 锁定两个桶（固定顺序：全局 → 企业）
            global_calls, global_reserved, global_reported = self._usage_row(query, GLOBAL_BUCKET, day)
            company_calls, company_reserved, company_reported = self._usage_row(query, company, day)
            self._check(global_calls, global_reserved, global_reported, limits, requested=calls, tokens=tokens, side="全局")
            self._check(company_calls, company_reserved, company_reported, limits, requested=calls, tokens=tokens, side="企业")
            self._set_usage(query, GLOBAL_BUCKET, day, global_calls + calls, global_reserved + tokens, global_reported, ts)
            self._set_usage(query, company, day, company_calls + calls, company_reserved + tokens, company_reported, ts)
            query(
                "INSERT INTO sg_inv_settlements(owner,charge_key,utc_day,reserved_tokens,settled_tokens,status,updated) "
                "VALUES (?,?,?,?,0,'reserved',?) ON CONFLICT(owner,charge_key) DO NOTHING",
                (company, charge_key, day, tokens, ts),
            )
            return Reservation(company=company, day=day, calls=calls, tokens=tokens, charge_key=charge_key)

    # ---------------------------------------------------------------- settle / release
    def _settlement(self, query: Any, company: str, charge_key: str) -> Any:
        return query(
            self._lock("SELECT utc_day,reserved_tokens,settled_tokens,status FROM sg_inv_settlements "
                       "WHERE owner=? AND charge_key=?"),
            (company, charge_key),
        ).fetchone()

    def _ensure_settlement(self, query: Any, reservation: Reservation, ts: int) -> Any:
        """结算/释放前从数据库核对原始 charge 与 settlement；不得凭空创建。"""
        if not reservation.charge_key:
            raise ValueError("缺少计费键")
        charge = query(
            "SELECT utc_day,calls,tokens FROM sg_inv_charges WHERE owner=? AND charge_key=?",
            (reservation.company, reservation.charge_key),
        ).fetchone()
        if charge is None:
            raise Conflict("计费键未登记，拒绝结算或释放")
        if (int(charge[1]) != reservation.calls or int(charge[2]) != reservation.tokens
                or charge[0] != reservation.day):
            raise Conflict("结算参数与企业/日期/次数/token 不匹配")
        row = self._settlement(query, reservation.company, reservation.charge_key)
        if row is None:
            raise Conflict("计费记录缺失，拒绝结算或释放")
        return row

    def settle(self, reservation: Reservation, *, tokens: int, now: int | None = None) -> None:
        """只结算一次；重复相同结算返回原结果，不一致拒绝。"""
        if tokens < 0 or tokens > reservation.tokens:
            raise ValueError("结算 token 必须在 0 与预留之间")
        ts = _now(now)
        with self.db.transaction() as query:
            row = self._ensure_settlement(query, reservation, ts)
            day, reserved_tokens, settled_tokens, status = row[0], int(row[1]), int(row[2]), row[3]
            if status == "settled":
                if settled_tokens == tokens:
                    return
                raise Conflict("重复结算但用量不一致")
            if status != "reserved":
                raise Conflict(f"计费记录已 {status}，不能结算")
            if day != reservation.day or reserved_tokens != reservation.tokens:
                raise Conflict("计费记录与预留不一致")
            for bucket in (GLOBAL_BUCKET, reservation.company):
                calls, reserved, reported = self._usage_row(query, bucket, reservation.day)
                if reserved < reservation.tokens:
                    raise Conflict("预留已不足，拒绝重复结算")
                self._set_usage(query, bucket, reservation.day, calls, reserved - reservation.tokens,
                                reported + tokens, ts)
            query(
                "UPDATE sg_inv_settlements SET settled_tokens=?,status='settled',updated=? "
                "WHERE owner=? AND charge_key=? AND status='reserved'",
                (tokens, ts, reservation.company, reservation.charge_key),
            )

    def release(self, reservation: Reservation, *, now: int | None = None) -> None:
        """已知未发送才释放；只生效一次，重复释放返回原结果。"""
        ts = _now(now)
        with self.db.transaction() as query:
            row = self._ensure_settlement(query, reservation, ts)
            status = row[3]
            if status == "released":
                return
            if status != "reserved":
                raise Conflict(f"计费记录已 {status}，不能释放")
            for bucket in (GLOBAL_BUCKET, reservation.company):
                calls, reserved, reported = self._usage_row(query, bucket, reservation.day)
                if reserved < reservation.tokens or calls < reservation.calls:
                    raise Conflict("预留已不足，拒绝重复释放")
                self._set_usage(query, bucket, reservation.day, calls - reservation.calls,
                                reserved - reservation.tokens, reported, ts)
            query(
                "UPDATE sg_inv_settlements SET status='released',updated=? WHERE owner=? AND charge_key=? AND status='reserved'",
                (ts, reservation.company, reservation.charge_key),
            )

    def mark_actual(self, company: str, charge_key: str, *, tokens: int, now: int | None = None) -> None:
        """记录已知实耗但不结算：供结算失败后重连对账（幂等、只记一次）。"""
        if tokens < 0:
            raise ValueError("实耗不能为负")
        with self.db.transaction() as query:
            query(
                "UPDATE sg_inv_settlements SET settled_tokens=?,updated=? "
                "WHERE owner=? AND charge_key=? AND status='reserved'",
                (int(tokens), _now(now), company, charge_key),
            )

    def reconcile(self, company: str | None = None) -> int:
        """恢复对账：把已记录实耗的 reserved 预留结算为 reported；幂等。"""
        with self.db.transaction() as query:
            if company is None:
                rows = query(
                    "SELECT owner,charge_key,utc_day,reserved_tokens,settled_tokens "
                    "FROM sg_inv_settlements WHERE status='reserved' AND settled_tokens>0"
                ).fetchall()
            else:
                rows = query(
                    "SELECT owner,charge_key,utc_day,reserved_tokens,settled_tokens "
                    "FROM sg_inv_settlements WHERE status='reserved' AND settled_tokens>0 AND owner=?",
                    (company,),
                ).fetchall()
        done = 0
        for owner, charge_key, day, reserved_tokens, settled_tokens in rows:
            with self.db.transaction() as query:
                row = query(
                    self._lock("SELECT status FROM sg_inv_settlements WHERE owner=? AND charge_key=?"),
                    (owner, charge_key),
                ).fetchone()
                if not row or row[0] != "reserved":
                    continue
                for bucket in (GLOBAL_BUCKET, owner):
                    calls, reserved, reported = self._usage_row(query, bucket, day)
                    if reserved < int(reserved_tokens):
                        raise Conflict("预留不足，无法对账")
                    self._set_usage(query, bucket, day, calls, reserved - int(reserved_tokens),
                                    reported + int(settled_tokens), _now(None))
                cur = query(
                    "UPDATE sg_inv_settlements SET status='settled',updated=? "
                    "WHERE owner=? AND charge_key=? AND status='reserved'",
                    (_now(None), owner, charge_key),
                )
                if int(cur.rowcount or 0) == 1:
                    done += 1
        return done

    def snapshot(self, company: str, *, now: int | None = None) -> dict[str, dict[str, int]]:
        day = _day(_now(now))
        with self.db.transaction() as query:
            result: dict[str, dict[str, int]] = {}
            for name, bucket in (("global", GLOBAL_BUCKET), ("company", company)):
                row = query(
                    "SELECT calls,reserved_tokens,reported_tokens FROM sg_inv_usage WHERE bucket=? AND utc_day=?",
                    (bucket, day),
                ).fetchone()
                values = (0, 0, 0) if not row else (int(row[0]), int(row[1]), int(row[2]))
                result[name] = dict(zip(("calls", "reserved_tokens", "reported_tokens"), values))
            return result


__all__ = ["GLOBAL_BUCKET", "BudgetExceeded", "Limits", "Reservation", "UsageLedger"]
