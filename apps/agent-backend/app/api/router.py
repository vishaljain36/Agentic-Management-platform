from typing import Optional
from fastapi import APIRouter, Depends, Request, Query
from app.api.v1 import agents, auth, workflow, rag, billing, telemetry
from app.core.security import AuthenticatedUser, get_current_user

api_router = APIRouter()

api_router.include_router(auth.router, prefix="/auth", tags=["Auth"])

# Direct alias for SSE streaming endpoint: /api/v1/stream/{run_id}
@api_router.get("/stream/{run_id}", tags=["Workflow"])
async def direct_stream(
    request: Request,
    run_id: str,
    prompt: Optional[str] = None,
    require_hitl: bool = False,
    workspace_id: Optional[str] = Query(None),
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    return await workflow.stream_workflow_run(
        request=request,
        run_id=run_id,
        prompt=prompt,
        require_hitl=require_hitl,
        workspace_id=workspace_id,
        current_user=current_user,
    )

api_router.include_router(agents.router, prefix="/agents", tags=["Agents"])
api_router.include_router(workflow.router, prefix="/workflow", tags=["Workflow"])
api_router.include_router(rag.router, prefix="/rag", tags=["RAG / Knowledge Vault"])
api_router.include_router(billing.router, tags=["Billing"])
api_router.include_router(telemetry.router, prefix="/admin/telemetry", tags=["Admin Telemetry"])

