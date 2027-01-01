"""合同付款义务、条款证据与补充协议版本管理（SG-05 · V2.0）。

核心硬约束：
1. 全部不可变模型（frozen=True, extra="forbid"），修改与撤销通过追加新版本实现。
2. 金额与比例一律使用 Decimal / Money，禁止 float。
3. 禁止生成不存在的合同引文或页码：每条引文必须能在对应页底本逐字复现且哈希一致。
4. 自动提取、模型建议、缺证及冲突条款与正式确认义务严格隔离；未确认建议不得影响任何正式额度。
5. 主合同与补充协议按 (effective_from, version) 顺序叠加：明确覆盖旧条款时保留未被修改的有效条款；
   无法确定覆盖关系、并发矛盾或节点累计总额/比例异常时标记冲突，交由人工复核。
"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import date
from decimal import Decimal
from typing import Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .documents import PaymentTerm, Ratio
from .enums import PaymentTrigger
from .money import Currency, Money, exact_amount, q2
from .payees import supplier_key

STRICT = ConfigDict(frozen=True, extra="forbid")
_SHA256 = r"^[0-9a-f]{64}$"
_HEX24 = r"^[0-9a-f]{24}$"

ObligationStage = Literal["advance", "progress", "final", "warranty", "other"]
DocumentRole = Literal["main", "supplement"]
OverrideMode = Literal["none", "replace_node", "replace_schedule", "add_node", "remove_node"]
ObligationStatus = Literal["suggested", "confirmed", "revoked", "superseded", "conflict", "missing_evidence"]
DocVersionStatus = Literal["suggested", "confirmed", "revoked"]
ExtractionSource = Literal["rule", "manual", "model_suggestion"]

STAGE_LABELS: dict[str, str] = {
    "advance": "预付款",
    "progress": "进度款",
    "final": "尾款",
    "warranty": "质保金",
    "other": "其他节点",
}

TRIGGER_LABELS: dict[PaymentTrigger, str] = {
    PaymentTrigger.ADVANCE: "合同生效后",
    PaymentTrigger.DELIVERY: "交货后",
    PaymentTrigger.ACCEPTANCE: "验收合格后",
    PaymentTrigger.INVOICE: "开票后",
    PaymentTrigger.MONTHLY: "按月结算",
    PaymentTrigger.FIXED_DATE: "固定日期",
}

AMOUNT_TOLERANCE = Decimal("0.01")
RATIO_TOLERANCE = Decimal("0.0005")


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fmt_pct(ratio: Decimal) -> str:
    """将比例 Decimal 格式化为可读百分比字符串，避免 normalize() 产生科学计数法。"""
    pct = (ratio * Decimal("100")).quantize(Decimal("0.01"))
    text = format(pct, "f").rstrip("0").rstrip(".")
    return f"{text}%"


def pages_digest(pages: Mapping[int, str]) -> str:
    joined = "\n\f\n".join(f"P{page}:{pages[page]}" for page in sorted(pages))
    return text_sha256(joined)


class EvidenceRef(BaseModel):
    """合同义务的原文定位证据。严禁编造页码或引文。"""

    model_config = STRICT

    source_file: str = Field(min_length=1, max_length=200)
    source_hash: str = Field(pattern=_SHA256)
    doc_version: str = Field(min_length=1, max_length=64)
    doc_role: DocumentRole = "main"
    clause_no: str = Field(min_length=1, max_length=64)
    page: int | None = Field(default=None, ge=1)
    quote: str = Field(min_length=1, max_length=1200)
    quote_hash: str = Field(pattern=_SHA256)
    chunk_id: str | None = Field(default=None, max_length=32)
    verified: bool = False
    verify_issue: str | None = Field(default=None, max_length=200)

    @classmethod
    def build(
        cls,
        *,
        source_file: str,
        source_hash: str,
        doc_version: str,
        doc_role: DocumentRole,
        clause_no: str,
        page: int | None,
        quote: str,
        chunk_id: str | None = None,
        verified: bool = False,
        verify_issue: str | None = None,
    ) -> "EvidenceRef":
        return cls(
            source_file=source_file,
            source_hash=source_hash,
            doc_version=doc_version,
            doc_role=doc_role,
            clause_no=clause_no,
            page=page,
            quote=quote,
            quote_hash=text_sha256(quote),
            chunk_id=chunk_id,
            verified=verified,
            verify_issue=verify_issue,
        )

    @model_validator(mode="after")
    def _check_quote(self) -> "EvidenceRef":
        if not self.quote.strip():
            raise ValueError("条款引文不能为空白")
        if self.verified and self.page is None:
            raise ValueError("缺少页码的证据不能标记为已核验")
        if self.verified and self.quote_hash != text_sha256(self.quote):
            raise ValueError("引文摘要与原文不一致")
        return self


def verify_evidence_against_pages(
    evidence: EvidenceRef | None,
    pages: Mapping[int, str],
    *,
    expected_source_hash: str,
) -> tuple[EvidenceRef | None, str | None]:
    """按真实分页底本逐字核验条款证据，绝不接受伪造页码或改写引文。"""
    if evidence is None:
        return None, "缺少合同条款证据（引文与页码）"
    if evidence.source_hash != expected_source_hash:
        issue = "证据来源文件摘要与合同底本不一致"
    elif evidence.page is None:
        issue = "缺少条款来源页码"
    elif evidence.page not in pages:
        issue = f"引用页码第 {evidence.page} 页超出合同实际页范围"
    elif not evidence.quote.strip():
        issue = "条款引文为空"
    elif evidence.quote_hash != text_sha256(evidence.quote):
        issue = "条款引文摘要校验失败"
    elif evidence.quote not in pages[evidence.page]:
        issue = f"引文无法在合同第 {evidence.page} 页原文中逐字复现"
    else:
        return (
            EvidenceRef(
                source_file=evidence.source_file,
                source_hash=evidence.source_hash,
                doc_version=evidence.doc_version,
                doc_role=evidence.doc_role,
                clause_no=evidence.clause_no,
                page=evidence.page,
                quote=evidence.quote,
                quote_hash=evidence.quote_hash,
                chunk_id=evidence.chunk_id,
                verified=True,
                verify_issue=None,
            ),
            None,
        )
    return (
        EvidenceRef(
            source_file=evidence.source_file,
            source_hash=evidence.source_hash,
            doc_version=evidence.doc_version,
            doc_role=evidence.doc_role,
            clause_no=evidence.clause_no,
            page=evidence.page,
            quote=evidence.quote,
            quote_hash=evidence.quote_hash,
            chunk_id=evidence.chunk_id,
            verified=False,
            verify_issue=issue,
        ),
        issue,
    )


class ObligationConfirmation(BaseModel):
    """人工确认或撤销记录。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    status: Literal["confirmed", "revoked"]
    reviewer: str = Field(min_length=1, max_length=64)
    confirmed_on: date
    reference: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=300)


