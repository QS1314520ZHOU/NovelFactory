"""分卷管理：项目级 volumes 列表（卷号/卷名/章范围），章节按章号计算归属。

存量项目没有 volumes 时默认第一卷从第 1 章起（不写库、不破坏现有数据）。
人工分卷（volumes_manual=True）不被大纲 volume_plan 同步覆盖。
解析不了范围的大纲分卷保留标题、start_chapter=None 待人工补，不编造范围。
"""
from __future__ import annotations

import re

from .utils import now

MAX_VOLUMES = 200
MAX_CHAPTER = 100000


def default_volumes() -> list[dict]:
    return [{"number": 1, "title": "", "start_chapter": 1,
             "end_chapter": None, "summary": ""}]


_CN_DIGITS = "零一二三四五六七八九"


def cn_number(n: int) -> str:
    n = int(n)
    if n <= 10:
        return "十" if n == 10 else _CN_DIGITS[n]
    if n < 20:
        return "十" + _CN_DIGITS[n - 10]
    if n < 100:
        return _CN_DIGITS[n // 10] + "十" + (_CN_DIGITS[n % 10] if n % 10 else "")
    return str(n)


def volume_display_name(volume: dict | None) -> str:
    if not volume:
        return "未分卷"
    base = f"第{cn_number(int(volume.get('number') or 1))}卷"
    title = str(volume.get("title") or "").strip()
    if title and title != base:
        return f"{base} {title}"
    return base


def _clean_volume(raw, idx: int) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"第{idx + 1}个分卷格式不正确")
    try:
        number = int(raw.get("number") or idx + 1)
    except (TypeError, ValueError):
        raise ValueError(f"第{idx + 1}个分卷卷号必须是整数")
    if number < 1 or number > MAX_VOLUMES:
        raise ValueError(f"卷号应在 1-{MAX_VOLUMES} 之间")
    title = str(raw.get("title") or "").strip()
    if len(title) > 60:
        raise ValueError("卷名不能超过 60 字")
    summary = str(raw.get("summary") or "").strip()
    if len(summary) > 500:
        raise ValueError("分卷简介不能超过 500 字")

    def _chapter(key, label):
        v = raw.get(key)
        if v is None or v == "":
            return None
        try:
            v = int(v)
        except (TypeError, ValueError):
            raise ValueError(f"{label}必须是整数章号")
        if v < 1 or v > MAX_CHAPTER:
            raise ValueError(f"{label}应在 1-{MAX_CHAPTER} 之间")
        return v

    start = _chapter("start_chapter", "起始章")
    end = _chapter("end_chapter", "结束章")
    if start is not None and end is not None and end < start:
        raise ValueError(f"第{number}卷结束章不能小于起始章")
    if start is None and end is not None:
        raise ValueError(f"第{number}卷未填起始章时不能只填结束章")
    return {"number": number, "title": title, "start_chapter": start,
            "end_chapter": end, "summary": summary}


def validate_volumes(raw) -> list[dict]:
    """校验并规范化分卷列表；空列表回默认第一卷。抛 ValueError（中文）。"""
    if raw is None or raw == []:
        return default_volumes()
    if not isinstance(raw, list):
        raise ValueError("分卷必须是列表")
    if len(raw) > MAX_VOLUMES:
        raise ValueError(f"分卷数量不能超过 {MAX_VOLUMES}")
    volumes = [_clean_volume(v, i) for i, v in enumerate(raw)]
    numbers = [v["number"] for v in volumes]
    if len(set(numbers)) != len(numbers):
        raise ValueError("卷号不能重复")
    if numbers != sorted(numbers):
        raise ValueError("卷号必须按递增顺序填写")
    ranged = [v for v in volumes if v["start_chapter"] is not None]
    for prev, cur in zip(ranged, ranged[1:]):
        if cur["start_chapter"] <= prev["start_chapter"]:
            raise ValueError("后一卷起始章必须大于前一卷起始章")
        if prev["end_chapter"] is None:
            raise ValueError(f"第{prev['number']}卷未填结束章，后面不能再有分卷；请先补结束章")
        if cur["start_chapter"] <= prev["end_chapter"]:
            raise ValueError(
                f"第{prev['number']}卷与第{cur['number']}卷章范围重叠，请调整起止章")
    return volumes


def project_volumes(project: dict | None) -> list[dict]:
    """项目分卷（存量无 volumes/脏数据时回默认，不抛错）。"""
    raw = (project or {}).get("volumes")
    if not raw:
        return default_volumes()
    try:
        return validate_volumes(raw)
    except ValueError:
        return default_volumes()


def enrich_project(project: dict) -> dict:
    """给项目文档补 volumes/volumes_manual 展示字段（原地并返回）。"""
    project["volumes"] = project_volumes(project)
    project["volumes_manual"] = bool(project.get("volumes_manual"))
    for v in project["volumes"]:
        v["display_name"] = volume_display_name(v)
    return project


def volume_for_chapter(volumes: list[dict], chapter_number) -> dict | None:
    try:
        n = int(chapter_number)
    except (TypeError, ValueError):
        return None
    for v in volumes or []:
        start = v.get("start_chapter")
        if start is None:
            continue
        end = v.get("end_chapter")
        if int(start) <= n and (end is None or n <= int(end)):
            return {**v, "display_name": volume_display_name(v)}
    return None


