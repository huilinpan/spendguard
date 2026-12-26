"""网站接口的输入和输出约定。金额和数量的业务校验仍由单据模块负责。"""
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, field_validator

from ..ingest.types import DocType


class Login(BaseModel):
    login: str = Field(min_length=3, max_length=80)
    password: SecretStr = Field(min_length=12, max_length=128)


class Register(Login):
    company: str = Field(min_length=1, max_length=80)
    invite: SecretStr


class Upload(BaseModel):
    filename: str = Field(description="带扩展名的文件名")
    content_b64: str = Field(description="文件字节的 Base64 编码，不含 data: 前缀")
    doc_type: DocType = DocType.CONTRACT
    manual: StrictBool = Field(False, description="为 true 时仅手工录入，不调用外部模型")


class SessionRef(BaseModel):
    session_id: str = Field(min_length=1)


class Confirmation(SessionRef):
    values: dict[str, str] = Field(description="确认后的字段。金额、数量及明细 JSON 均以字符串传入")
    revision: int | None = Field(None, ge=0, strict=True, description="首版为 0，修改时使用上一次确认返回的版本")


class Bundle(BaseModel):
    demo_history: Literal["missing", "empty", "paid", "in_flight"] = "missing"
    sessions: dict[DocType, str] = Field(description="五种单据类型到对应会话 ID 的映射")
    as_of: date | None = Field(None, description="审核日期，省略时使用服务端当日")

    @field_validator("as_of", mode="before")
    @classmethod
    def parse_day(cls, value):
        if value is None or value == "":
            return None
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError("审核日期应为 YYYY-MM-DD")
        return date.fromisoformat(value)


class Error(BaseModel):
    error: str


class Success(BaseModel):
    ok: bool


class Health(Success):
    ocr: bool = Field(description="代表已配置外部识别密钥，不探测模型可用性")


class Record(BaseModel):
    id: str
    case_id: str
    mode: Literal["sample", "uploaded"]
    created: int = Field(description="Unix 毫秒时间戳")
    as_of: str = Field(default="", description="报告审核日；供调查页头显示真实日期")


class WorkspaceInfo(BaseModel):
    company: str
    accounts: bool
    signup: bool
    ocr: bool
    limit: int
    remaining: int
    day: str
    audit_day: date = Field(description="审核与登记在途使用的服务端日历日")
    reports: list[Record]
    capabilities: dict[str, bool] = Field(default_factory=dict)
    provider_label: str = ""


class Draft(BaseModel):
    session_id: str
    source_hash: str
    doc_type: DocType
    filename: str
    provider: str
    notes: list[str]
    read_warning: str | None
    downgraded: list[str]
    source_preview: str
    draft: dict[str, Any]


class Demo(BaseModel):
    as_of: str
    documents: dict[DocType, Draft]


class Confirmed(Success, extra="allow"):
    session_id: str
    revision: int
    doc_type: DocType
    fields: int


class Report(BaseModel):
    # 保留原引擎的审计信息、证据和组装失败时的附加字段。
    model_config = ConfigDict(extra="allow")
    case_id: str
    as_of: str
    mode: Literal["sample", "uploaded"]
    can_pay: bool
    disposition: str
    actual: list[str]
    findings: list[dict[str, Any]]
    coverage: list[dict[str, Any]]
    sources: dict[str, Any]
    warnings: list[str]
    report: str


class BundleResult(Report):
    report_id: str | None = Field(description="归档 ID，访客审核为 null")
