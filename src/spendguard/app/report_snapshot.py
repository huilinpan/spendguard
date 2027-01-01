"""Keep cross-service projections and their writes in a single enterprise transaction."""
from contextlib import contextmanager
from dataclasses import replace
from functools import wraps

from . import team, scopes
from .team_access import CheckedDatabase
from .workspace import WorkspaceError


class _BoundTransaction:
    def __init__(self, db, query):
        self.url = db.url
        self.query = query

    @contextmanager
    def transaction(self):
        yield self.query


def consistent_report(fn):
    """Reuse the original connection. Acquire the enterprise lock before checking membership."""
    @wraps(fn)
    def run(space, *args, **kwargs):
        db = space.db
        if isinstance(db, _BoundTransaction):
            return fn(space, *args, **kwargs)
        if not space.company:
            raise WorkspaceError("仅限已登录企业", 403)
        if isinstance(db, CheckedDatabase):
            db = CheckedDatabase(db.space, write=True, operation=db.operation)
        with db.transaction() as q:
            if not isinstance(db, CheckedDatabase):
                team._lock(q, db, space.owner)
            scopes.current(q, space, "enterprise_snapshot")
            bound = replace(space, db=_BoundTransaction(db, q))
            return fn(bound, *args, **kwargs)
    return run
