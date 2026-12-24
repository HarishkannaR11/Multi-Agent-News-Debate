import re
from datetime import date
from fastapi import APIRouter, HTTPException

from ..services.redis_service import list_debates, get_debate, edition

router = APIRouter(prefix="/api", tags=["debates"])


@router.get("/debates")
async def get_debates():
    return await list_debates()


def parse_id(value: str):
    day, _, slug = value.partition(":")
    try:
        if date.fromisoformat(day).isoformat() == day and re.fullmatch("[a-z0-9-]{1,60}", slug):
            return day, slug
    except ValueError:
        pass
    raise HTTPException(422, "Expected YYYY-MM-DD:topic-slug")


@router.get("/debate/{debate_id}")
async def get_debate_by_id(debate_id: str):
    if debate_id == "today":
        debate = await edition(date.today().isoformat())
    else:
        debate = await get_debate(*parse_id(debate_id))
    if not debate:
        raise HTTPException(404, "Debate not found")
    return {"id": debate_id, **debate}
