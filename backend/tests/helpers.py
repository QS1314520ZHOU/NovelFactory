"""测试辅助函数。"""
from __future__ import annotations


def data(resp):
    body = resp.json()
    assert resp.status_code < 400, f"HTTP {resp.status_code}: {body}"
    assert body.get("success") is True, body
    return body["data"]


async def create_project(api, name: str, **kwargs) -> dict:
    client, base = api["client"], api["api"]
    payload = {"name": name, **kwargs}
    return data(await client.post(base + "/projects", json=payload))


async def run_worker(api, max_tasks: int = 80) -> int:
    return await api["worker"].run_until_idle(max_tasks=max_tasks)


async def planned_project(api, name: str, *, plan: bool = True) -> dict:
    """创建一个已完成策划（总编/世界观/人物/剧情/前6章计划）的项目。"""
    client, base = api["client"], api["api"]
    p = await create_project(api, name, genre="悬疑脑洞", description="古镇悬疑故事", target_audience="18-35岁读者")
    if plan:
        data(await client.post(base + f"/projects/{p['id']}/auto-plan"))
        await run_worker(api)
        assert data(await client.get(base + f"/projects/{p['id']}"))["status"] == "writing"
    return p


async def produce_and_wait(api, project_id: str, chapter_number: int | None = None, count: int = 1) -> dict:
    client, base = api["client"], api["api"]
    body = {"count": count}
    if chapter_number is not None:
        body["chapter_number"] = chapter_number
    res = data(await client.post(base + f"/projects/{project_id}/produce", json=body))
    await run_worker(api)
    return res


async def chapter_by_number(api, project_id: str, number: int) -> dict | None:
    client, base = api["client"], api["api"]
    res = data(await client.get(base + "/chapters", params={"project_id": project_id, "page_size": 100}))
    for c in res["items"]:
        if c["chapter_number"] == number:
            return data(await client.get(base + f"/chapters/{c['id']}"))
    return None


async def set_settings(api, values: dict) -> dict:
    client, base = api["client"], api["api"]
    return data(await client.put(base + "/settings", json={"values": values}))
