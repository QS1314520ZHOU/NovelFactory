"""Novel Factory FastAPI 入口。"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pymongo.errors import DuplicateKeyError

from . import config
from .db import Database, backup_database
from .market_auto import ensure_preset_sources
from .routers import (chapters, market, operations, projects, publishing,
                      feedback, overseas, short_stories, story, system, tasks, topics, toutiao)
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
    from .security import validate_secret_key, install_log_redaction
    validate_secret_key()  # 密钥文件/环境密钥启动校验，坏密钥拒绝启动
    install_log_redaction()
    db = Database(config.MONGODB_URI, config.DB_NAME)
    await db.init_indexes()
    await ensure_preset_sources(db)
    # 存量淘汰稿按当前投稿线复核恢复（如90→88后89.9分稿拉新版直接
    # 恢复可投稿，不重跑生成）；失败不阻启动，详情/列表读取时还会惰性复核
    try:
        from .short_story import recover_eliminated_stories
        recovered = await recover_eliminated_stories(db)
        if recovered:
            logger.info("短故事存量淘汰稿复核恢复 %s 篇", recovered)
    except Exception:  # noqa: BLE001
        logger.exception("短故事存量淘汰稿复核恢复失败，待读取时惰性复核")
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
MAX_REQUEST_BODY_BYTES = 16 * 1024 * 1024


@app.middleware("http")
async def limit_request_body(request: Request, call_next):
    """请求体大小上限（CSV 导入/正文足够用），超限直接 413，不进业务层。"""
    if request.method in ("POST", "PUT", "PATCH"):
        length = request.headers.get("content-length")
        too_big = False
        if length is not None:
            try:
                too_big = int(length) > MAX_REQUEST_BODY_BYTES
            except ValueError:
                too_big = True  # 畸形 Content-Length fail-closed
        if not too_big:
            # chunked/无长度声明：流式累计，超限即停读（不先全量载入内存）。
            # Starlette 会缓存已读 body 供下游使用；超限直接 413 不进业务层。
            total = 0
            chunks: list[bytes] = []
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_REQUEST_BODY_BYTES:
                    too_big = True
                    break
                chunks.append(chunk)
            if not too_big:
                body = b"".join(chunks)
                request._body = body  # noqa: SLF001 - 供下游 request.body()/json() 复用
                async def _receive():
                    return {"type": "http.request", "body": body, "more_body": False}
                request._receive = _receive  # noqa: SLF001
        if too_big:
            return JSONResponse(status_code=413, content={
                "success": False, "error": {"code": 413,
                "message": "请求体过大（上限 16MB）"}})
    return await call_next(request)


@app.exception_handler(DuplicateKeyError)
async def duplicate_key_handler(request: Request, exc: DuplicateKeyError):
    """唯一约束冲突统一 409，不漏成 500。"""
    return JSONResponse(status_code=409, content={
        "success": False,
        "error": {"code": 409, "message": "数据已存在（唯一约束冲突），请刷新后重试"}})


app.add_middleware(
    CORSMiddleware, allow_origins=config.CORS_ORIGINS, allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-NovelFactory-Client", "X-API-Token", "Authorization"])


@app.middleware("http")
async def api_guard(request: Request, call_next):
    """防浏览器跨站驱动本地 API + 可选令牌鉴权。

    - Origin 存在且不在 CORS 白名单 -> 403（其他网站的 JS 读不到也驱动不了）。
    - 写请求（非 GET/HEAD/OPTIONS）必须带自定义头 X-NovelFactory-Client，
      跨站简单请求带不了自定义头，预检又被 CORS 白名单挡住。
    - 设置 NF_API_TOKEN 后，所有 /api 请求必须带 X-API-Token 或 Bearer 令牌。
    """
    path = request.url.path
    if path in ("/docs", "/redoc", "/openapi.json"):
        token = config.api_token()
        if token:
            supplied = request.headers.get("x-api-token") or ""
            auth = request.headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                supplied = supplied or auth[7:].strip()
            if not hmac.compare_digest(supplied.encode(), token.encode()):
                return JSONResponse(status_code=401, content={"detail": "缺少或错误的 API 令牌（X-API-Token）"})
        return await call_next(request)
    if path.startswith("/api"):
        origin = request.headers.get("origin")
        if origin and origin not in config.CORS_ORIGINS:
            return JSONResponse(status_code=403, content={"detail": "Origin 不在允许列表中"})
        token = config.api_token()
        if token and request.method != "OPTIONS":
            supplied = request.headers.get("x-api-token") or ""
            auth = request.headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                supplied = supplied or auth[7:].strip()
            if not hmac.compare_digest(supplied.encode(), token.encode()):
                return JSONResponse(status_code=401, content={"detail": "缺少或错误的 API 令牌（X-API-Token）"})
        # GET 导出/下载有写盘副作用，同样要求自定义头，防跨站 <img> 驱动
        side_effect_get = path.endswith("/export") or path.endswith("/download")
        if request.method not in ("GET", "HEAD", "OPTIONS") or side_effect_get:
            if not request.headers.get("x-novelfactory-client"):
                return JSONResponse(status_code=403, content={
                    "detail": "写请求必须带 X-NovelFactory-Client 请求头（防跨站驱动本地 API）"})
    return await call_next(request)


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
          publishing.router, operations.router, system.router, short_stories.router,
          toutiao.router, overseas.router, feedback.router):
    app.include_router(r, prefix="/api")


@app.get("/api")
async def api_root():
    return {"name": "Novel Factory API", "version": "1.0.0", "docs": "/docs", "time": iso(now())}


if FRONTEND_DIST.exists() and (FRONTEND_DIST / "index.html").exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIST), html=True), name="frontend")
