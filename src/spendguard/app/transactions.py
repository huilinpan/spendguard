"""Bounded enterprise writes. Never call providers or background workers in a unit."""
from contextlib import contextmanager
from dataclasses import replace

from . import scopes, team
from .team_access import CheckedDatabase
from .workspace import WorkspaceError, _digest


def request_fingerprint(space, body):
    """Preserve existing batch receipts. The key is separately scoped by owner and actor."""
    return _digest(f"{space.member_version}/{body.model_dump_json()}")


def _identity(space):
    return space.owner, space.actor, space.member_version, space.role, space.access


class _Write:
    def __init__(self, space, operation, query):
        self.url = space.db.url
        self.identity = _identity(space)
        self.operation = operation
        self.query = query
        self.aborted = False

    @contextmanager
    def transaction(self):
        if self.query is None or self.aborted:
            raise WorkspaceError("事务已结束或已中止", 409)
        try:
            yield self.query
        except BaseException:
            self.aborted = True
            raise


@contextmanager
def enterprise_write(space, operation):
    """Lock owner before member, check policy, then let the caller lock/read versions."""
    if not space.company or not space.actor or not team.allowed(space.role, operation, "POST"):
        raise WorkspaceError("当前岗位无此操作权限", 403)
    db = space.db
    if isinstance(db, _Write):
        with db.transaction() as q:
            if db.identity != _identity(space) or db.operation != operation:
                raise WorkspaceError("不可跨成员或操作复用事务", 403)
            yield space, q
        return
    if isinstance(db, CheckedDatabase):
        if not db.write or db.operation != operation or _identity(db.space) != _identity(space):
            raise WorkspaceError("请求与事务不匹配", 403)
    else:
        db = CheckedDatabase(space, True, operation)
    with db.transaction() as q:
        unit = _Write(space, operation, q)
        try:
            yield replace(space, db=unit), q
            if unit.aborted:
                raise WorkspaceError("子操作失败，已取消整笔变更", 409)
            scopes.current(q, space, operation)
        finally:
            unit.query = None
