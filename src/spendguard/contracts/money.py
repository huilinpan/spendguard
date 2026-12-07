"""金额与货币。

硬约束（AGENTS.md #3）：金额一律 Decimal，禁止 float。
硬约束（AGENTS.md #8）：Money 不可变。
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Currency = Literal["CNY", "USD", "EUR", "HKD", "JPY"]

CENT = Decimal("0.01")
ZERO = Decimal("0")

# 金额：最多 18 位有效数字，固定 2 位小数（分）
Amount = Annotated[Decimal, Field(max_digits=18, decimal_places=2)]


def q2(value: Decimal) -> Decimal:
    """四舍五入到分（银行家舍入不用，业务上按四舍五入）。"""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


class Money(BaseModel):
    """金额 + 币种。不同币种严禁直接运算。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    amount: Amount
    currency: Currency = "CNY"

    @classmethod
    def of(cls, amount: str | int | Decimal, currency: Currency = "CNY") -> "Money":
        return cls(amount=Decimal(str(amount)), currency=currency)

    def _guard(self, other: "Money") -> None:
        if not isinstance(other, Money):
            raise TypeError(f"Money 只能与 Money 运算，收到 {type(other).__name__}")
        if self.currency != other.currency:
            raise ValueError(f"币种不一致：{self.currency} vs {other.currency}")

    def __add__(self, other: "Money") -> "Money":
        self._guard(other)
        return Money(amount=q2(self.amount + other.amount), currency=self.currency)

    def __sub__(self, other: "Money") -> "Money":
        self._guard(other)
        return Money(amount=q2(self.amount - other.amount), currency=self.currency)

    def __mul__(self, factor: Decimal | int) -> "Money":
        if isinstance(factor, float):
            raise TypeError("禁止 float 参与金额运算")
        return Money(amount=q2(self.amount * Decimal(factor)), currency=self.currency)

    def __neg__(self) -> "Money":
        return Money(amount=-self.amount, currency=self.currency)

    @property
    def is_zero(self) -> bool:
        return self.amount == ZERO

    def __str__(self) -> str:
        return f"{self.amount} {self.currency}"
