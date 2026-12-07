"""从真实 PDF 合同里抽取结构化字段（规则版）。

为什么先做这个：W3 的评测集里合同是"造"出来的，字段天然干净；
真实合同的字段埋在 11–20 页正文里，**抽不出来后面全是垃圾**。
所以真实数据的第一道 holdout 不是匹配引擎，而是这一层。

只抽 5 个字段（够支撑 SpendGuard 用）：
    contract_no / parties / sign_date / total_amount / payment_clause(页 + 原文)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

import fitz  # PyMuPDF

_WS = re.compile(r"[ \t\u3000]+")


@dataclass
class Page:
    no: int
    text: str


@dataclass
class ExtractResult:
    file: str
    pages: int
    contract_no: str | None = None
    party_a: str | None = None
    party_b: str | None = None
    sign_date: date | None = None
    total_amount: Decimal | None = None
    tax_rate: Decimal | None = None
    payment_clause: str | None = None
    payment_page: int | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "file": self.file,
            "pages": self.pages,
            "contract_no": self.contract_no,
            "party_a": self.party_a,
            "party_b": self.party_b,
            "sign_date": self.sign_date.isoformat() if self.sign_date else None,
            "total_amount": str(self.total_amount) if self.total_amount is not None else None,
            "tax_rate": str(self.tax_rate) if self.tax_rate is not None else None,
            "payment_page": self.payment_page,
            "payment_clause": (self.payment_clause or "")[:120],
        }


def read_pages(path: Path) -> list[Page]:
    doc = fitz.open(path)
    pages = [Page(i + 1, _WS.sub(" ", page.get_text())) for i, page in enumerate(doc)]
    doc.close()
    return pages


_RE_NO = re.compile(r"合同编号[：:]?([A-Za-z0-9\[\]（）()\-]{4,40})")
_RE_SIGN = re.compile(r"(?:签订时间|签订日期|签署日期|合同签订日期)[：:]?(\d{4})年(\d{1,2})月(\d{1,2})日")
_RE_TOTAL_STRONG = re.compile(
    r"(?:合同总金额|合同总价|合同金额|总金额(?:[（(]元[)）])?|合计金额|总计)"
    r"[：:]?(?:人民币)?[¥￥]?([0-9][0-9,]*\.\d{2})"
)
_RE_TOTAL_WEAK = re.compile(r"(?:合计|小写)[：:]?(?:人民币)?[¥￥]?([0-9][0-9,]*\.\d{2})")
_RE_TAX = re.compile(r"税率[^0-9%]{0,8}(\d{1,2}(?:\.\d+)?)%")
_RE_PAY = re.compile(r"(付款|支付|结算)")
_RE_PARTY_A = re.compile(r"甲方[（(]?全称[)）]?[：:]([^，。；]{2,60}?)(?:乙方|依据《|$)")
_RE_PARTY_B = re.compile(r"乙方[（(]?全称[)）]?[：:]([^，。；]{2,60}?)(?:依据《|甲方|$)")


def _clean_party(raw: str | None) -> str | None:
    """去掉括号注释："周宁县医院（采购人…）" → "周宁县医院"。"""
    if not raw:
        return None
    name = re.split(r"[（(]", raw)[0].strip()
    return name or None


def _compact(text: str) -> str:
    """去掉所有空白后匹配——PDF 的文字层经常把"合同编号：JD-123"拆成带空格的片段。"""
    return re.sub(r"\s+", "", text)


def _first(pattern: re.Pattern[str], pages: list[Page], *, compact: bool = True) -> str | None:
    for p in pages:
        m = pattern.search(_compact(p.text) if compact else p.text)
        if m:
            return m.group(1) if m.groups() else m.group(0)
    return None


def extract(path: Path) -> ExtractResult:
    pages = read_pages(path)
    full = _compact(" ".join(p.text for p in pages))
    res = ExtractResult(file=path.name, pages=len(pages))

    no = _RE_NO.search(full)
    if no:
        res.contract_no = no.group(1) or None
    else:
        res.notes.append("未找到合同编号")

    sign = _RE_SIGN.search(full)
    if sign:
        try:
            res.sign_date = date(int(sign.group(1)), int(sign.group(2)), int(sign.group(3)))
        except ValueError:
            res.notes.append("签订时间非法")
    else:
        res.notes.append("未找到签订时间")

    total = _RE_TOTAL_STRONG.search(full) or _RE_TOTAL_WEAK.search(full)
    if total:
        res.total_amount = Decimal(total.group(1).replace(",", ""))
    else:
        res.notes.append("未找到总金额")

    tax = _RE_TAX.search(full)
    if tax:
        res.tax_rate = Decimal(tax.group(1)) / 100

    ma, mb = _RE_PARTY_A.search(full), _RE_PARTY_B.search(full)
    res.party_a = _clean_party(ma.group(1) if ma else None)
    res.party_b = _clean_party(mb.group(1) if mb else None)

    # 付款条款：取第一处提到付款/支付的段落所在的页与前后文（这里要用原始文本，保留可读性）
    for p in pages:
        m = _RE_PAY.search(p.text)
        if m:
            start = max(0, m.start() - 40)
            res.payment_clause = p.text[start : m.end() + 120]
            res.payment_page = p.no
            break
    if res.payment_page is None:
        res.notes.append("未找到付款条款")

    return res
