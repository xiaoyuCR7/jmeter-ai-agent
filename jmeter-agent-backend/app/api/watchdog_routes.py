"""Read-only HTTP endpoint for WatchdogAgent regression investigation."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services.ai.agents.watchdog_agent import WatchdogAgent

router = APIRouter(tags=['watchdog'])


class WatchdogInvestigateRequest(BaseModel):
    execution_id: str
    deterministic_only: bool = False


@router.post('/watchdog/investigate')
async def investigate_execution(body: WatchdogInvestigateRequest):
    agent = WatchdogAgent()
    try:
        report = await agent.investigate(
            body.execution_id,
            deterministic_only=body.deterministic_only,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        msg = str(exc)
        status_code = 409 if 'parsed report' in msg.lower() else 400
        raise HTTPException(status_code=status_code, detail=msg) from exc
    return report.model_dump()
