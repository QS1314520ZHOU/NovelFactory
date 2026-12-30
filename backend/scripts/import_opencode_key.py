"""从本机 OpenCode 凭据库导入已有小米 MiMo API Key 到 Novel Factory（Fernet 加密保存，不打印明文）。
用法：python scripts/import_opencode_key.py
可选环境变量：NF_OPENCODE_DB（opencode.db 路径）、NF_MODEL_BASE_URL、NF_FLASH_MODEL、NF_PRO_MODEL
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config  # noqa: E402
from app.db import Database  # noqa: E402
from app.netguard import validate_model_base_url  # noqa: E402
from app.security import encrypt_secret  # noqa: E402
from app.utils import new_id, now  # noqa: E402

import asyncio  # noqa: E402


def read_opencode_key() -> str:
    db_path = Path(os.environ.get("NF_OPENCODE_DB") or (Path.home() / ".local" / "share" / "opencode" / "opencode.db"))
    if not db_path.exists():
        raise SystemExit(f"未找到 OpenCode 凭据库：{db_path}")
    con = sqlite3.connect(str(db_path))
    try:
        row = con.execute("SELECT value FROM credential WHERE integration_id = 'xiaomi' LIMIT 1").fetchone()
    finally:
        con.close()
    if not row:
        raise SystemExit("OpenCode 凭据库中没有 xiaomi 凭据")
    val = json.loads(row[0])
    key = val.get("key") if isinstance(val, dict) else ""
    if not key:
        raise SystemExit("凭据格式不是 API Key")
    return key


async def main() -> None:
    key = read_opencode_key()
    base_url = os.environ.get("NF_MODEL_BASE_URL", "https://api.xiaomimimo.com/v1")
    validate_model_base_url(base_url, resolve_dns=True)
    flash = os.environ.get("NF_FLASH_MODEL", "mimo-v2.6-flash")
    pro = os.environ.get("NF_PRO_MODEL", "mimo-v2.6-pro")
    db = Database(config.MONGODB_URI, config.DB_NAME)
    await db.init_indexes()
    specs = [
        {"name": "小米 MiMo 主模型（Flash）", "model_name": flash, "role": "primary", "priority": 10, "is_default": True},
        {"name": "小米 MiMo 备用模型（Pro）", "model_name": pro, "role": "backup", "priority": 20, "is_default": False},
    ]
    ids = []
    for s in specs:
        existing = await db.col("model_configs").find_one({"name": s["name"]})
        doc = {
            "name": s["name"], "provider_type": "openai_compatible", "base_url": base_url,
            "model_name": s["model_name"], "api_key_enc": encrypt_secret(key),
            "context_length": 131072, "max_output_tokens": 8192,
            "input_cost_per_1k": 0.0, "output_cost_per_1k": 0.0,  # 单价以官方计费为准，请在模型管理中填写
            "timeout_seconds": 120, "max_retries": 1, "enabled": True,
            "role": s["role"], "priority": s["priority"],
            "capabilities": {"checked_at": None}, "health_status": "unknown", "updated_at": now(),
        }
        if existing:
            await db.col("model_configs").update_one({"_id": existing["_id"]}, {"$set": doc})
            ids.append(existing["_id"])
        else:
            doc.update({"_id": new_id("model_"), "is_default": False, "created_at": now()})
            await db.col("model_configs").insert_one(doc)
            ids.append(doc["_id"])
    await db.col("model_configs").update_many({}, {"$set": {"is_default": False}})
    await db.col("model_configs").update_one({"_id": ids[0]}, {"$set": {"is_default": True}})
    await db.set_setting("default_model_id", ids[0])
    await db.log("model", "从 OpenCode 凭据库导入小米 MiMo 主/备模型（密钥已加密）")
    print(f"已导入模型配置 {len(ids)} 个，默认模型 id={ids[0]}，API Key 已加密保存（不回显）")
    await db.col("system_settings").update_one({"_id": "initial_plan_chapters"}, {"$set": {"value": 6}}, upsert=True)
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
