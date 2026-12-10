from __future__ import annotations

import asyncio

from fastapi import APIRouter
from sqlalchemy import text

from app.api.dependencies import AppState, AppStateDep

router = APIRouter()


async def _check_postgres(state: AppState) -> dict:
    try:
        async with state.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001 - any dependency failure makes the check unhealthy
        return {"status": "unhealthy"}

    return {"status": "healthy"}


async def _check_qdrant(state: AppState) -> dict:
    try:
        await state.qdrant_store.health_check()
    except Exception:  # noqa: BLE001 - any dependency failure makes the check unhealthy
        return {"status": "unhealthy"}

    return {"status": "healthy"}


async def _check_redis(state: AppState) -> dict:
    try:
        await state.redis.ping()
    except Exception:  # noqa: BLE001 - any dependency failure makes the check unhealthy
        return {"status": "unhealthy"}

    return {"status": "healthy"}


@router.get("/health")
async def health(state: AppStateDep) -> dict:
    pg, qd, rd = await asyncio.gather(
        _check_postgres(state),
        _check_qdrant(state),
        _check_redis(state),
    )

    all_healthy = (
        pg["status"] == "healthy"
        and qd["status"] == "healthy"
        and rd["status"] == "healthy"
    )

    return {
        "status": "ok" if all_healthy else "degraded",
        "services": {
            "postgres": pg,
            "qdrant": qd,
            "redis": rd,
        },
    }
