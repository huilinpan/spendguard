"""供应商收款备案。每次申请和决定产生新版本，不存完整账号或户名。"""
from __future__ import annotations

import hashlib
import secrets
import unicodedata
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .documents import PayeeAccount, normalize_party_name


def supplier_key(name: str) -> str:
    # 备案授权必须保留公司后缀，避免将两个法人归为同一主体。
    return unicodedata.normalize("NFKC", name).strip().casefold()


def _fingerprint(salt: str, account: PayeeAccount) -> str:
    holder = normalize_party_name(account.account_name)
    if not holder or not account.bank_name.strip() or not account.account_no.isascii():
        raise ValueError("账户资料不完整")
    return hashlib.sha256(f"{salt}\0{account.account_no}\0{holder}".encode()).hexdigest()


class AccountRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    salt: str = Field(repr=False)
    fingerprint: str = Field(repr=False)
    masked: str = Field(pattern=r"^\*{4,28}[0-9]{4}$")

    @classmethod
    def of(cls, account: PayeeAccount) -> "AccountRef":
        salt = secrets.token_hex(16)
        return cls(salt=salt, fingerprint=_fingerprint(salt, account), masked=account.masked)

    def matches(self, account: PayeeAccount) -> bool:
        return self.fingerprint == _fingerprint(self.salt, account)


class PayeeRegistration(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    proposal_id: str = Field(default_factory=lambda: secrets.token_hex(12), pattern=r"^[0-9a-f]{24}$")
    account: AccountRef
    submitted_on: date
    effective_from: date
    effective_to: date | None = None
    # 仅明确指向前一备案与指定合同的变更能解释合同账户差异。
    contract_no: str | None = Field(default=None, min_length=1, max_length=64)
    replaces: int | None = Field(default=None, ge=1)
    status: Literal["pending", "approved", "rejected"] = "pending"
    decided_on: date | None = None
    reviewer: str | None = Field(default=None, min_length=1, max_length=64)
    reference: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def validate_record(self) -> "PayeeRegistration":
        if self.effective_to and self.effective_to < self.effective_from:
            raise ValueError("备案失效日早于生效日")
        if bool(self.contract_no) != bool(self.replaces) or (self.replaces and self.replaces >= self.version):
            raise ValueError("合同授权必须指向之前的备案")
        fields = (self.decided_on, self.reviewer, self.reference)
        if self.status == "pending":
            if any(fields):
                raise ValueError("待审批记录不能带审批决定")
        elif not all(fields) or self.decided_on < self.submitted_on:
            raise ValueError("审批资料不完整或审批日期早于申请")
        elif self.status == "approved" and self.effective_to and self.decided_on > self.effective_to:
            raise ValueError("审批时备案已失效")
        return self


class PayeeBook(BaseModel):
    """由企业工作区按当前供应商读取。records 只包含每笔备案的最新决定。"""
    model_config = ConfigDict(frozen=True, extra="forbid")

    supplier: str
    version: int = Field(ge=0)
    records: tuple[PayeeRegistration, ...] = ()

    def effective(self, day: date) -> PayeeRegistration | None:
        # 先选当时已审批生效的最新一版，再判断期限，避免到期后旧账号自动复活。
        approved = (r for r in self.records if r.status == "approved"
                    and r.decided_on <= day and r.effective_from <= day)
        entry = max(approved, key=lambda r: (r.effective_from, r.version), default=None)
        if entry and entry.effective_to and entry.effective_to < day:
            return None
        return entry
