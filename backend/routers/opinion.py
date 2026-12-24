from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from fastapi import Request, Response
from starlette.concurrency import run_in_threadpool
from secrets import token_urlsafe
from .debate import parse_id
from ..services.redis_service import _pool, allow_opinion
from ..graph.validation import checked

from ..graph.nodes.opinion import handle_opinion
from ..services.redis_service import append_opinion, get_debate

router = APIRouter(prefix="/api", tags=["opinion"])


class OpinionRequest(BaseModel):
    opinion: str = Field(min_length=1, max_length=1500, pattern=r"\S")


@router.post("/opinion/{debate_id}")
async def submit_opinion(debate_id: str, body: OpinionRequest, request: Request, response: Response):
    date, topic_slug = parse_id(debate_id)
    debate = await get_debate(date, topic_slug)
    if not debate:
        raise HTTPException(status_code=404, detail="Debate not found")

    if not await allow_opinion(request.client.host if request.client else "unknown"):
        raise HTTPException(429, "Please wait a minute before trying again.")
    token = request.cookies.get("cp_session", "")
    uid = await _pool.get(f"session:{token}") if len(token) == 43 else None
    if not uid:
        token, uid = token_urlsafe(32), token_urlsafe(24)
        await _pool.set(f"session:{token}", uid, ex=604800)
        response.set_cookie("cp_session", token, max_age=604800, httponly=True,
                            secure=request.url.scheme == "https", samesite="lax")
    try:
        opinion = await run_in_threadpool(checked, body.opinion)
    except ValueError:
        raise HTTPException(422, "Please revise your opinion.") from None
    try:
        result = await run_in_threadpool(handle_opinion, debate, opinion)
    except Exception:
        raise HTTPException(503, "Analyst unavailable") from None
    entry = {
        "user_opinion": opinion,
        "agent_response": result["response"],
        "followup": result["followup"],
        "mode": result["mode"],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    await append_opinion(date, topic_slug, uid, entry)
    return entry
