"""Keenable MCP 网页搜索，供市场研究模型共享。"""
import json
import os

import httpx

from . import config
from .security import decrypt_secret

MAX_RESPONSE_BYTES = 1024 * 1024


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
    # trust_env=False：不吃环境代理（防代理劫持带 key 请求）；
    # follow_redirects=False：不跟随重定向（防带 key 跳第三方/内网）；
    # 流式限大小：异常网关超大 body 不撑爆内存。
    async with httpx.AsyncClient(timeout=45, trust_env=False,
                                 follow_redirects=False) as client:
        async with client.stream("POST", "https://api.keenable.ai/mcp",
                                 headers=headers, json=payload) as response:
            if response.status_code >= 400:
                return ""
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > MAX_RESPONSE_BYTES:
                    return ""
                chunks.append(chunk)
            raw = b"".join(chunks).decode("utf-8", "replace")
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
        for line in raw.splitlines():
            if line.startswith("data:"):
                try:
                    data = json.loads(line[5:].strip())
                except ValueError:
                    continue
    if not isinstance(data, dict):
        return ""
    result = data.get("result") or {}
    if not isinstance(result, dict) or result.get("isError") \
            or data.get("error"):
        return ""
    return "\n".join(c.get("text", "") for c in result.get("content", [])
                     if isinstance(c, dict) and c.get("type") == "text")[:6000]
