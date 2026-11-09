from __future__ import annotations

import hmac
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from .security import redact_token, redact_value


def public_value(value):
    # Also protect reads of historical records written before persistence-time
    # redaction was introduced. This does not require a configured GitLab client.
    token = os.getenv("GITBARD_GITLAB_TOKEN", "")
    return redact_value(value, lambda text: redact_token(text, token))


def admin_access(request: Request):
    token = os.getenv("GITBARD_ADMIN_TOKEN", "")
    if token and not hmac.compare_digest(
        request.headers.get("authorization", ""), f"Bearer {token}"
    ):
        raise HTTPException(status_code=401, detail="GitBard admin token required")


router = APIRouter(
    prefix="/api/reviews", tags=["reviews"], dependencies=[Depends(admin_access)]
)


def service(request: Request):
    manager = getattr(request.app.state, "reviews", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="Review worker is not running")
    return manager


@router.get("")
def list_runs(request: Request):
    return {
        "runs": public_value(service(request).store.list()),
        "jira": "disabled",
        "bot_user": os.getenv("GITBARD_BOT_USER", "ais-bugbard"),
    }


@router.get("/{run_id}")
def get_run(run_id: str, request: Request):
    run = service(request).store.get(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Review not found")
    return public_value(
        {k: v for k, v in run.items() if k not in {"payload", "delivery"}}
    )


@router.get("/{run_id}/report", response_class=PlainTextResponse)
def get_report(run_id: str, request: Request):
    get_run(run_id, request)
    path = service(request).store.directory / "runs" / run_id / "report.md"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Report not available yet")
    return public_value(path.read_text())


@router.post("/{run_id}/cancel")
def cancel_run(run_id: str, request: Request):
    get_run(run_id, request)
    service(request).store.cancel(run_id)
    return get_run(run_id, request)