class PaymentObligation(BaseModel):
    """单条合同付款义务节点。"""

    model_config = STRICT

    node_id: str = Field(min_length=1, max_length=32)
    seq: int = Field(ge=1)
    stage: ObligationStage = "other"
    label: str = Field(min_length=1, max_length=80)
    ratio: Ratio | None = None
    amount: Money | None = None
    planned_amount: Money | None = None
    cap_amount: Money | None = None
    per_period_cap: Money | None = None
    trigger: PaymentTrigger
    days_after_trigger: int = Field(default=0, ge=0, le=3650)
    anchor_date: date | None = None
    monthly_start: date | None = None
    monthly_end: date | None = None
    installment_count: int | None = Field(default=None, ge=1, le=600)
    tail_allocation: Literal["last", "first"] = "last"
    condition_text: str = Field(default="", max_length=300)
    requires_acceptance: bool = False
    acceptance_condition: str = Field(default="", max_length=300)
    override_mode: OverrideMode = "none"
    target_node_id: str | None = Field(default=None, min_length=1, max_length=32)
    evidence: EvidenceRef | None = None
    status: ObligationStatus = "suggested"

    @model_validator(mode="after")
    def _check_obligation(self) -> "PaymentObligation":
        if (
            self.override_mode != "remove_node"
            and self.ratio is None
            and self.amount is None
            and self.planned_amount is None
        ):
            raise ValueError(f"付款节点 {self.node_id} 须至少提供付款比例、计划金额或付款金额")
        monies = [m for m in (self.amount, self.planned_amount, self.cap_amount, self.per_period_cap) if m is not None]
        for m in monies:
            if m.amount <= 0:
                raise ValueError(f"付款节点 {self.node_id} 金额或限额须为正数")
        if len({m.currency for m in monies}) > 1:
            raise ValueError(f"付款节点 {self.node_id} 金额、计划额与限额币种不一致")
        start = self.monthly_start or self.anchor_date
        if start is not None and self.monthly_end is not None and self.monthly_end < start:
            raise ValueError(f"付款节点 {self.node_id} 月度截止日期早于起始锚点")
        if self.override_mode in ("replace_node", "remove_node") and not self.target_node_id:
            raise ValueError(f"付款节点 {self.node_id} 声明了 {self.override_mode} 但未指定 target_node_id")
        return self

    def resolved_planned_amount(self, contract_total: Money) -> Money:
        """返回计划金额（未应用上限前），与 cap_amount 分离表达。"""
        if self.planned_amount is not None:
            if self.planned_amount.currency != contract_total.currency:
                raise ValueError(f"节点 {self.node_id} 币种 {self.planned_amount.currency} 与合同 {contract_total.currency} 不一致")
            return self.planned_amount
        if self.amount is not None:
            if self.amount.currency != contract_total.currency:
                raise ValueError(f"节点 {self.node_id} 币种 {self.amount.currency} 与合同 {contract_total.currency} 不一致")
            return self.amount
        if self.ratio is not None:
            return Money(amount=q2(contract_total.amount * self.ratio), currency=contract_total.currency)
        return Money(amount=Decimal("0.00"), currency=contract_total.currency)

    def resolved_amount(self, contract_total: Money) -> Money:
        """按合同生效总额确定节点有效金额（计划金额受 cap_amount 约束，严格 Decimal）。"""
        base = self.resolved_planned_amount(contract_total)
        if self.cap_amount is not None:
            if self.cap_amount.currency != base.currency:
                raise ValueError(f"节点 {self.node_id} 限额币种不一致")
            if base.amount > self.cap_amount.amount:
                return self.cap_amount
        return base

    def resolved_ratio(self, contract_total: Money) -> Decimal:
        if self.ratio is not None:
            return self.ratio
        if contract_total.amount <= 0:
            return Decimal("0")
        return (self.resolved_amount(contract_total).amount / contract_total.amount).quantize(Decimal("0.0001"))

    def to_payment_term(self, contract_total: Money) -> PaymentTerm:
        ratio = self.resolved_ratio(contract_total)
        if ratio > Decimal("1"):
            ratio = Decimal("1")
        return PaymentTerm(
            seq=self.seq,
            ratio=ratio,
            trigger=self.trigger,
            days_after_trigger=self.days_after_trigger,
            planned_amount=self.planned_amount or self.amount,
            cap_amount=self.cap_amount,
            per_period_cap=self.per_period_cap,
            anchor_date=self.anchor_date,
            monthly_start=self.monthly_start,
            monthly_end=self.monthly_end,
            installment_count=self.installment_count,
            tail_allocation=self.tail_allocation,
        )

    def summary_text(self, contract_total: Money | None = None) -> str:
        parts = [f"{self.node_id} {self.label}({STAGE_LABELS[self.stage]})"]
        if self.ratio is not None:
            parts.append(f"比例 {fmt_pct(self.ratio)}")
        if self.planned_amount is not None:
            parts.append(f"计划 {self.planned_amount.amount:.2f} {self.planned_amount.currency}")
        if self.amount is not None:
            parts.append(f"金额 {self.amount.amount:.2f} {self.amount.currency}")
        elif self.planned_amount is None and contract_total is not None:
            amt = self.resolved_amount(contract_total)
            parts.append(f"折算 {amt.amount:.2f} {amt.currency}")
        if self.cap_amount is not None:
            parts.append(f"上限 {self.cap_amount.amount:.2f} {self.cap_amount.currency}")
        if self.per_period_cap is not None:
            parts.append(f"单期上限 {self.per_period_cap.amount:.2f} {self.per_period_cap.currency}")
        trigger_text = TRIGGER_LABELS[self.trigger]
        if self.trigger is PaymentTrigger.FIXED_DATE and self.anchor_date:
            trigger_text = f"{self.anchor_date.isoformat()} 起"
        elif self.trigger is PaymentTrigger.MONTHLY and (self.monthly_start or self.anchor_date):
            start_s = (self.monthly_start or self.anchor_date).isoformat()
            span = f"共{self.installment_count}期" if self.installment_count else (
                f"至{self.monthly_end.isoformat()}" if self.monthly_end else "缺截止/期数"
            )
            trigger_text = f"按月({start_s}起,{span})"
        parts.append(f"{trigger_text}{self.days_after_trigger}天")
        if self.requires_acceptance:
            parts.append("需验收" + (f"({self.acceptance_condition})" if self.acceptance_condition else ""))
        return " · ".join(parts)


