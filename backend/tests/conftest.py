"""测试夹具：独立测试数据库 novel_factory_test + 本地模拟模型服务（不接触真实 novel_factory 数据）。"""
from __future__ import annotations

import asyncio
import os
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

BACKEND_DIR = Path(__file__).resolve().parents[1]
TMP_DATA = Path(tempfile.mkdtemp(prefix="nf_test_data_"))
os.environ["NF_DATA_DIR"] = str(TMP_DATA)
os.environ["NF_DB_NAME"] = "novel_factory_test"
os.environ["NF_WORKER_DISABLED"] = "1"
os.environ["NF_BACKUP_DISABLED"] = "1"

import sys  # noqa: E402
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import config  # noqa: E402
from app.db import COLLECTIONS, Database  # noqa: E402
from app.llm import probe_model  # noqa: E402
from app.main import app  # noqa: E402
from app.security import encrypt_secret  # noqa: E402
from app.utils import new_id, now  # noqa: E402
from app.worker import Worker  # noqa: E402
from mock_llm import STATE  # noqa: E402

DB_NAME = "novel_factory_test"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(scope="session")
def mock_server():
    from mock_llm import app as mock_app
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(mock_app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(base + "/v1/models", timeout=1).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)
    yield {"port": port, "base_url": base + "/v1"}
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


@pytest.fixture()
async def db(mock_server):
    database = Database(config.MONGODB_URI, DB_NAME)
    assert DB_NAME.endswith("_test"), "测试只能使用独立测试数据库"
    # 清理测试库（不动 novel_factory 正式库）
    for name in await database.db.list_collection_names():
        await database.db[name].delete_many({})
    await database.init_indexes()
    # 初始化主/备两个模拟模型（带密钥加密与计费单价）
    base = mock_server["base_url"]
    primary_id, backup_id = new_id("model_"), new_id("model_")
    await database.col("model_configs").insert_many([
        {"_id": primary_id, "name": "测试主模型", "provider_type": "openai_compatible", "base_url": base,
         "model_name": "mock-primary", "api_key_enc": encrypt_secret("sk-test-primary-1234567890"),
         "context_length": 32000, "max_output_tokens": 8000, "input_cost_per_1k": 0.001, "output_cost_per_1k": 0.002,
         "timeout_seconds": 30, "max_retries": 1, "enabled": True, "is_default": True, "priority": 10, "role": "primary",
         "capabilities": {"supports_json_mode": True, "checked_at": None}, "health_status": "unknown",
         "created_at": now(), "updated_at": now()},
        {"_id": backup_id, "name": "测试备用模型", "provider_type": "openai_compatible", "base_url": base,
         "model_name": "mock-backup", "api_key_enc": encrypt_secret("sk-test-backup-0987654321"),
         "context_length": 32000, "max_output_tokens": 8000, "input_cost_per_1k": 0.002, "output_cost_per_1k": 0.004,
         "timeout_seconds": 30, "max_retries": 0, "enabled": True, "is_default": False, "priority": 20, "role": "backup",
         "capabilities": {"supports_json_mode": True, "checked_at": None}, "health_status": "unknown",
         "created_at": now(), "updated_at": now()},
    ])
    await database.set_setting("default_model_id", primary_id)
    await database.set_setting("initial_plan_chapters", 6)
    STATE.reset()
    database.primary_id = primary_id
    database.backup_id = backup_id
    yield database
    await database.close()


@pytest.fixture()
async def api(db, mock_server):
    worker = Worker(db, worker_id="test-worker")
    app.state.db = db
    app.state.worker = worker
    # 市场采集 SSRF 防护默认拒绝回环；测试精确放行本地 mock 站点 host:port
    os.environ["NF_MARKET_COLLECT_ALLOW_HOSTS"] = f"127.0.0.1:{mock_server['port']}"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver",
                                 headers={"X-NovelFactory-Client": "test"}) as client:
        yield {"client": client, "db": db, "worker": worker, "api": "http://testserver/api",
               "mock_base": mock_server["base_url"].rsplit("/v1", 1)[0], "mock_server": mock_server}
        await worker.stop()


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(TMP_DATA, ignore_errors=True)
