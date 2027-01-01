"""Local interview handoff: validate static resources and transport only synthetic input deltas."""
from __future__ import annotations

from decimal import Decimal
from hashlib import sha256
import hmac
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from . import studio_data as book
from .workspace import WorkspaceError

FORMAT = "spendguard-interview-v1"
SAMPLE_SHA = "12b98b255017c2bbba767357164d8258280401770a3d70f5e0bc02b8993477d2"
MAX_BYTES = 65536
MAX_VERSION = 2**53-1
ASSETS = {
    "studio": ("studio.html", "studio.css", "studio.js", "prep.js", "prep.css"),
    "contracts": ("contract-review.html", "contract-review.js", "contract-review.css"),
    "assistant": ("copilot.js", "copilot.css"),
    "workflow": ("workflow.js", "workflow.css"),
    "sheet": ("inspection.js", "inspection.css", "payment-sample.xlsx"),
}
PUBLIC = frozenset(name for group, names in ASSETS.items() for name in names
                   if group != "contracts" and name != "studio.html")


def assets(root: Path):
    def valid(name):
        try:
            path = root / name
            if path.resolve() != path.absolute() or not path.is_file() or not 0 < path.stat().st_size <= 2**21:
                return False
            raw = path.read_bytes()
            if name.endswith(".xlsx"):
                return sha256(raw).hexdigest() == SAMPLE_SHA
            text = raw.decode("utf8")
            if name == "studio.html":
                return all("/interview/" + item in text for item in PUBLIC if item.endswith((".css", ".js")))
            return bool(text.strip()) and "\x00" not in text
        except (OSError, UnicodeError, RuntimeError):
            return False
    return {key: all(valid(name) for name in names) for key, names in ASSETS.items()}


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class Restore(Strict):
    revision: int = Field(ge=1, le=MAX_VERSION)
    content: str = Field(min_length=1, max_length=MAX_BYTES)
    ticket: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    confirm: bool = False


class Row(Strict):
    contract: str = Field(pattern="^HT-[0-9]{3}$")
    first: str = Field(min_length=1, max_length=10)
    second: str = Field(min_length=1, max_length=10)
    third: str = Field(min_length=1, max_length=10)
    invoice: str = Field(min_length=1, max_length=10)


class Packet(Strict):
    format: Literal["spendguard-interview-v1"]
    company: str
    as_of: str
    revision: int = Field(ge=1, le=MAX_VERSION)
    changes: list[Row] = Field(max_length=70)
    digest: str = Field(pattern="^[0-9a-f]{64}$")


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate")
        result[key] = value
    return result


def digest(payload):
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return sha256(raw).hexdigest()


def backup(revision, changes):
    rows = [dict(contract=r["contract"], **{k: book.money(Decimal(r[k])) for k in book.FIELDS})
            for r in changes]
    body = dict(format=FORMAT, company=book.COMPANY, as_of=book.AS_OF.isoformat(),
                revision=revision, changes=rows)
    return body | dict(digest=digest(body))


def decode(content: str):
    try:
        if len(content.encode()) > MAX_BYTES:
            raise ValueError
        packet = Packet.model_validate(json.loads(content, object_pairs_hook=unique_fields))
        if packet.company != book.COMPANY or packet.as_of != book.AS_OF.isoformat():
            raise ValueError
        if packet.digest != digest(packet.model_dump(exclude={"digest"})):
            raise ValueError
    except (ValueError, RecursionError):
        raise WorkspaceError("备份格式、企业、账期或内容摘要不符，请重新选择原始文件。") from None
    return packet


def summary(data):
    dashboard = book.dashboard(data, "")
    return dict(metrics=dashboard["metrics"], payments=dashboard["counts"]["payments"],
                saved=dashboard["counts"]["invoices"]-1000)


def plan(body, secret, data):
    packet = decode(body.content)
    # Bind the preview to the exact file, browser session, role generation and local version.
    message = f"restore:{body.revision}:".encode() + body.content.encode()
    signature = hmac.digest(secret, message, "sha256").hex()
    if body.confirm != (body.ticket is not None):
        raise WorkspaceError("请先预览变更，再明确确认恢复。")
    if body.confirm and not hmac.compare_digest(signature, body.ticket):
        raise WorkspaceError("预览已失效，请在本会话重新核对。", 409)
    # Source versions are informational. All imported rows belong to this local write.
    changes = [row.model_dump() | dict(revision=body.revision) for row in packet.changes]
    candidate = book.build(changes)
    if not all(book.checks(candidate).values()):
        raise WorkspaceError("备份未通过单据与金额核对，未修改记录。")
    return changes, dict(before=summary(data), after=summary(candidate), ticket=signature,
                         digest=packet.digest, source_revision=packet.revision)