class ContractVersionDoc(BaseModel):
    """主合同或补充协议的一个不可变版本快照。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    proposal_id: str = Field(default_factory=lambda: secrets.token_hex(12), pattern=_HEX24)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    contract_no: str = Field(min_length=1, max_length=64)
    supplier: str = Field(min_length=1, max_length=200)
    doc_version: str = Field(min_length=1, max_length=64)
    doc_role: DocumentRole
    source_file: str = Field(min_length=1, max_length=200)
    source_hash: str = Field(pattern=_SHA256)
    signed_on: date
    effective_from: date
    effective_to: date | None = None
    supersedes: str | None = Field(default=None, min_length=1, max_length=64)
    total_amount: Money | None = None
    total_amount_evidence: EvidenceRef | None = None
    requires_acceptance: bool | None = None
    obligations: tuple[PaymentObligation, ...] = ()
    status: DocVersionStatus = "suggested"
    submitted_on: date
    confirmation: ObligationConfirmation | None = None
    extraction_source: ExtractionSource = "rule"
    issues: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_doc(self) -> "ContractVersionDoc":
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError("协议失效日早于生效日")
        if self.signed_on > self.effective_from:
            raise ValueError("签署日晚于生效日，请核实生效日期")
        if self.doc_role == "main" and self.total_amount is None:
            raise ValueError("主合同必须提供合同总金额")
        if self.total_amount is not None and self.total_amount.amount <= 0:
            raise ValueError("合同总金额须为正数")
        node_ids = [o.node_id for o in self.obligations]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("同一版本文档内付款节点 node_id 重复")
        if self.status == "suggested" and self.confirmation is not None:
            raise ValueError("待确认版本不能携带人工确认记录")
        if self.status in ("confirmed", "revoked"):
            if self.confirmation is None or self.confirmation.status != self.status:
                raise ValueError("已确认或已撤销版本必须包含对应的人工确认记录")
            if self.confirmation.confirmed_on < self.submitted_on:
                raise ValueError("确认日期早于提交日期")
        return self


class ObligationDiff(BaseModel):
    """主合同与补充协议之间的变更差异条目。"""

    model_config = STRICT

    node_id: str
    change_type: Literal["added", "modified", "removed", "superseded", "conflict", "total_amount_changed"]
    from_version: str | None = None
    to_version: str
    field_changes: tuple[str, ...] = ()
    before_summary: str = ""
    after_summary: str = ""


class ConflictItem(BaseModel):
    """无法自动覆盖、缺证或金额异常的冲突条目。"""

    model_config = STRICT

    kind: Literal[
        "ambiguous_override",
        "concurrent_conflict",
        "schedule_sum_mismatch",
        "missing_evidence",
        "invalid_evidence",
        "cross_contract",
        "currency_mismatch",
    ]
    node_id: str | None = None
    doc_version: str
    message: str


class ResolvedObligation(BaseModel):
    """按审核日合并后的单条付款义务视图（可区分生效与被覆盖）。"""

    model_config = STRICT

    obligation: PaymentObligation
    source_doc_version: str
    source_doc_role: DocumentRole
    effective_from: date
    effective_to: date | None = None
    resolved_amount: Money | None = None
    resolved_ratio: Decimal | None = None
    confirmation: ObligationConfirmation | None = None
    state: Literal["active", "superseded", "expired"] = "active"
    superseded_by: str | None = None
    history_versions: tuple[str, ...] = ()


class EffectiveSchedule(BaseModel):
    """某一审核日 as_of 的正式合同义务快照（与未确认建议严格隔离）。"""

    model_config = STRICT

    contract_no: str
    supplier: str
    as_of: date
    book_version: int = Field(ge=0)
    has_confirmed_baseline: bool = False
    confirmed_versions: tuple[str, ...] = ()
    pending_versions: tuple[str, ...] = ()
    not_yet_effective_versions: tuple[str, ...] = ()
    expired_versions: tuple[str, ...] = ()
    revoked_versions: tuple[str, ...] = ()
    effective_total_amount: Money | None = None
    total_amount_version: str | None = None
    total_amount_evidence: EvidenceRef | None = None
    effective_requires_acceptance: bool | None = None
    active_obligations: tuple[ResolvedObligation, ...] = ()
    superseded_obligations: tuple[ResolvedObligation, ...] = ()
    pending_obligations: tuple[PaymentObligation, ...] = ()
    diffs: tuple[ObligationDiff, ...] = ()
    pending_diffs: tuple[ObligationDiff, ...] = ()
    conflicts: tuple[ConflictItem, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def is_clean_for_payment(self) -> bool:
        return self.has_confirmed_baseline and not self.conflicts and self.effective_total_amount is not None


def _compare_obligations(
    old: PaymentObligation,
    new: PaymentObligation,
    old_total: Money | None,
    new_total: Money | None,
) -> tuple[str, ...]:
    changes: list[str] = []
    if old.stage != new.stage:
        changes.append(f"类型 {STAGE_LABELS[old.stage]} → {STAGE_LABELS[new.stage]}")
    if old.ratio != new.ratio:
        old_r = fmt_pct(old.ratio) if old.ratio is not None else "未写"
        new_r = fmt_pct(new.ratio) if new.ratio is not None else "未写"
        changes.append(f"比例 {old_r} → {new_r}")
    old_amt = old.resolved_amount(old_total) if old_total is not None else old.amount
    new_amt = new.resolved_amount(new_total) if new_total is not None else new.amount
    if old_amt != new_amt:
        old_s = f"{old_amt.amount:.2f} {old_amt.currency}" if old_amt else "未写"
        new_s = f"{new_amt.amount:.2f} {new_amt.currency}" if new_amt else "未写"
        changes.append(f"金额 {old_s} → {new_s}")
    if old.trigger != new.trigger:
        changes.append(f"触发条件 {TRIGGER_LABELS[old.trigger]} → {TRIGGER_LABELS[new.trigger]}")
    if old.days_after_trigger != new.days_after_trigger:
        changes.append(f"付款期限 {old.days_after_trigger} 天 → {new.days_after_trigger} 天")
    if old.anchor_date != new.anchor_date:
        changes.append(f"固定日期 {old.anchor_date or '无'} → {new.anchor_date or '无'}")
    if old.requires_acceptance != new.requires_acceptance or old.acceptance_condition != new.acceptance_condition:
        changes.append(
            f"验收条件 {'需验收' if old.requires_acceptance else '免验收'}"
            f"({old.acceptance_condition or '无'}) → "
            f"{'需验收' if new.requires_acceptance else '免验收'}({new.acceptance_condition or '无'})"
        )
    if old.condition_text != new.condition_text:
        changes.append(f"付款条件变更")
    return tuple(changes)


def _check_evidence_item(
    ev: EvidenceRef | None,
    *,
    doc_version: str,
    node_id: str | None,
    label: str,
) -> ConflictItem | None:
    if ev is None:
        return ConflictItem(
            kind="missing_evidence",
            node_id=node_id,
            doc_version=doc_version,
            message=f"{label}缺少合同条款引文与页码证据，需补齐后人工核实",
        )
    if ev.page is None:
        return ConflictItem(
            kind="missing_evidence",
            node_id=node_id,
            doc_version=doc_version,
            message=f"{label}缺少来源页码（条款 {ev.clause_no}），禁止编造页码，请核对原件",
        )
    if not ev.verified:
        return ConflictItem(
            kind="invalid_evidence",
            node_id=node_id,
            doc_version=doc_version,
            message=f"{label}条款证据未通过底本核验：{ev.verify_issue or '引文未在原文指定页复现'}",
        )
    return None


def _apply_doc_layer(
    *,
    doc: ContractVersionDoc,
    active_map: dict[str, ResolvedObligation],
    superseded: list[ResolvedObligation],
    diffs: list[ObligationDiff],
    conflicts: list[ConflictItem],
    effective_total: Money | None,
    total_version: str | None,
    total_evidence: EvidenceRef | None,
    effective_requires_acceptance: bool | None,
    seen_same_day_targets: dict[tuple[date, str], str],
    applied_versions: set[str],
    record_evidence_issues: bool = True,
) -> tuple[Money | None, str | None, EvidenceRef | None, bool | None]:
    old_total = effective_total
    if doc.total_amount is not None:
        if effective_total is not None and effective_total.currency != doc.total_amount.currency:
            conflicts.append(
                ConflictItem(
                    kind="currency_mismatch",
                    doc_version=doc.doc_version,
                    message=f"版本 {doc.doc_version} 合同币种 {doc.total_amount.currency} 与原合同 {effective_total.currency} 不一致",
                )
            )
        else:
            if doc.doc_role == "supplement" and effective_total is not None and doc.total_amount != effective_total:
                if record_evidence_issues:
                    ev_issue = _check_evidence_item(
                        doc.total_amount_evidence,
                        doc_version=doc.doc_version,
                        node_id=None,
                        label=f"补充协议 {doc.doc_version} 合同总额变更",
                    )
                    if ev_issue is not None:
                        conflicts.append(ev_issue)
                diffs.append(
                    ObligationDiff(
                        node_id="CONTRACT_TOTAL",
                        change_type="total_amount_changed",
                        from_version=total_version,
                        to_version=doc.doc_version,
                        field_changes=(
                            f"合同总额 {effective_total.amount:.2f} {effective_total.currency} → "
                            f"{doc.total_amount.amount:.2f} {doc.total_amount.currency}",
                        ),
                        before_summary=f"{effective_total.amount:.2f} {effective_total.currency}",
                        after_summary=f"{doc.total_amount.amount:.2f} {doc.total_amount.currency}",
                    )
                )
            effective_total = doc.total_amount
            total_version = doc.doc_version
            total_evidence = doc.total_amount_evidence

    if doc.requires_acceptance is not None:
        effective_requires_acceptance = doc.requires_acceptance

    if doc.doc_role == "main":
        for ob in doc.obligations:
            if record_evidence_issues:
                ev_issue = _check_evidence_item(
                    ob.evidence, doc_version=doc.doc_version, node_id=ob.node_id, label=f"主合同节点 {ob.node_id}"
                )
                if ev_issue is not None:
                    conflicts.append(ev_issue)
            active_map[ob.node_id] = ResolvedObligation(
                obligation=ob,
                source_doc_version=doc.doc_version,
                source_doc_role="main",
                effective_from=doc.effective_from,
                effective_to=doc.effective_to,
                confirmation=doc.confirmation,
                state="active",
                history_versions=(doc.doc_version,),
            )
        applied_versions.add(doc.doc_version)
        return effective_total, total_version, total_evidence, effective_requires_acceptance

    # 补充协议：首先检查是否出现整表替换
    replace_schedule_items = [ob for ob in doc.obligations if ob.override_mode == "replace_schedule"]
    if replace_schedule_items:
        if len(replace_schedule_items) != len(doc.obligations):
            conflicts.append(
                ConflictItem(
                    kind="ambiguous_override",
                    doc_version=doc.doc_version,
                    message=f"补充协议 {doc.doc_version} 同时混合整表替换与局部修改，无法确定覆盖范围",
                )
            )
            return effective_total, total_version, total_evidence, effective_requires_acceptance
        for old_id, old_res in list(active_map.items()):
            superseded.append(
                old_res.model_copy(update={"state": "superseded", "superseded_by": doc.doc_version})
            )
            diffs.append(
                ObligationDiff(
                    node_id=old_id,
                    change_type="superseded",
                    from_version=old_res.source_doc_version,
                    to_version=doc.doc_version,
                    field_changes=("整表替换失效",),
                    before_summary=old_res.obligation.summary_text(old_total),
                    after_summary="",
                )
            )
        active_map.clear()
        for ob in doc.obligations:
            if record_evidence_issues:
                ev_issue = _check_evidence_item(
                    ob.evidence, doc_version=doc.doc_version, node_id=ob.node_id, label=f"补充协议节点 {ob.node_id}"
                )
                if ev_issue is not None:
                    conflicts.append(ev_issue)
            active_map[ob.node_id] = ResolvedObligation(
                obligation=ob,
                source_doc_version=doc.doc_version,
                source_doc_role="supplement",
                effective_from=doc.effective_from,
                effective_to=doc.effective_to,
                confirmation=doc.confirmation,
                state="active",
                history_versions=(doc.doc_version,),
            )
            diffs.append(
                ObligationDiff(
                    node_id=ob.node_id,
                    change_type="added",
                    from_version=None,
                    to_version=doc.doc_version,
                    field_changes=("整表替换新增",),
                    after_summary=ob.summary_text(effective_total),
                )
            )
        applied_versions.add(doc.doc_version)
        return effective_total, total_version, total_evidence, effective_requires_acceptance

    for ob in doc.obligations:
        if record_evidence_issues:
            ev_issue = _check_evidence_item(
                ob.evidence, doc_version=doc.doc_version, node_id=ob.node_id, label=f"补充协议节点 {ob.node_id}"
            )
            if ev_issue is not None:
                conflicts.append(ev_issue)

        mode = ob.override_mode
        if mode == "replace_node":
            target_id = ob.target_node_id or ob.node_id
            prev_same_day = seen_same_day_targets.get((doc.effective_from, target_id))
            if prev_same_day and doc.supersedes != prev_same_day:
                conflicts.append(
                    ConflictItem(
                        kind="concurrent_conflict",
                        node_id=target_id,
                        doc_version=doc.doc_version,
                        message=(
                            f"补充协议 {doc.doc_version} 与同日生效的 {prev_same_day} "
                            f"同时修改节点 {target_id} 且未明确覆盖顺序，需人工核实"
                        ),
                    )
                )
                diffs.append(
                    ObligationDiff(
                        node_id=target_id,
                        change_type="conflict",
                        from_version=prev_same_day,
                        to_version=doc.doc_version,
                        field_changes=("同日多份补充协议冲突",),
                        after_summary=ob.summary_text(effective_total),
                    )
                )
                continue
            existing = active_map.get(target_id)
            if existing is None:
                conflicts.append(
                    ConflictItem(
                        kind="ambiguous_override",
                        node_id=target_id,
                        doc_version=doc.doc_version,
                        message=f"补充协议 {doc.doc_version} 指向覆盖目标 {target_id}，但当前有效条款中不存在该节点",
                    )
                )
                continue
            frozen_old_amt = existing.resolved_amount
            if frozen_old_amt is None and old_total is not None:
                try:
                    frozen_old_amt = existing.obligation.resolved_amount(old_total)
                except ValueError:
                    frozen_old_amt = None
            superseded.append(
                existing.model_copy(
                    update={
                        "state": "superseded",
                        "superseded_by": doc.doc_version,
                        "resolved_amount": frozen_old_amt,
                    }
                )
            )
            if target_id != ob.node_id:
                active_map.pop(target_id, None)
            active_map[ob.node_id] = ResolvedObligation(
                obligation=ob,
                source_doc_version=doc.doc_version,
                source_doc_role="supplement",
                effective_from=doc.effective_from,
                effective_to=doc.effective_to,
                confirmation=doc.confirmation,
                state="active",
                history_versions=(*existing.history_versions, doc.doc_version),
            )
            seen_same_day_targets[(doc.effective_from, ob.node_id)] = doc.doc_version
            seen_same_day_targets[(doc.effective_from, target_id)] = doc.doc_version
            changes = _compare_obligations(existing.obligation, ob, old_total, effective_total)
            diffs.append(
                ObligationDiff(
                    node_id=ob.node_id,
                    change_type="modified",
                    from_version=existing.source_doc_version,
                    to_version=doc.doc_version,
                    field_changes=changes or ("条款原文更新",),
                    before_summary=existing.obligation.summary_text(old_total),
                    after_summary=ob.summary_text(effective_total),
                )
            )
        elif mode == "remove_node":
            target_id = ob.target_node_id or ob.node_id
            existing = active_map.pop(target_id, None)
            if existing is None:
                conflicts.append(
                    ConflictItem(
                        kind="ambiguous_override",
                        node_id=target_id,
                        doc_version=doc.doc_version,
                        message=f"补充协议 {doc.doc_version} 声明取消节点 {target_id}，但未找到对应有效条款",
                    )
                )
                continue
            frozen_old_amt = existing.resolved_amount
            if frozen_old_amt is None and old_total is not None:
                try:
                    frozen_old_amt = existing.obligation.resolved_amount(old_total)
                except ValueError:
                    frozen_old_amt = None
            superseded.append(
                existing.model_copy(
                    update={
                        "state": "superseded",
                        "superseded_by": doc.doc_version,
                        "resolved_amount": frozen_old_amt,
                    }
                )
            )
            seen_same_day_targets[(doc.effective_from, target_id)] = doc.doc_version
            diffs.append(
                ObligationDiff(
                    node_id=target_id,
                    change_type="removed",
                    from_version=existing.source_doc_version,
                    to_version=doc.doc_version,
                    field_changes=("条款已取消",),
                    before_summary=existing.obligation.summary_text(old_total),
                    after_summary="",
                )
            )
        elif mode == "add_node":
            if ob.node_id in active_map:
                conflicts.append(
                    ConflictItem(
                        kind="ambiguous_override",
                        node_id=ob.node_id,
                        doc_version=doc.doc_version,
                        message=f"补充协议 {doc.doc_version} 新增节点 {ob.node_id} 与既有有效节点编号冲突",
                    )
                )
                continue
            active_map[ob.node_id] = ResolvedObligation(
                obligation=ob,
                source_doc_version=doc.doc_version,
                source_doc_role="supplement",
                effective_from=doc.effective_from,
                effective_to=doc.effective_to,
                confirmation=doc.confirmation,
                state="active",
                history_versions=(doc.doc_version,),
            )
            seen_same_day_targets[(doc.effective_from, ob.node_id)] = doc.doc_version
            diffs.append(
                ObligationDiff(
                    node_id=ob.node_id,
                    change_type="added",
                    from_version=None,
                    to_version=doc.doc_version,
                    field_changes=("新增付款节点",),
                    after_summary=ob.summary_text(effective_total),
                )
            )
        else:
            # override_mode == "none"：未声明明确覆盖关系，若与现有同号或同阶段节点重叠，绝不静默覆盖
            overlapping = active_map.get(ob.node_id) or next(
                (r for r in active_map.values() if r.obligation.stage == ob.stage and r.obligation.seq == ob.seq),
                None,
            )
            if overlapping is not None:
                conflicts.append(
                    ConflictItem(
                        kind="ambiguous_override",
                        node_id=ob.node_id,
                        doc_version=doc.doc_version,
                        message=(
                            f"补充协议 {doc.doc_version} 条款 {ob.node_id} 与已有版本 "
                            f"{overlapping.source_doc_version} 节点 {overlapping.obligation.node_id} 存在冲突，"
                            "且未明确声明覆盖关系，需人工核实"
                        ),
                    )
                )
                diffs.append(
                    ObligationDiff(
                        node_id=ob.node_id,
                        change_type="conflict",
                        from_version=overlapping.source_doc_version,
                        to_version=doc.doc_version,
                        field_changes=_compare_obligations(overlapping.obligation, ob, old_total, effective_total)
                        or ("未明确覆盖关系",),
                        before_summary=overlapping.obligation.summary_text(old_total),
                        after_summary=ob.summary_text(effective_total),
                    )
                )
            else:
                conflicts.append(
                    ConflictItem(
                        kind="ambiguous_override",
                        node_id=ob.node_id,
                        doc_version=doc.doc_version,
                        message=(
                            f"补充协议 {doc.doc_version} 节点 {ob.node_id} 未明确声明是新增还是替代旧条款，需人工确认"
                        ),
                    )
                )
                diffs.append(
                    ObligationDiff(
                        node_id=ob.node_id,
                        change_type="conflict",
                        from_version=None,
                        to_version=doc.doc_version,
                        field_changes=("未声明覆盖关系",),
                        after_summary=ob.summary_text(effective_total),
                    )
                )

    applied_versions.add(doc.doc_version)
    return effective_total, total_version, total_evidence, effective_requires_acceptance


def _validate_schedule_totals(
    active: list[ResolvedObligation],
    effective_total: Money | None,
    conflicts: list[ConflictItem],
    superseded: list[ResolvedObligation] | None = None,
    as_of: date | None = None,
) -> list[ResolvedObligation]:
    if not active or effective_total is None:
        return active
    from ..match.schedule import evaluate_monthly_obligation

    enriched: list[ResolvedObligation] = []
    amount_sum = Decimal("0.00")
    ratio_sum = Decimal("0")
    all_have_ratio = True
    for item in active:
        ob = item.obligation
        try:
            amt = ob.resolved_amount(effective_total)
        except ValueError as exc:
            conflicts.append(
                ConflictItem(
                    kind="currency_mismatch",
                    node_id=ob.node_id,
                    doc_version=item.source_doc_version,
                    message=str(exc),
                )
            )
            enriched.append(item)
            continue
        if ob.trigger is PaymentTrigger.MONTHLY and superseded:
            m_eval = evaluate_monthly_obligation(item, superseded, effective_total, as_of or date.today())
            if m_eval.reliable:
                amt = Money(amount=m_eval.total_effective, currency=effective_total.currency)
        if ob.ratio is not None and (ob.amount is not None or ob.planned_amount is not None):
            explicit_amt = ob.planned_amount or ob.amount
            expected_from_ratio = q2(effective_total.amount * ob.ratio)
            if explicit_amt is not None and abs(expected_from_ratio - explicit_amt.amount) > AMOUNT_TOLERANCE:
                conflicts.append(
                    ConflictItem(
                        kind="schedule_sum_mismatch",
                        node_id=ob.node_id,
                        doc_version=item.source_doc_version,
                        message=(
                            f"节点 {ob.node_id} 约定金额 {explicit_amt.amount:.2f} 与按比例 "
                            f"{fmt_pct(ob.ratio)} 折算额 {expected_from_ratio:.2f} 不符"
                        ),
                    )
                )
        ratio = ob.resolved_ratio(effective_total)
        if ob.ratio is None:
            all_have_ratio = False
        amount_sum += amt.amount
        ratio_sum += ratio
        enriched.append(item.model_copy(update={"resolved_amount": amt, "resolved_ratio": ratio}))

    if all_have_ratio and abs(ratio_sum - Decimal("1")) > RATIO_TOLERANCE:
        conflicts.append(
            ConflictItem(
                kind="schedule_sum_mismatch",
                node_id=None,
                doc_version=enriched[-1].source_doc_version,
                message=f"付款节点比例合计为 {fmt_pct(ratio_sum)}，不等于 100%",
            )
        )
    if abs(amount_sum - effective_total.amount) > AMOUNT_TOLERANCE:
        conflicts.append(
            ConflictItem(
                kind="schedule_sum_mismatch",
                node_id=None,
                doc_version=enriched[-1].source_doc_version,
                message=(
                    f"付款节点累计金额 {amount_sum:.2f} {effective_total.currency} "
                    f"与生效合同总额 {effective_total.amount:.2f} {effective_total.currency} 不一致"
                ),
            )
        )
    return sorted(enriched, key=lambda r: (r.obligation.seq, r.obligation.node_id))


class ContractObligationBook(BaseModel):
    """一份合同的付款义务与补充协议台账。documents 只含各 proposal_id 的最新状态。"""

    model_config = STRICT

    contract_no: str = Field(min_length=1, max_length=64)
    supplier: str = Field(min_length=1, max_length=200)
    version: int = Field(ge=0)
    documents: tuple[ContractVersionDoc, ...] = ()
    # 从追加日志恢复撤销之前已确认的版本，不改变当前清单或归档结构。
    prior_confirmations: tuple[ContractVersionDoc, ...] = Field(default=(), exclude=True, repr=False)

    def resolve(self, as_of: date) -> EffectiveSchedule:
        """按审核日 as_of 严格合并已确认且生效的合同版本，完全隔离未确认建议与未生效协议。"""
        confirmed_active: list[ContractVersionDoc] = []
        pending_docs: list[ContractVersionDoc] = []
        future_docs: list[ContractVersionDoc] = []
        expired_docs: list[ContractVersionDoc] = []
        revoked_docs: list[ContractVersionDoc] = []
        conflicts: list[ConflictItem] = []
        warnings: list[str] = []

        prior = {d.proposal_id: d for d in self.prior_confirmations}
        for doc in self.documents:
            if doc.submitted_on > as_of:
                continue
            if doc.status == "revoked" and doc.confirmation.confirmed_on > as_of:
                if doc.proposal_id not in prior:
                    continue
                doc = prior[doc.proposal_id]
            if doc.contract_no != self.contract_no or supplier_key(doc.supplier) != supplier_key(self.supplier):
                conflicts.append(
                    ConflictItem(
                        kind="cross_contract",
                        doc_version=doc.doc_version,
                        message=(
                            f"版本 {doc.doc_version} 归属合同 {doc.contract_no} / {doc.supplier}，"
                            f"与当前台账 {self.contract_no} / {self.supplier} 不一致"
                        ),
                    )
                )
                continue
            if doc.status == "revoked":
                revoked_docs.append(doc)
                continue
            if doc.status == "suggested":
                if doc.submitted_on <= as_of:
                    pending_docs.append(doc)
                continue
            # 已确认版本：遵循确认日期 <= as_of（支持历史回放不泄露未来确认）
            if doc.confirmation is None or doc.confirmation.confirmed_on > as_of:
                if doc.submitted_on <= as_of:
                    pending_docs.append(doc)
                continue
            if doc.effective_from > as_of:
                future_docs.append(doc)
                continue
            if doc.effective_to is not None and doc.effective_to < as_of:
                expired_docs.append(doc)
                continue
            confirmed_active.append(doc)

        # 主合同在前，随后按 (effective_from, version) 排序，保留多份补充协议连续变更顺序
        confirmed_active.sort(key=lambda d: (0 if d.doc_role == "main" else 1, d.effective_from, d.version))
        active_map: dict[str, ResolvedObligation] = {}
        superseded: list[ResolvedObligation] = []
        diffs: list[ObligationDiff] = []
        effective_total: Money | None = None
        total_version: str | None = None
        total_evidence: EvidenceRef | None = None
        effective_requires_acceptance: bool | None = None
        seen_same_day_targets: dict[tuple[date, str], str] = {}
        applied_versions: set[str] = set()

        for doc in confirmed_active:
            effective_total, total_version, total_evidence, effective_requires_acceptance = _apply_doc_layer(
                doc=doc,
                active_map=active_map,
                superseded=superseded,
                diffs=diffs,
                conflicts=conflicts,
                effective_total=effective_total,
                total_version=total_version,
                total_evidence=total_evidence,
                effective_requires_acceptance=effective_requires_acceptance,
                seen_same_day_targets=seen_same_day_targets,
                applied_versions=applied_versions,
                record_evidence_issues=True,
            )

        active_list = _validate_schedule_totals(
            list(active_map.values()), effective_total, conflicts, superseded=superseded, as_of=as_of
        )

        # 为待确认版本生成只读差异预览（绝不污染正式 active_obligations / effective_total_amount）
        pending_obligations: list[PaymentObligation] = []
        pending_diffs: list[ObligationDiff] = []
        if pending_docs:
            preview_map = dict(active_map)
            preview_superseded: list[ResolvedObligation] = []
            preview_conflicts: list[ConflictItem] = []
            preview_total = effective_total
            preview_total_ver = total_version
            preview_total_ev = total_evidence
            preview_req_acc = effective_requires_acceptance
            preview_same_day = dict(seen_same_day_targets)
            preview_applied = set(applied_versions)
            for doc in sorted(pending_docs, key=lambda d: (d.effective_from, d.version)):
                pending_obligations.extend(doc.obligations)
                preview_total, preview_total_ver, preview_total_ev, preview_req_acc = _apply_doc_layer(
                    doc=doc,
                    active_map=preview_map,
                    superseded=preview_superseded,
                    diffs=pending_diffs,
                    conflicts=preview_conflicts,
                    effective_total=preview_total,
                    total_version=preview_total_ver,
                    total_evidence=preview_total_ev,
                    effective_requires_acceptance=preview_req_acc,
                    seen_same_day_targets=preview_same_day,
                    applied_versions=preview_applied,
                    record_evidence_issues=False,
                )
            vers = "、".join(d.doc_version for d in pending_docs)
            warnings.append(f"存在待人工确认的合同/补充协议建议（{vers}），未确认前不影响正式合同金额及到期额度。")

        if future_docs:
            desc = "、".join(f"{d.doc_version}（{d.effective_from} 生效）" for d in future_docs)
            warnings.append(f"存在尚未生效的已确认补充协议：{desc}，截至 {as_of} 未纳入正式额度。")

        if expired_docs:
            desc = "、".join(f"{d.doc_version}（已于 {d.effective_to} 失效）" for d in expired_docs)
            warnings.append(f"存在已失效的协议版本：{desc}。")

        return EffectiveSchedule(
            contract_no=self.contract_no,
            supplier=self.supplier,
            as_of=as_of,
            book_version=self.version,
            has_confirmed_baseline=bool(confirmed_active),
            confirmed_versions=tuple(d.doc_version for d in confirmed_active),
            pending_versions=tuple(d.doc_version for d in pending_docs),
            not_yet_effective_versions=tuple(d.doc_version for d in future_docs),
            expired_versions=tuple(d.doc_version for d in expired_docs),
            revoked_versions=tuple(d.doc_version for d in revoked_docs),
            effective_total_amount=effective_total,
            total_amount_version=total_version,
            total_amount_evidence=total_evidence,
            effective_requires_acceptance=effective_requires_acceptance,
            active_obligations=tuple(active_list),
            superseded_obligations=tuple(superseded),
            pending_obligations=tuple(pending_obligations),
            diffs=tuple(diffs),
            pending_diffs=tuple(pending_diffs),
            conflicts=tuple(conflicts),
            warnings=tuple(warnings),
        )


# ---------------------------------------------------------------- 确定性离线规则提取器

_RE_TOTAL = re.compile(
    r"(?:合同总金额|合同总价|合同总额|调整后合同总额|变更为人民币)"
    r"[^0-9¥￥]{0,16}[¥￥]?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*元"
)
_RE_CLAUSE_HEAD = re.compile(
    r"^(?:第[一二三四五六七八九十百0-9]+[条款项]|\d+(?:\.\d+){1,3}|补充第[一二三四五六七八九十0-9]+条)\s*[:：、.\s]*"
)
_RE_RATIO = re.compile(r"(\d{1,3}(?:\.\d{1,2})?)\s*%")
_RE_MONEY = re.compile(r"(?:人民币|金额为?|计|即|为)?\s*[¥￥]?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*元")
_RE_DAYS = re.compile(r"(?:后|满|内)\s*(\d{1,4})\s*(?:个工作)?[日天]")
_RE_FIXED_DATE = re.compile(r"(\d{4})[-年](\d{1,2})[-月](\d{1,2})日?")
_RE_TARGET_NODE = re.compile(r"(?:替代|覆盖|修改|变更|调整|取消|删除)[^N\n]{0,12}(N\d+)")
_RE_TARGET_SEQ = re.compile(r"(?:替代|覆盖|修改|变更|调整|取消|删除)[^第\n]{0,8}第\s*(\d+|[一二三四五六七八九十])\s*[期笔项节点]")
_RE_NODE_TAG = re.compile(r"\b(N\d+)\b")

_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _parse_cn_or_int(raw: str) -> int:
    return int(raw) if raw.isdigit() else _CN_NUM.get(raw, 1)


def _infer_stage(line: str) -> tuple[ObligationStage, str]:
    if any(k in line for k in ("质保金", "质量保证金", "保修金")):
        return "warranty", "质保金"
    if any(k in line for k in ("预付款", "首付款", "定金", "预付")):
        return "advance", "预付款"
    if any(k in line for k in ("尾款", "余款", "最终款", "结清")):
        return "final", "尾款"
    if any(k in line for k in ("进度款", "到货款", "中期款", "阶段款", "验收款")):
        return "progress", "进度款"
    return "other", "付款节点"


def _infer_trigger(line: str, stage: ObligationStage) -> tuple[PaymentTrigger, int, date | None]:
    fixed = _RE_FIXED_DATE.search(line)
    days_m = _RE_DAYS.search(line)
    days = int(days_m.group(1)) if days_m else 0
    if "满一年" in line or "满1年" in line or "一年后" in line or "1年后" in line:
        days = 365
    if fixed and any(k in line for k in ("固定日期", "于", "之前", "前支付", "起支付")):
        anchor = date(int(fixed.group(1)), int(fixed.group(2)), int(fixed.group(3)))
        return PaymentTrigger.FIXED_DATE, days, anchor
    if any(k in line for k in ("验收合格", "验收满", "验收后", "验收通过", "终验")):
        return PaymentTrigger.ACCEPTANCE, days, None
    if any(k in line for k in ("交货", "到货", "发货", "交付")):
        return PaymentTrigger.DELIVERY, days, None
    if any(k in line for k in ("开票", "收到发票", "发票后")):
        return PaymentTrigger.INVOICE, days, None
    if any(k in line for k in ("按月", "每月")):
        return PaymentTrigger.MONTHLY, days, None
    if stage == "advance" or any(k in line for k in ("签订", "生效", "预付")):
        return PaymentTrigger.ADVANCE, days, None
    return PaymentTrigger.ACCEPTANCE, days, None


def _infer_override(line: str, role: DocumentRole) -> tuple[OverrideMode, str | None]:
    if role == "main":
        return "none", None
    if any(k in line for k in ("全部替代", "整表替换", "重新约定全部付款")):
        return "replace_schedule", None
    if any(k in line for k in ("取消", "删除", "不再支付")):
        m = _RE_TARGET_NODE.search(line)
        if m:
            return "remove_node", m.group(1)
        seq_m = _RE_TARGET_SEQ.search(line)
        if seq_m:
            return "remove_node", f"N{_parse_cn_or_int(seq_m.group(1))}"
    if any(k in line for k in ("新增", "增加一笔", "追加付款节点")):
        return "add_node", None
    if any(k in line for k in ("替代", "覆盖", "修改为", "变更为", "调整为")):
        m = _RE_TARGET_NODE.search(line)
        if m:
            return "replace_node", m.group(1)
        seq_m = _RE_TARGET_SEQ.search(line)
        if seq_m:
            return "replace_node", f"N{_parse_cn_or_int(seq_m.group(1))}"
    return "none", None


def parse_paged_text(raw_text: str) -> dict[int, str]:
    """将带页标记的合成文本解析为 {page_no: text}；无页标记时返回空字典以暴露缺页。"""
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    marker = re.compile(r"^\s*(?:\[\[PAGE\s+(\d+)\]\]|---\s*第\s*(\d+)\s*页\s*---)\s*$", re.MULTILINE)
    matches = list(marker.finditer(normalized))
    if not matches:
        return {}
    pages: dict[int, str] = {}
    for index, match in enumerate(matches):
        page_no = int(match.group(1) or match.group(2))
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(normalized)
        body = normalized[start:end].strip("\n")
        if page_no in pages:
            pages[page_no] = pages[page_no] + "\n" + body
        else:
            pages[page_no] = body
    return pages


def extract_obligations_from_pages(
    *,
    contract_no: str,
    supplier: str,
    doc_version: str,
    doc_role: DocumentRole,
    source_file: str,
    pages: Mapping[int, str],
    signed_on: date,
    effective_from: date,
    submitted_on: date,
    version: int = 1,
    effective_to: date | None = None,
    supersedes: str | None = None,
    currency: Currency = "CNY",
    idempotency_key: str | None = None,
    fallback_total_amount: Money | None = None,
    unpaged_text: str | None = None,
) -> ContractVersionDoc:
    """从分页合同/补充协议原文确定性离线提取待确认付款义务建议（零模型费用）。

    每条引文均取自原文真实行并按页逐字复核；绝不生成不存在的引文或页码。
    当原文无分页标记时，通过 unpaged_text 提取建议并显式保留 page=None（verified=False）。
    """
    if pages:
        src_hash = pages_digest(pages)
        scan_pages: list[tuple[int | None, str]] = [(p, pages[p]) for p in sorted(pages)]
    elif unpaged_text is not None and unpaged_text.strip():
        src_hash = text_sha256(unpaged_text.replace("\r\n", "\n").replace("\r", "\n"))
        scan_pages = [(None, unpaged_text.replace("\r\n", "\n").replace("\r", "\n"))]
    else:
        src_hash = text_sha256(f"{contract_no}:{doc_version}:empty")
        scan_pages = []
    total_amount: Money | None = fallback_total_amount
    total_evidence: EvidenceRef | None = None
    extracted: list[PaymentObligation] = []
    issues: list[str] = []
    seq_counter = 0

    for page_no, page_text in scan_pages:
        for line_idx, raw_line in enumerate(page_text.split("\n"), start=1):
            line = raw_line.strip()
            if not line:
                continue
            head_m = _RE_CLAUSE_HEAD.match(line)
            clause_no = head_m.group(0).strip(" :：、.") if head_m else f"P{page_no or 'X'}-L{line_idx}"

            if re.search(r"\d+\.\d{3,}\s*元|[-−]\s*[￥¥]?\s*\d[\d,.]*\s*元", line):
                raise ValueError("合同金额含负值或超过两位小数，请核实原文")
            if re.search(r"\d+\.\d{3,}\s*%|\d{4,}\s*%", line):
                raise ValueError("付款比例超出可识别精度，请核实原文")
            total_m = _RE_TOTAL.search(line)
            if total_m:
                amt_val = Decimal(total_m.group(1).replace(",", ""))
                total_amount = Money(amount=exact_amount(amt_val), currency=currency)
                ev, issue = verify_evidence_against_pages(
                    EvidenceRef.build(
                        source_file=source_file,
                        source_hash=src_hash,
                        doc_version=doc_version,
                        doc_role=doc_role,
                        clause_no=clause_no,
                        page=page_no,
                        quote=line,
                    ),
                    pages,
                    expected_source_hash=src_hash,
                )
                total_evidence = ev
                if issue:
                    issues.append(issue)

            is_payment_line = any(
                k in line
                for k in ("预付款", "首付款", "进度款", "到货款", "验收款", "尾款", "余款", "质保金", "支付", "付款", "取消", "删除")
            )
            if not is_payment_line:
                continue
            # 跳过纯标题行或纯总金额说明行（不含比例/节点关键词/覆盖关键词）
            ratio_m = _RE_RATIO.search(line)
            money_m = _RE_MONEY.search(line) if not total_m else None
            override_mode, target_node = _infer_override(line, doc_role)
            has_stage_kw = any(k in line for k in ("预付款", "首付款", "进度款", "到货款", "验收款", "尾款", "余款", "质保金", "定金"))
            if override_mode != "remove_node" and not ratio_m and not (money_m and has_stage_kw):
                continue

            seq_counter += 1
            node_tag = _RE_NODE_TAG.search(line)
            node_id = node_tag.group(1) if node_tag else (target_node or f"N{seq_counter}")
            if any(o.node_id == node_id for o in extracted):
                node_id = f"N{seq_counter}"
            stage, label = _infer_stage(line)
            trigger, days, anchor = _infer_trigger(line, stage)
            ratio = (Decimal(ratio_m.group(1)) / Decimal("100")).quantize(Decimal("0.0001")) if ratio_m else None
            amount = Money(amount=exact_amount(Decimal(money_m.group(1).replace(",", ""))), currency=currency) if money_m else None
            req_acc = trigger is PaymentTrigger.ACCEPTANCE or any(k in line for k in ("验收合格", "验收单", "终验"))
            acc_cond = "须提供验收合格记录" if req_acc else ""

            ev, issue = verify_evidence_against_pages(
                EvidenceRef.build(
                    source_file=source_file,
                    source_hash=src_hash,
                    doc_version=doc_version,
                    doc_role=doc_role,
                    clause_no=clause_no,
                    page=page_no,
                    quote=line,
                ),
                pages,
                expected_source_hash=src_hash,
            )
            if issue:
                issues.append(issue)

            extracted.append(
                PaymentObligation(
                    node_id=node_id,
                    seq=seq_counter,
                    stage=stage,
                    label=label,
                    ratio=ratio,
                    amount=amount,
                    trigger=trigger,
                    days_after_trigger=days,
                    anchor_date=anchor,
                    condition_text=line[:300],
                    requires_acceptance=req_acc,
                    acceptance_condition=acc_cond,
                    override_mode=override_mode,
                    target_node_id=target_node,
                    evidence=ev,
                    status="suggested",
                )
            )

    if not pages:
        issues.append("原文缺少分页标记，无法确定页码，禁止编造页码")
    if not extracted and total_amount is None:
        issues.append("未从原文提取到明确的付款义务条款")
    if doc_role == "main" and total_amount is None:
        raise ValueError("主合同原文未提取到合同总金额，且未提供合同总额")

    return ContractVersionDoc(
        version=version,
        idempotency_key=idempotency_key,
        contract_no=contract_no,
        supplier=supplier,
        doc_version=doc_version,
        doc_role=doc_role,
        source_file=source_file,
        source_hash=src_hash,
        signed_on=signed_on,
        effective_from=effective_from,
        effective_to=effective_to,
        supersedes=supersedes,
        total_amount=total_amount,
        total_amount_evidence=total_evidence,
        obligations=tuple(extracted),
        status="suggested",
        submitted_on=submitted_on,
        extraction_source="rule",
        issues=tuple(dict.fromkeys(issues)),
    )


__all__ = [
    "AMOUNT_TOLERANCE",
    "ConflictItem",
    "ContractObligationBook",
    "ContractVersionDoc",
    "DocumentRole",
    "DocVersionStatus",
    "EffectiveSchedule",
    "EvidenceRef",
    "ExtractionSource",
    "ObligationConfirmation",
    "ObligationDiff",
    "ObligationStage",
    "ObligationStatus",
    "OverrideMode",
    "PaymentObligation",
    "RATIO_TOLERANCE",
    "ResolvedObligation",
    "STAGE_LABELS",
    "TRIGGER_LABELS",
    "extract_obligations_from_pages",
    "pages_digest",
    "parse_paged_text",
    "text_sha256",
    "verify_evidence_against_pages",
]
