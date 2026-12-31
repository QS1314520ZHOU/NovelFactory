"""通过 NVIDIA_API_KEY 导入 NVIDIA NIM 模型。运行前设置环境变量，密钥加密入库。"""
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config
from app.db import Database
from app.security import encrypt_secret
from app.utils import new_id, now

MODELS = [
    ("Qwen4 35B A3B", "qwen/qwen4-35b-a3b", 110),
    ("Kimi K3.1 Pro", "moonshotai/kimi-k3.1-pro", 120),
    ("GLM 5.3 Flash", "z-ai/glm-5.3-flash", 130),
    ("MiniMax M3.1 Flash", "minimaxai/minimax-m3.1-flash", 140),
]


async def main():
    key = os.environ.get("NVIDIA_API_KEY", "").strip()
    if not key:
        raise SystemExit("请设置 NVIDIA_API_KEY")
    db = Database(config.MONGODB_URI, config.DB_NAME)
    try:
        for label, model, priority in MODELS:
            base = "https://integrate.api.nvidia.com/v1"
            existing = await db.col("model_configs").find_one(
                {"base_url": base, "model_name": model})
            fields = {
                "name": "NVIDIA · " + label, "provider_type": "openai_compatible",
                "base_url": base, "model_name": model, "api_key_enc": encrypt_secret(key),
                "context_length": 32768, "max_output_tokens": 8192,
                "input_cost_per_1k": 0.0, "output_cost_per_1k": 0.0,
                "timeout_seconds": 300, "max_retries": 1, "enabled": priority == 110,
                "role": "backup", "priority": priority, "thinking_mode": "auto",
                "capabilities": {"checked_at": None}, "health_status": "unknown",
                "updated_at": now(),
            }
            if existing:
                await db.col("model_configs").update_one({"_id": existing["_id"]}, {"$set": fields})
            else:
                await db.col("model_configs").insert_one({
                    "_id": new_id("model_"), **fields, "is_default": False, "created_at": now()})
            print(label, priority)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
