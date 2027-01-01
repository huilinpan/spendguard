"""Guard free text at persistence and presentation boundaries, never transform amounts."""
import re
import unicodedata

_CREDENTIAL = re.compile(
    r"(?:\b(?:api[_-]?key|password|access[_-]?token|secret|authorization)\s*[:=]\s*\S+"
    r"|\bbearer\s+[a-z0-9._-]+|(?<![a-z0-9])sk-[a-z0-9_-]{8,})", re.I)
_ACCOUNT = re.compile(
    r"(?:银行卡号?|银行账[户号]|账号|卡号|bank[_ ]?account|iban)\s*[:=]?\s*[a-z]{0,2}(?:\d[ -]?){8,34}"
    r"|(?<![a-z0-9.])(?:\d[ -]?){15,18}\d(?![a-z0-9.])", re.I)


def private_text(value):
    if not isinstance(value, str):
        return False
    s = unicodedata.normalize("NFKC", value)
    return bool(_CREDENTIAL.search(s) or _ACCOUNT.search(s))


def private_fields(item):
    if isinstance(item, dict):
        return any(str(k).lower() in {"api_key", "apikey", "password", "credential", "access_token",
                    "bank_account", "account_number", "authorization", "private_key", "cookie", "secret"}
                   or private_fields(v) for k,v in item.items())
    if isinstance(item, (list, tuple)):
        return any(private_fields(v) for v in item)
    return private_text(item)


def csv_label(value):
    if not isinstance(value, str):
        return value
    if private_text(value) or re.search(r"(?<!\d)\d{12,}(?!\d)", value):
        return "[已隐藏]"
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value
