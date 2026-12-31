"""Keenable MCP 网页搜索，供市场研究模型共享。"""
import os

import httpx

from . import config
from .security import decrypt_secret


def _key() -> str:
    if os.environ.get("KEENABLE_API_KEY"):
        return os.environ["KEENABLE_API_KEY"]
    path = config.DATA_DIR / ".keenable.key.enc"
    return decrypt_secret(path.read_text(encoding="utf-8")) if path.exists() else ""


async def market_search(focus: list[str]) -> str:
    key = _key()
    if not key:
        return ""
    query = "番茄小说 短故事 近期 榜单 题材 " + " ".join(focus[:5])
    headers = {"X-API-Key": key, "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": "2025-03-26"}
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "search_web_pages", "arguments": {
                   "query": query, "max_results": 5,
                   "objective": "查找近期公开可核实的番茄小说短故事榜单和题材趋势。优先采用有日期和原始出处的页面。"}}}
    async with httpx.AsyncClient(timeout=45) as client:
        response = await client.post("https://api.keenable.ai/mcp", headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()
    result = data.get("result") or {}
    if result.get("isError") or data.get("error"):
        return ""
    return "\n".join(c.get("text", "") for c in result.get("content", [])
                     if c.get("type") == "text")[:6000]
