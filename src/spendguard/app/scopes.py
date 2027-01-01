"""Server-owned, opt-in organization policy. Legacy tenants have no policy row."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
import secrets
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from ..contracts.budgets import norm_dim
from . import team
from .workspace import WorkspaceError, _digest

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_org_scopes (
        owner TEXT NOT NULL REFERENCES sg_accounts(id), version INTEGER NOT NULL,
        author TEXT NOT NULL, effective_day TEXT NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(owner,version))""",
    """CREATE TABLE IF NOT EXISTS sg_expense_scope (
        owner TEXT NOT NULL REFERENCES sg_accounts(id), claim TEXT NOT NULL,
        department TEXT NOT NULL, project TEXT NOT NULL, PRIMARY KEY(owner,claim))""",
    """CREATE TABLE IF NOT EXISTS sg_expense_batches (
        owner TEXT NOT NULL REFERENCES sg_accounts(id), actor TEXT NOT NULL, key_digest TEXT NOT NULL,
        request_digest TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(owner, actor, key_digest))""",
    "CREATE INDEX IF NOT EXISTS sg_scope_department ON sg_expense_scope(owner,department,project)",
)

# Only these operations have an explicit projection for a restricted session.
PARTITIONED = frozenset({
    "workspace", "scope_info", "leave_team", "expense_queue", "expense_detail", "expense_summary",
    "expense_export", "expense_assistant", "submit_expense", "decide_expense", "withdraw_expense",
    "register_expense", "expense_batch",
})

Code = Annotated[str, Field(pattern=r"^[\w.-]{1,48}$")]
Actor = Annotated[str, Field(pattern="^[a-f0-9]{32}$")]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class Project(Model):
    code: Code
    departments: tuple[Code, ...] = Field(min_length=1, max_length=100)


class Grant(Model):
    actor: Actor
    member_version: int = Field(ge=1, strict=True)
    enterprise: StrictBool = False
    departments: tuple[Code, ...] = Field(default=(), max_length=100)
    projects: tuple[Code, ...] = Field(default=(), max_length=100)
    starts: date | None = None
    ends: date | None = None

    def active(self, day):
        return (self.starts is None or self.starts <= day) and (self.ends is None or self.ends >= day)


class Binding(Model):
    invoice_no: str = Field(min_length=1, max_length=64)
    department: Code
    project: Code | None = None


class Proposal(Model):
    version: int = Field(ge=0, strict=True)
    departments: tuple[Code, ...] = Field(min_length=1, max_length=100)
    projects: tuple[Project, ...] = Field(default=(), max_length=100)
    grants: tuple[Grant, ...] = Field(min_length=1, max_length=500)
    invoices: tuple[Binding, ...] = Field(default=(), max_length=1000)

    @model_validator(mode="after")
    def consistent(self):
        departments = set(self.departments)
        projects = {p.code for p in self.projects}
        for values in (self.departments, [p.code for p in self.projects],
                       [g.actor for g in self.grants], [b.invoice_no for b in self.invoices]):
            if len({norm_dim(v) for v in values}) != len(values):
                raise ValueError("编号或成员重复")
        for project in self.projects:
            if not set(project.departments) <= departments:
                raise ValueError("项目部门不在本企业目录")
        for g in self.grants:
            if (not set(g.departments) <= departments or not set(g.projects) <= projects
                    or g.enterprise and (g.departments or g.projects)
                    or g.starts and g.ends and g.starts > g.ends):
                raise ValueError("请核对成员范围和日期")
        for b in self.invoices:
            if not self.known(b.department, b.project):
                raise ValueError("发票归属无效")
        from ..sensitive import private_fields
        if private_fields([self.departments, [p.code for p in self.projects], [b.invoice_no for b in self.invoices]]):
            raise ValueError("请移除敏感信息")
        return self

    def known(self, department, project):
        return department in self.departments and (not project or any(
            p.code == project and department in p.departments for p in self.projects))


class Activation(Model):
    proposal: Proposal
    preview: str = Field(pattern="^[a-f0-9]{64}$")


@dataclass(frozen=True)
class Access:
    version: int = 0
    enterprise: bool = True
    departments: tuple = ()
    projects: tuple = ()
    temporary: bool = False

    @property
    def can_delegate(self):
        return self.enterprise and not self.temporary

    def permits(self, department, project):
        return self.enterprise or department in self.departments or bool(project and project in self.projects)


def context_id(space):
    if not space.actor or space.access is None:
        return ""
    rights = space.access
    return _digest(json.dumps([space.owner, space.actor, space.member_version, space.role,
                               rights.version, rights.enterprise, rights.departments, rights.projects]))


def policy(q, owner):
    row = q("SELECT version,body FROM sg_org_scopes WHERE owner=? ORDER BY version DESC LIMIT 1",
            (owner,)).fetchone()
    if row is None:
        return None
    body = Proposal.model_validate_json(row[1])
    if row[0] != body.version + 1:
        raise WorkspaceError("授权版本无法核对", 403)
    return body


def access(body, actor, member_version, day=None):
    if body is None:
        return Access()
    grant = next((g for g in body.grants if g.actor == actor and g.member_version == member_version), None)
    if not grant or not grant.active(day or date.today()):
        return Access(body.version + 1, False)
    return Access(body.version + 1, grant.enterprise, grant.departments, grant.projects,
                  bool(grant.starts or grant.ends))


