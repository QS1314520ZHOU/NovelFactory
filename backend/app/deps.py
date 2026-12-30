"""FastAPI 依赖与通用响应辅助。"""
from __future__ import annotations

from fastapi import Request

from .db import Database
from .worker import Worker


def get_db(request: Request) -> Database:
    return request.app.state.db


def get_worker(request: Request) -> Worker:
    return request.app.state.worker


def ok(data=None, message: str = "ok") -> dict:
    return {"success": True, "message": message, "data": data}


async def exists_or_404(db: Database, collection: str, doc_id: str, label: str = "记录") -> dict:
    from fastapi import HTTPException
    doc = await db.col(collection).find_one({"_id": doc_id})
    if not doc:
        raise HTTPException(status_code=404, detail=f"{label}不存在")
    return doc