def chapter_volume_fields(volumes: list[dict], chapter_number) -> dict:
    v = volume_for_chapter(volumes, chapter_number)
    if not v:
        return {"volume": None, "volume_number": None, "volume_title": "",
                "volume_display_name": "未分卷"}
    return {"volume": v, "volume_number": v["number"],
            "volume_title": v.get("title", ""),
            "volume_display_name": v["display_name"]}


def parse_chapter_range(text) -> tuple[int | None, int | None]:
    """解析「1-50」「第1-50章」「1~50」「第50章起」等；解析不了返回 (None, None)。"""
    s = str(text or "").strip()
    if not s:
        return None, None
    m = re.search(r"(\d+)\s*[-~—–至到]\s*(\d+)", s)
    if m:
        start, end = int(m.group(1)), int(m.group(2))
        return (start, end) if 1 <= start <= end <= MAX_CHAPTER else (None, None)
    m = re.search(r"第\s*(\d+)\s*章\s*(起|开始|以后|之后)", s)
    if m:
        start = int(m.group(1))
        return (start, None) if 1 <= start <= MAX_CHAPTER else (None, None)
    m = re.fullmatch(r"第?\s*(\d+)\s*章?", s)
    if m:
        start = int(m.group(1))
        return (start, start) if 1 <= start <= MAX_CHAPTER else (None, None)
    return None, None


def volumes_from_plan(volume_plan) -> list[dict]:
    """大纲 volume_plan -> 分卷；范围解析不了的保留标题待人工补。"""
    if not isinstance(volume_plan, list):
        return []
    volumes = []
    for i, entry in enumerate(volume_plan[:MAX_VOLUMES]):
        if not isinstance(entry, dict):
            continue
        try:
            number = int(entry.get("volume") or i + 1)
        except (TypeError, ValueError):
            number = i + 1
        start, end = parse_chapter_range(entry.get("chapters"))
        volumes.append({
            "number": number,
            "title": str(entry.get("title") or "").strip()[:60],
            "start_chapter": start, "end_chapter": end,
            "summary": str(entry.get("summary") or "").strip()[:500],
        })
    # 卷号去重/递增修正：保持大纲顺序，重复或倒置时按顺序重编号
    seen: set[int] = set()
    last = 0
    for i, v in enumerate(volumes):
        if v["number"] in seen or v["number"] <= last:
            v["number"] = last + 1
        seen.add(v["number"])
        last = v["number"]
    # 后一卷有起始章、前一卷未填结束章时，按下一卷起始章-1 补齐（不算编造）
    for prev, cur in zip(volumes, volumes[1:]):
        if (prev["start_chapter"] is not None and prev["end_chapter"] is None
                and cur["start_chapter"] is not None
                and cur["start_chapter"] > prev["start_chapter"]):
            prev["end_chapter"] = cur["start_chapter"] - 1
    try:
        return validate_volumes(volumes)
    except ValueError:
        # 大纲范围互相重叠等脏数据：保留卷名、范围待人工补，不让同步打崩策划
        for v in volumes:
            v["start_chapter"] = None
            v["end_chapter"] = None
        return validate_volumes(volumes)


async def sync_volumes_from_plan(db, project_id: str, volume_plan=None) -> dict:
    """把大纲 volume_plan 同步成分卷；人工分卷不覆盖。返回结果说明。"""
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    if project.get("volumes_manual") and project.get("volumes"):
        return {"synced": False, "reason": "已有人工分卷，未用大纲覆盖",
                "volumes": project_volumes(project)}
    if volume_plan is None:
        bible = await db.col("story_bibles").find_one({"project_id": project_id}) or {}
        volume_plan = ((bible.get("plan") or {}).get("volume_plan")) or []
    volumes = volumes_from_plan(volume_plan)
    if not volumes:
        return {"synced": False, "reason": "大纲里没有分卷计划",
                "volumes": project_volumes(project)}
    await db.col("projects").update_one({"_id": project_id}, {"$set": {
        "volumes": volumes, "volumes_manual": False,
        "volumes_source": "volume_plan", "updated_at": now()}})
    pending = sum(1 for v in volumes if v["start_chapter"] is None)
    return {"synced": True, "volumes": volumes, "pending_ranges": pending,
            "reason": f"已同步 {len(volumes)} 卷" + (f"，{pending} 卷范围待人工补" if pending else "")}


def adjust_volumes_for_split(volumes: list[dict], chapter_number: int) -> list[dict]:
    """拆章插入新章（原章后半顺延为 chapter_number+1）后的卷范围调整。

    后半是原章续篇，留在原章所在卷：所在卷结束章 +1（含拆在卷末章时），
    其后各卷起止章整体 +1；开卷（end=None）保持开放。
    """
    n = int(chapter_number)
    out = []
    for v in volumes or []:
        v = dict(v)
        start, end = v.get("start_chapter"), v.get("end_chapter")
        if start is not None:
            if int(start) > n:
                v["start_chapter"] = int(start) + 1
                if end is not None:
                    v["end_chapter"] = int(end) + 1
            elif end is not None and int(start) <= n <= int(end):
                v["end_chapter"] = int(end) + 1
        out.append(v)
    return out