def current(q, space, operation=None):
    body = policy(q, space.owner)
    rights = access(body, space.actor, space.member_version)
    if space.access is not None and rights != space.access:
        raise WorkspaceError("授权已变更，请刷新工作区", 403)
    if operation in {"invite_member", "change_member", "preview_scope", "activate_scope"} and not rights.can_delegate:
        raise WorkspaceError("变更成员和授权须有长期全企业权限", 403)
    if operation and not rights.enterprise and operation not in PARTITIONED:
        raise WorkspaceError("该操作涉及企业整体数据", 403)
    return body, rights


def describe(space):
    with space.db.transaction() as q:
        team.current(q, space)
        body, rights = current(q, space, "scope_info")
        result = dict(version=rights.version, enterprise=rights.enterprise, departments=rights.departments,
                      projects=rights.projects, mode="enforced" if body else "legacy")
        if space.role == "admin" and rights.enterprise and body:
            result["policy"] = body.model_dump(mode="json") | {"version":rights.version}
        return result


def _review(q, space, proposal):
    if space.role != "admin" or not space.actor:
        raise WorkspaceError("仅限企业管理员", 403)
    team.current(q, space)
    old, rights = current(q, space, "preview_scope")
    if proposal.version != rights.version:
        raise WorkspaceError("授权版本已更新", 409)
    people = q("SELECT actor,version,role FROM sg_members WHERE owner=? AND active=1 ORDER BY actor",
               (space.owner,)).fetchall()
    versions = {a:v for a,v,_ in people}
    if any(versions.get(g.actor) != g.member_version for g in proposal.grants):
        raise WorkspaceError("成员归属或版本无效", 409)
    if not any(g.actor == space.actor and g.enterprise and not g.starts and not g.ends for g in proposal.grants):
        raise WorkspaceError("当前管理员须保留长期全企业授权", 409)
    if old:
        # Removing a directory code and reusing it would silently reassign historic objects.
        if not set(old.departments) <= set(proposal.departments) or any(
                project not in proposal.projects for project in old.projects):
            raise WorkspaceError("历史部门和项目归属不可覆盖", 409)
    if proposal.invoices:
        from . import invoices
        valid = invoices.indexed(invoices.rows(q,space.owner))
        for b in proposal.invoices:
            face = valid.get(b.invoice_no, {}).get("face", {})
            if face.get("purpose") != "expense" or face.get("credit_for"):
                raise WorkspaceError("待分配的费用票据无效", 409)
    claims = q("SELECT claim,body FROM sg_expense_events WHERE owner=? AND version=1 ORDER BY claim",
               (space.owner,)).fetchall()
    dimensions = []
    for key, raw in claims:
        claim = json.loads(raw)["claim"]
        dep, project = claim.get("department"), claim.get("project")
        dimensions.append((key, dep, project or "") if proposal.known(dep,project) else (key,"",""))
    day = date.today()
    impact = [access(proposal,a,v,day) for a,v,_ in people]
    fingerprint = json.dumps([space.owner,space.actor,people,day.isoformat(),dimensions,
                              proposal.model_dump(mode="json")], sort_keys=True)
    return dict(version=rights.version, preview=_digest(fingerprint), members=len(people),
                enterprise=sum(g.enterprise for g in impact),
                unmapped=sum(not(g.enterprise or g.departments or g.projects) for g in impact),
                unassigned=sum(not d for _,d,_ in dimensions)), dimensions


def preview(space, body):
    with space.db.transaction() as q:
        return _review(q, space, body)[0]


def activate(space, body):
    with space.db.transaction() as q:
        team._lock(q, space.db, space.owner)
        result, dimensions = _review(q, space, body.proposal)
        if not secrets.compare_digest(result["preview"], body.preview):
            raise WorkspaceError("迁移预览已变化，请重新核对",409)
        version = body.proposal.version + 1
        q("INSERT INTO sg_org_scopes VALUES (?,?,?,?,?)",
          (space.owner,version,space.actor,date.today().isoformat(),body.proposal.model_dump_json()))
        # A later regrant must never bring an old invitation back to life.
        issuers = q("SELECT DISTINCT issuer,issuer_version FROM sg_team_invites WHERE owner=? AND expires>0",
                    (space.owner,)).fetchall()
        for actor, member_version in issuers:
            if not access(body.proposal, actor, member_version).can_delegate:
                q("UPDATE sg_team_invites SET expires=0 WHERE owner=? AND issuer=?", (space.owner, actor))
        for key, department, project in dimensions:
            q("INSERT INTO sg_expense_scope VALUES (?,?,?,?) ON CONFLICT(owner,claim) DO UPDATE "
              "SET department=excluded.department,project=excluded.project",
              (space.owner,key,department,project))
        return dict(version=version, mode="enforced", unmapped=result["unmapped"],
                    unassigned=result["unassigned"])


def filter_sql(rights):
    if rights.enterprise:
        return "", ()
    parts, args = [], []
    for column, values in (("department", rights.departments), ("project", rights.projects)):
        if values:
            parts.append(f"s.{column} IN (" + ",".join("?" for _ in values) + ")")
            args.extend(values)
    return " AND (" + (" OR ".join(parts) or "1=0") + ")", tuple(args)
