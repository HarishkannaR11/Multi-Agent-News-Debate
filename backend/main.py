from fastapi import FastAPI
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from fastapi.middleware.cors import CORSMiddleware

from .config import settings
from .routers import debate, opinion, ws, observability
from .scheduler import start_scheduler, _scheduler
from .services.redis_service import _pool
from contextlib import asynccontextmanager

@asynccontextmanager
async def lifespan(app):
    start_scheduler()
    try:
        yield
    finally:
        _scheduler.shutdown(wait=False)
        await _pool.aclose()


app = FastAPI(title="News Debate System", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(observability.Traffic)
app.include_router(observability.router)
app.include_router(debate.router)
app.include_router(opinion.router)
app.include_router(ws.router)


@app.exception_handler(RedisError)
async def storage_error(request, exc):
    return JSONResponse({"detail": "Storage unavailable"}, status_code=503)
