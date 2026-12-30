"""Novel Factory FastAPI 入口。"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import config
from .db import Database, backup_database
from .routers import chapters, market, operations, projects, publishing, story, system, tasks, topics
from .utils import iso, now
from .worker import Worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("novelfactory")

FRONTEND_DIST = config.BASE_DIR / "frontend" / "dist"


async def _backup_loop(db: Database) -> None:
    while True:
        try:
            settings = await db.get_settings()
            interval = max(30, int(settings.get("backup_interval_minutes", 360) or 360)) * 60
            await asyncio.sleep(interval)
            res = await backup_database(db)
            await db.log("backup", f"定时备份完成：{res['documents']} 条文档")
        except asyncio.CancelledError:
            break
        except Exception:  # noqa: BLE001
            logger.exception("backup loop error")
            await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = Database(config.MONGODB_URI, config.DB_NAME)
    await db.init_indexes()
    app.state.db = db
    worker = Worker(db)
    app.state.worker = worker
    backup_task = None
    if os.environ.get("NF_WORKER_DISABLED") != "1":
        worker.start()
        if os.environ.get("NF_BACKUP_DISABLED") != "1":
            backup_task = asyncio.create_task(_backup_loop(db), name="novelfactory-backup")
    await db.log("system", f"Novel Factory 后端启动（数据库 {config.DB_NAME}）")
    try:
        yield
    finally:
        await worker.stop()
        if backup_task:
            backup_task.cancel()
            try:
                await backup_task
            except (asyncio.CancelledError, Exception):
                pass
        await db.close()


app = FastAPI(title="Novel Factory API", version="1.0.0", description="AI 小说创作工厂后端接口", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=False, allow_methods=["*"], allow_headers=["*"])


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("unhandled error on %s %s", request.method, request.url.path)
    db = getattr(request.app.state, "db", None)
    if db is not None:
        try:
            await db.log("error", f"接口异常 {request.method} {request.url.path}: {type(exc).__name__}: {str(exc)[:200]}",
                         level="ERROR")
        except Exception:  # noqa: BLE001
            pass
    return JSONResponse(status_code=500, content={"detail": "服务器内部错误，请查看日志中心"})


for r in (projects.router, market.router, topics.router, story.router, chapters.router, tasks.router,
          publishing.router, operations.router, system.router):
    app.include_router(r, prefix="/api")


@app.get("/api")
async def api_root():
    return {"name": "Novel Factory API", "version": "1.0.0", "docs": "/docs", "time": iso(now())}


if FRONTEND_DIST.exists() and (FRONTEND_DIST / "index.html").exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIST), html=True), name="frontend")
