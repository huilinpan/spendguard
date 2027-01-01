"""Pre-split HTTP contract. No response payloads or login data in the fixture."""
import hashlib
import json
from pathlib import Path

from spendguard.app import web, team
from spendguard.app.team_access import EnterpriseRoute
from test_p2_assistant import _Client

FIXTURE = Path(__file__).with_name("service_contract.json")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def contract():
    spec = web.create_app().openapi()
    operations = {}
    for route in web.router.routes:
        assert isinstance(route, EnterpriseRoute)
        for method in route.methods:
            key = method + " " + route.path
            assert key not in operations
            op = spec["paths"][route.path][method.lower()]
            permission = (team.GET_ACCESS if method == "GET" else team.POST_ACCESS).get(route.name)
            protected = "space" in route.endpoint.__annotations__
            assert not protected or permission, key
            operations[key] = dict(name=route.name, permission=permission, workspace=protected,
                                   responses=sorted(op["responses"]), sha256=digest(op))
    schemas = spec["components"]["schemas"]
    return dict(operations=operations, schemas={k:digest(v) for k,v in schemas.items()},
                api=digest(spec))


def samples(base):
    client = _Client(base)
    paths = ["/api/health", "/api/cases", "/api/cases/not-found", "/api/team", "/api/expenses",
             "/api/ledger", "/api/metrics/query", "/api/treasury/accounts", "/api/expenses/summary"]
    rows = {}
    for path in paths:
        status, data = client.req("GET", path)
        rows[path] = dict(status=status, sha256=digest(data))
    return rows


def test_prior_operations_and_schema_are_preserved(live_app):
    before = json.loads(FIXTURE.read_text(encoding="utf8"))
    after = contract()
    for group in ("operations", "schemas"):
        assert {k:after[group][k] for k in before[group]} == before[group]
    public = {k for k, v in before["operations"].items() if not v["workspace"]}
    assert {k for k, v in after["operations"].items() if not v["workspace"]} == public
    assert samples(live_app[1]) == before["samples"]
    assert not any(team.allowed(role, "unregistered_business_action", method)
                   for role in team.PERMISSIONS for method in ("POST", "GET"))


def test_routes_separated_by_domain():
    origins = {r.name:r.endpoint.__module__.split(".")[-1] for r in web.router.routes}
    assert origins["query_financial_metric"] == "routes_metrics"
    assert origins["record_invoice"] == "routes_procurement"
    assert origins["post_reconciliation_allocation"] == "routes_settlements"
    assert origins["post_internal_transfer"] == "routes_funds"
    assert origins["post_executive_qa"] == "routes_assistant"
