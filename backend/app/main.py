"""Novel Factory FastAPI 入口。"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pymongo.errors import DuplicateKeyError

from . import config
from .db import Database, backup_database, maintenance_write_blocked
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
            # 与其余错误统一 {"detail": str} 形状（前端拦截器只认 detail）
            return JSONResponse(status_code=413, content={
                "detail": "请求体过大（上限 16MB）"})
    return await call_next(request)


@app.exception_handler(DuplicateKeyError)
async def duplicate_key_handler(request: Request, exc: DuplicateKeyError):
    """唯一约束冲突统一 409，不漏成 500。"""
    return JSONResponse(status_code=409, content={
        "detail": "数据已存在（唯一约束冲突），请刷新后重试"})


_VALIDATION_CN = {
    "missing": "缺少必填字段", "string_type": "必须是文本",
    "int_parsing": "必须是整数", "int_type": "必须是整数",
    "float_parsing": "必须是数字", "float_type": "必须是数字",
    "bool_parsing": "必须是布尔值", "bool_type": "必须是布尔值",
    "list_type": "必须是列表", "dict_type": "必须是对象",
    "string_too_long": "文本过长", "string_too_short": "文本过短",
    "greater_than_equal": "数值过小", "less_than_equal": "数值过大",
    "greater_than": "数值过小", "less_than": "数值过大",
    "too_long": "内容过多", "too_short": "内容过少",
    "literal_error": "取值不在允许范围内", "enum": "取值不在允许范围内",
    "json_invalid": "请求体不是合法 JSON", "value_error": "取值不合法",
    "finite_number": "必须是有限数字",
}

# 校验错误字段名中文化：用户只看人话，未登记字段统一「填写内容」，不直出英文名
_FIELD_CN = {
    "title": "标题", "subtitle": "副标题", "name": "名称", "source_url": "来源链接",
    "url": "链接", "base_url": "接口地址", "event_title": "事件标题",
    "domain": "领域", "domains": "关注领域", "work_type": "作品类型",
    "synopsis": "简介", "premise": "故事梗概", "premise_cn": "中文梗概",
    "genre": "题材", "genres": "题材", "note": "备注", "notes": "备注",
    "text": "文本", "csv_text": "导入内容", "rows": "数据行", "summary": "摘要",
    "description": "描述", "model_name": "模型名称", "api_key": "密钥",
    "top_n": "生成数量", "count": "数量", "limit": "数量上限",
    "target_words": "目标字数", "target_chapters": "目标章数",
    "chapter_words": "每章字数", "chapter_number": "章节号",
    "chapter_ids": "所选章节", "story_ids": "所选短故事",
    "cost_cap": "费用上限", "cost_limit": "费用上限", "date": "日期",
    "platform": "平台", "source": "来源", "source_name": "来源名称",
    "tags": "标签", "value": "取值", "values": "取值", "updates": "更新内容",
    "reads": "阅读量", "earnings": "收益", "revenue": "收益",
    "completion_rate": "完读率", "follow_rate": "追读率",
    "review_score": "审查分数", "credibility": "可信度",
    "published_url": "发布链接", "external_url": "外部链接",
    "filename": "文件名", "query": "查询内容", "q": "查询内容",
}

@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    """422 中文化且不回显 input（防密钥/正文经校验错误原样返回）。"""
    parts = []
    for err in exc.errors()[:10]:
        fields = [str(x) for x in (err.get("loc") or [])
                  if x not in ("body", "query", "path")
                  and not str(x).isdigit()]
        label = _FIELD_CN.get(fields[-1], "填写内容") if fields else ""
        msg = _VALIDATION_CN.get(str(err.get("type") or ""), "取值不合法")
        parts.append(f"{label}：{msg}" if label else msg)
    return JSONResponse(status_code=422, content={
        "detail": "填写有误：" + "；".join(parts or ["取值不合法"])})


app.add_middleware(
    CORSMiddleware, allow_origins=config.CORS_ORIGINS, allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-NovelFactory-Client", "X-API-Token", "Authorization"])


@app.middleware("http")
async def maintenance_write_guard(request: Request, call_next):
    """备份/恢复期写隔离：维护锁 block_writes 期间，/api 写请求（及有
    写盘副作用的 GET 导出/下载）统一 409，读请求放行。与 worker 不
    领取、入队拒绝同一标记，保证备份快照一致、恢复换名不被并发写
    穿透。维护操作自身请求在拿锁前已通过本中间件，不受影响。"""
    path = request.url.path
    if path.startswith("/api"):
        side_effect_get = path.endswith(("/export", "/download",
                                         "/report.md"))
        if request.method not in ("GET", "HEAD", "OPTIONS") or side_effect_get:
            db = getattr(request.app.state, "db", None)
            if db is not None and await maintenance_write_blocked(db):
                return JSONResponse(status_code=409, content={
                    "detail": "系统备份/恢复维护中，暂时不能写入，请稍后再试"})
    return await call_next(request)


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
        # GET 导出/下载/report.md 有写盘或数据外带面，同样要求自定义头，
        # 防跨站 <img>/<a> 驱动（前端 downloadBlob 带头下载不受影响）
        side_effect_get = path.endswith(("/export", "/download",
                                         "/report.md"))
        if request.method not in ("GET", "HEAD", "OPTIONS") or side_effect_get:
            if not request.headers.get("x-novelfactory-client"):
                return JSONResponse(status_code=403, content={
                    "detail": "写请求必须带 X-NovelFactory-Client 请求头（防跨站驱动本地 API）"})
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """安全响应头（最外层，含错误响应）：防嗅探/点击劫持/来源泄漏；
    /api 禁缓存（数据含正文与配置）。不限制局域网访问（用户已取消）。"""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.url.path.startswith("/api"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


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
