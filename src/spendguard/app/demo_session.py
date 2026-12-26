"""Isolate public, synthetic examples from enterprise sessions and OCR."""
import os
import re
import secrets
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from . import http_models as schema
from . import ingest_api
from .workspace import Workspace

router = APIRouter(prefix="/api/preview", include_in_schema=False)
COOKIE = "sg_preview"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def ensure_session(request: Request, response: Response):
    if not TOKEN.fullmatch(request.cookies.get(COOKIE, "")):
        response.set_cookie(
            COOKIE, secrets.token_urlsafe(32), httponly=True, samesite="lax",
            secure=bool(os.getenv("RENDER")) or request.url.scheme == "https",
        )


def _demo(request: Request) -> Workspace:
    token = request.cookies.get(COOKIE, "")
    if not TOKEN.fullmatch(token):
        raise HTTPException(401, "请重新打开演示工作台")
    return request.app.state.demo_db.resolve(token)


DemoSpace = Annotated[Workspace, Depends(_demo)]


@router.get("/workspace", response_model=schema.WorkspaceInfo)
def workspace(space: DemoSpace):
    return {**space.status(), "ocr": False, "reports": [], "audit_day": date.today(),
            "capabilities": {"investigation": False}, "provider_label": "disabled"}


@router.post("/sample", response_model=schema.Demo)
def sample(space: DemoSpace):
    return ingest_api.sample_bundle(store=space)


@router.post("/confirm", response_model=schema.Confirmed)
def confirm(body: schema.Confirmation, space: DemoSpace):
    return ingest_api.confirm_document(body.session_id, body.values, store=space, revision=body.revision)


@router.post("/uploaded", response_model=schema.BundleResult)
def uploaded(body: schema.Bundle, space: DemoSpace):
    result = ingest_api.audit_bundle(body.sessions, as_of=body.as_of, store=space)
    if result["mode"] != "uploaded":
        raise HTTPException(400, "请使用已确认的上传示例")
    return {**result, "report_id": None}
