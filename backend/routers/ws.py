import asyncio
from datetime import date

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from redis.exceptions import RedisError

from ..config import settings
from ..services.redis_service import _pool, edition
from .debate import get_debate_by_id

router = APIRouter()


@router.websocket("/ws/debate/{debate_id}")
async def debate_ws(websocket: WebSocket, debate_id: str):
    if websocket.headers.get("origin") not in (None, *settings.CORS_ORIGINS):
        return await websocket.close(code=1008)
    await websocket.accept()
    try:
        day = date.today().isoformat()
        if debate_id in ("today", day):
            for _ in range(360):
                item = await edition(day)
                if item:
                    break
                status = await _pool.get(f"progress:{day}")
                await websocket.send_json({"status": status or "pending"})
                if status in (None, "failed"):
                    return await websocket.close()
                await asyncio.sleep(5)
            else:
                return await websocket.close(code=1013)
        else:
            item = await get_debate_by_id(debate_id)
        await websocket.send_json({**item, "data": item["arguments"], "node": "saved"})
        await websocket.close()
    except HTTPException:
        await websocket.close(code=1008)
    except RedisError:
        await websocket.close(code=1013)
    except (WebSocketDisconnect, OSError):
        pass
