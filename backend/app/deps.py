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


