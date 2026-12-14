"""HTTP endpoints for inspecting and deciding SQLite-persisted approval tickets."""
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from app.core import local_access
from app.services.confirmations import TicketNotFoundError, TicketStateError, confirmations
from app.services.execution_lifecycle import validate_id

router = APIRouter(prefix="/approvals", tags=["approvals"])


def require_approval_auth(request: Request) -> None:
    """Enforce privileged approval token (or local UI session); reject regular MCP tokens."""
    if not local_access.is_approval_authorized(request.scope):
        raise HTTPException(
            status_code=403,
            detail="Privileged approval token required to decide approval tickets",
        )


ApprovalAuthDep = Annotated[None, Depends(require_approval_auth)]


class ApprovalDecisionRequest(BaseModel):
    approved: bool


class ApprovalTicketOut(BaseModel):
    ticket_id: str
    tool_name: str
    arguments: dict[str, Any]
    details: dict[str, Any] | None = None
    source: str
    project: str | None = None
    status: str
    reason: str | None = None
    created_at: str | None = None
    expires_at: str | None = None
    decided_at: str | None = None


@router.get("")
async def list_approval_tickets(
    status: Annotated[Literal["pending", "approved", "denied", "consumed", "expired"] | None, Query()] = "pending",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> list[ApprovalTicketOut]:
    rows = await confirmations.list_tickets(status=status, limit=limit, offset=offset)
    return [ApprovalTicketOut.model_validate(row) for row in rows]


@router.post("/{ticket_id}/decide")
async def decide_approval_ticket(
    ticket_id: str,
    body: ApprovalDecisionRequest,
    _auth: ApprovalAuthDep,
) -> ApprovalTicketOut:
    try:
        validate_id(ticket_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        decided = await confirmations.decide_ticket(ticket_id, approved=body.approved)
    except TicketNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TicketStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ApprovalTicketOut.model_validate(decided)
