"""真实数据闭环：发布后真实表现回填 → 校准分析 → 反哺选题/审稿/守卫。

原则（与全仓一致）：
- 只用用户回填/导入的真实数据与系统真实调用日志，缺数据明示样本量、不下结论、不编造。
- 审稿阈值只给建议，用户确认后才生效；题材权重有上下限、小样本收缩、调整留痕可回滚。
- 四条线（长篇/短故事/头条/海外）统一快照口径，存量分散回填数据只读汇总、不迁移不覆盖。
"""
from __future__ import annotations

import csv
import hashlib
import io
import math
import re
import statistics
from datetime import datetime

from .db import Database, DuplicateKeyError
from .utils import new_id, now, serialize

MAX_IMPORT_ROWS = 5000

WORK_TYPES = {
    "novel": "长篇", "short_story": "短故事", "toutiao": "头条", "overseas": "海外",
}
WORK_TYPE_ALIASES = {
    "长篇": "novel", "小说": "novel", "novel": "novel", "project": "novel",
    "短故事": "short_story", "短篇": "short_story", "short_story": "short_story",
    "short": "short_story",
    "头条": "toutiao", "toutiao": "toutiao",
    "海外": "overseas", "overseas": "overseas", "kdp": "overseas",
}
SIGNED_ALIASES = {
    "signed": "signed", "已签约": "signed", "签约": "signed", "是": "signed",
    "true": "signed", "1": "signed", "yes": "signed",
    "rejected": "rejected", "拒稿": "rejected", "被拒": "rejected", "未通过": "rejected",
    "submitted": "submitted", "已投稿": "submitted", "投稿中": "submitted",
    "published": "published", "已发布": "published", "发布": "published",
    "not_submitted": "not_submitted", "未投稿": "not_submitted", "否": "not_submitted",
    "false": "not_submitted", "0": "not_submitted", "no": "not_submitted",
}
SIGNED_CN = {"signed": "已签约", "rejected": "拒稿", "submitted": "已投稿",
             "published": "已发布", "not_submitted": "未投稿", "unknown": "未知"}

# 样本量门槛：低于此数只展示数据、不下校准结论
MIN_SAMPLE_CORRELATION = 5
MIN_SAMPLE_BAND = 3
MIN_SAMPLE_SUGGESTION = 8
WEIGHT_MIN, WEIGHT_MAX = 0.8, 1.25

HEADER_ALIASES = {
    "work_type": "work_type", "类型": "work_type", "作品类型": "work_type", "线": "work_type",
    "work_id": "work_id", "作品id": "work_id", "id": "work_id", "项目id": "work_id",
    "title": "title", "标题": "title", "书名": "title", "作品": "title", "作品名": "title",
    "genre": "genre", "题材": "genre", "套路": "genre", "领域": "genre", "分类": "genre",
    "platform": "platform", "平台": "platform",
    "date": "date", "日期": "date", "数据日期": "date",
    "published_at": "published_at", "发布时间": "published_at", "发布日期": "published_at",
    "reads": "reads", "阅读量": "reads", "阅读": "reads", "播放量": "reads",
    "completion_rate": "completion_rate", "完读率": "completion_rate", "完读": "completion_rate",
    "follow_rate": "follow_rate", "追读率": "follow_rate", "追读": "follow_rate",
    "retention": "follow_rate", "留存率": "follow_rate", "留存": "follow_rate",
    "signed_status": "signed_status", "签约状态": "signed_status", "签约": "signed_status",
    "状态": "signed_status",
    "revenue": "revenue", "income": "revenue", "earnings": "revenue",
    "收益": "revenue", "收入": "revenue", "稿费": "revenue",
    "currency": "currency", "币种": "currency",
    "review_score": "review_score", "审稿分": "review_score", "质量分": "review_score",
    "分数": "review_score",
    "model_name": "model_name", "模型": "model_name", "写作模型": "model_name",
    "cost": "cost", "成本": "cost", "调用成本": "cost",
    "note": "note", "备注": "note",
}


def _num(v) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(float(v)) else None
    s = str(v).strip().replace(",", "").replace("，", "").replace("¥", "").replace("$", "")
    if not s or s in ("-", "—", "未知", "null", "None"):
        return None
    mult = 1.0
    if s.endswith("万"):
        mult, s = 10000.0, s[:-1]
    elif s.lower().endswith("w"):
        mult, s = 10000.0, s[:-1]
    elif s.endswith("千"):
        mult, s = 1000.0, s[:-1]
    try:
        v2 = float(s) * mult
    except ValueError:
        return None
    return v2 if math.isfinite(v2) else None


def parse_rate(v) -> float | None:
    """完读率/追读率归一到 0-1：'85%'→0.85，85→0.85，0.85→0.85。"""
    if isinstance(v, str) and v.strip().endswith("%"):
        n = _num(v.strip()[:-1])
        return None if n is None else max(0.0, min(1.0, n / 100.0))
    n = _num(v)
    if n is None:
        return None
    if n > 1:
        n = n / 100.0
    return max(0.0, min(1.0, n))


def _date_str(v) -> str:
    """严格日期校验：空=今天；2026-13-40/乱码直接 ValueError 不落库。"""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d")
    s = str(v or "").strip().replace("/", "-")
    if not s:
        return datetime.now().strftime("%Y-%m-%d")
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ].*)?", s)
    if not m:
        raise ValueError(f"日期格式无效：{s[:20]}（需 YYYY-MM-DD）")
    try:
        d = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        raise ValueError(f"日期不存在：{s[:20]}") from None
    return d.strftime("%Y-%m-%d")


def normalize_snapshot(raw: dict) -> dict:
    """把手工回填/导入行归一成统一快照；不编造缺失值（None 保留）。"""
    wt = WORK_TYPE_ALIASES.get(str(raw.get("work_type") or "").strip().lower(),
                               WORK_TYPE_ALIASES.get(str(raw.get("work_type") or "").strip(), ""))
    signed_raw = str(raw.get("signed_status") or "").strip()
    signed = SIGNED_ALIASES.get(signed_raw.lower(), SIGNED_ALIASES.get(signed_raw, "unknown"))
    if raw.get("signed") is True:
        signed = "signed"
    elif raw.get("signed") is False and signed == "unknown":
        signed = "not_submitted"
    dims = {}
    if isinstance(raw.get("dimensions"), dict):
        for k, v in raw["dimensions"].items():
            n = _num(v)
            if n is not None and 0 <= n <= 100:
                dims[str(k)[:40]] = round(n, 2)

    def _nonneg(v):
        n = _num(v)
        return n if n is not None and n >= 0 else None

    revenue_raw = raw.get("revenue")
    if revenue_raw is None:
        revenue_raw = raw.get("income", raw.get("earnings"))
    score = _num(raw.get("review_score"))
    return {
        "work_type": wt,
        "work_id": str(raw.get("work_id") or "").strip(),
        "title": str(raw.get("title") or "").strip()[:120],
        "genre": str(raw.get("genre") or "").strip()[:60],
        "platform": str(raw.get("platform") or "").strip()[:40],
        "date": _date_str(raw.get("date")),
        "published_at": _date_str(raw.get("published_at")) if raw.get("published_at") else "",
        "reads": _nonneg(raw.get("reads")),
        "completion_rate": parse_rate(raw.get("completion_rate")),
        "follow_rate": parse_rate(raw.get("follow_rate")),
        "signed_status": signed,
        "revenue": _nonneg(revenue_raw),
        "income": _nonneg(revenue_raw),
        "currency": str(raw.get("currency") or "CNY").strip().upper()[:8] or "CNY",
        "review_score": score if score is not None and 0 <= score <= 100
        else None,
        "dimensions": dims,
        "model_name": str(raw.get("model_name") or "").strip()[:80],
        "cost": _nonneg(raw.get("cost")),
        "note": str(raw.get("note") or "").strip()[:300],
        "source": str(raw.get("source") or "手工回填").strip()[:40],
    }


def snapshot_key(s: dict) -> tuple:
    return (s.get("work_type"), s.get("work_id") or s.get("title"), s.get("date"))


def _snapshot_key_str(s: dict) -> str:
    wt, wid, date = snapshot_key(s)
    return hashlib.sha1(f"{wt}|{wid}|{date}".encode()).hexdigest()


async def ensure_snapshot_index(db: Database) -> None:
    """模块内安全建唯一索引：先存量去重（保留最新、合并非空字段）
    并回填 snapshot_key，再建唯一索引。db.py 索引清单未含此项，
    主线合并时可移入 init_indexes（uq_perf_snapshot_key）。"""
    if getattr(db, "_nf_snapshot_index_ready", False):
        return
    col = db.col("performance_snapshots")
    groups: dict[str, list[dict]] = {}
    async for doc in col.find({}):
        try:
            key = _snapshot_key_str(normalize_snapshot(doc))
        except ValueError:
            continue  # 存量坏日期不参与唯一键，保留待人工处理
        groups.setdefault(key, []).append(doc)
    for key, docs in groups.items():
        docs.sort(key=lambda d: str(d.get("updated_at")
                                    or d.get("created_at") or ""))
        keeper = docs[-1]
        merged: dict = {}
        for doc in docs:  # 旧→新合并非空，最新值胜出
            for k, v in doc.items():
                if k not in ("_id", "created_at") \
                        and v not in (None, "", {}, "unknown"):
                    merged[k] = v
        merged["snapshot_key"] = key
        await col.update_one({"_id": keeper["_id"]}, {"$set": merged})
        for doc in docs[:-1]:
            await col.delete_one({"_id": doc["_id"]})
    await col.create_index([("snapshot_key", 1)], unique=True, sparse=True,
                           name="uq_perf_snapshot_key")
    db._nf_snapshot_index_ready = True  # type: ignore[attr-defined]


async def upsert_snapshot(db: Database, raw: dict, *, overwrite: bool = True) -> dict:
    """落统一快照：唯一键原子 upsert，空值不清空已有字段。

    overwrite=False 且同键已存在时跳过（导入不静默覆盖）。
    """
    snap = normalize_snapshot(raw)
    if not snap["work_type"]:
        raise ValueError("作品类型无效（长篇/短故事/头条/海外）")
    if not snap["work_id"] and not snap["title"]:
        raise ValueError("作品 ID 与标题至少填一个")
    await ensure_snapshot_index(db)
    key = _snapshot_key_str(snap)
    snap["snapshot_key"] = key
    ts = now()
    col = db.col("performance_snapshots")
    if not overwrite:
        res = await col.update_one(
            {"snapshot_key": key},
            {"$setOnInsert": {**snap, "_id": new_id("perf_"),
                              "created_at": ts, "updated_at": ts}},
            upsert=True)
        doc = await col.find_one({"snapshot_key": key})
        return {"status": "inserted" if res.upserted_id
                else "skipped_exists", "snapshot": serialize(doc)}
    # 只写有意义的值：None/空串/空 dict/unknown 不覆盖已有真实数据
    set_fields = {k: v for k, v in snap.items()
                  if v not in (None, "", {}, "unknown")}
    if not str(raw.get("source") or "").strip():
        set_fields.pop("source", None)
    if not str(raw.get("currency") or "").strip():
        set_fields.pop("currency", None)
    set_fields["updated_at"] = ts
    insert_only = {k: v for k, v in snap.items() if k not in set_fields}
    insert_only.update({"_id": new_id("perf_"), "created_at": ts})
    res = await col.update_one(
        {"snapshot_key": key},
        {"$set": set_fields, "$setOnInsert": insert_only}, upsert=True)
    doc = await col.find_one({"snapshot_key": key})
    return {"status": "inserted" if res.upserted_id else "updated",
            "snapshot": serialize(doc)}


def parse_import_text(text: str) -> tuple[list[dict], list[str]]:
    """CSV/TSV/粘贴表格解析：自动识别分隔符与中英文表头，格式容错。"""
    text = (text or "").strip("\ufeff \n\r\t")
    if not text:
        return [], ["导入内容为空"]
    first = text.splitlines()[0]
    delim = "\t" if "\t" in first else ";" if first.count(";") > first.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    if not reader.fieldnames:
        return [], ["缺少表头行"]
    headers = {}
    for h in reader.fieldnames:
        key = HEADER_ALIASES.get(str(h or "").strip().lower(),
                                 HEADER_ALIASES.get(str(h or "").strip()))
        if key:
            headers[h] = key
    if not headers:
        return [], ["表头无法识别：请包含类型/标题/阅读量等列（中英文均可）"]
    rows, errors = [], []
    try:
        for i, r in enumerate(reader, start=2):
            raw = {headers[k]: v for k, v in r.items() if k in headers}
            if not any(str(v or "").strip() for v in raw.values()):
                continue
            try:
                snap = normalize_snapshot(raw)
            except ValueError as e:
                errors.append(f"第{i}行{e}")
                continue
            if not snap["work_type"]:
                errors.append(f"第{i}行类型无效（长篇/短故事/头条/海外）")
                continue
            if not snap["work_id"] and not snap["title"]:
                errors.append(f"第{i}行缺少作品 ID 或标题")
                continue
            rows.append(snap)
            if len(rows) >= MAX_IMPORT_ROWS:
                # 边读边停：预览/确认上限一致，超限明示不静默截断导入
                errors.append(
                    f"导入行数超过 {MAX_IMPORT_ROWS} 行上限，已截断预览，"
                    "请分批导入其余行")
                break
    except csv.Error as e:
        errors.append(f"CSV 格式无效：{e}")
    return rows, errors[:100]


# ---------- 作品清单与存量汇总 ----------

async def list_works(db: Database) -> list[dict]:
    """四条线可回填作品清单（供前端下拉选择），带题材/审稿分/模型。"""
    works = []
    async for p in db.col("projects").find({}).sort("updated_at", -1).limit(200):
        works.append({"work_type": "novel", "work_id": p["_id"],
                      "title": p.get("name") or p.get("title") or "未命名长篇",
                      "genre": p.get("genre") or "", "platform": "番茄小说"})
    async for s in db.col("short_stories").find({}).sort("updated_at", -1).limit(200):
        q = s.get("submission_quality") or {}
        works.append({"work_type": "short_story", "work_id": s["_id"],
                      "title": s.get("title") or "未命名短故事",
                      "genre": s.get("genre") or "", "platform": "番茄短故事",
                      "review_score": _num(q.get("score"))})
    async for w in db.col("toutiao_works").find({}).sort("created_at", -1).limit(200):
        works.append({"work_type": "toutiao", "work_id": w["_id"],
                      "title": w.get("title") or "未命名头条作品",
                      "genre": w.get("domain") or "", "platform": "今日头条"})
    async for w in db.col("overseas_works").find({}).sort("created_at", -1).limit(200):
        works.append({"work_type": "overseas", "work_id": w["_id"],
                      "title": (w.get("title_candidates") or [w.get("title") or "Untitled"])[0],
                      "genre": w.get("trope_key") or "", "platform": w.get("platform") or "KDP"})
    return works


async def _novel_review(db: Database, project_id: str) -> tuple[float | None, dict]:
    totals, dims = [], {}
    async for r in db.col("reviews").find(
            {"project_id": project_id, "source": "llm+deterministic", "total": {"$gt": 0}}):
        totals.append(float(r["total"]))
        for k, v in (r.get("scores") or {}).items():
            n = _num(v)
            if n is not None:
                dims.setdefault(k, []).append(n)
    if not totals:
        return None, {}
    return round(statistics.mean(totals), 2), {
        k: round(statistics.mean(v), 2) for k, v in dims.items()}


async def collect_records(db: Database) -> list[dict]:
    """统一分析数据集：每作品取最新快照；无快照时只读汇总存量分散回填。"""
    snapshots: dict[tuple, dict] = {}
    async for s in db.col("performance_snapshots").find({}).sort("date", 1):
        snapshots[(s.get("work_type"), s.get("work_id") or s.get("title"))] = s
    records: dict[tuple, dict] = {}
    for s in snapshots.values():
        try:
            rec = normalize_snapshot(s)
        except ValueError:
            continue  # 存量坏日期快照跳过，不打死整体分析
        rec.update({"work_id": s.get("work_id") or "", "source": s.get("source") or "统一回填",
                    "snapshot_id": s["_id"]})
        records[(rec["work_type"], rec["work_id"] or rec["title"])] = rec

    # 长篇存量：performance_metrics 按项目汇总（阅读取最新、收益求和、留存取最新）
    metrics: dict[str, list[dict]] = {}
    async for m in db.col("performance_metrics").find({}).sort("date", 1):
        metrics.setdefault(m.get("project_id"), []).append(m)
    async for p in db.col("projects").find({}):
        key = ("novel", p["_id"])
        ms = metrics.get(p["_id"]) or []
        if key in records:
            rec = records[key]
        elif ms:
            rec = normalize_snapshot({"work_type": "novel", "work_id": p["_id"],
                                      "title": p.get("name") or "", "genre": p.get("genre") or "",
                                      "platform": "番茄小说", "source": "存量运营导入"})
            records[key] = rec
        else:
            continue
        if rec.get("reads") is None:
            vals = [m["value"] for m in ms if m.get("metric_type") in ("reads", "chapter_reads")]
            rec["reads"] = max(vals) if vals else None
        if rec.get("revenue") is None:
            vals = [m["value"] for m in ms if m.get("metric_type") == "revenue"]
            rec["revenue"] = round(sum(vals), 2) if vals else None
        if rec.get("follow_rate") is None:
            vals = [m["value"] for m in ms if m.get("metric_type") == "retention"]
            rec["follow_rate"] = parse_rate(vals[-1]) if vals else None
        if rec.get("review_score") is None:
            score, dims = await _novel_review(db, p["_id"])
            rec["review_score"], rec["dimensions"] = score, dims or rec.get("dimensions") or {}

    async for s in db.col("short_stories").find({}):
        key = ("short_story", s["_id"])
        m = s.get("submission_metrics") or {}
        q = s.get("submission_quality") or {}
        _rev = m.get("revenue") if m.get("revenue") is not None \
            else m.get("income", m.get("earnings"))
        if key not in records and (m.get("reads") is not None or _rev is not None
                                   or s.get("submission_status") in ("signed", "rejected", "submitted")):
            records[key] = normalize_snapshot({
                "work_type": "short_story", "work_id": s["_id"], "title": s.get("title") or "",
                "genre": s.get("genre") or "", "platform": "番茄短故事",
                "reads": m.get("reads"), "revenue": _rev,
                "signed_status": s.get("submission_status"),
                "review_score": q.get("score"), "source": "存量短故事复盘"})
        rec = records.get(key)
        if rec:
            if rec.get("review_score") is None:
                rec["review_score"] = _num(q.get("score"))
            if not rec.get("genre"):
                rec["genre"] = s.get("genre") or ""

    async for w in db.col("overseas_works").find({}):
        key = ("overseas", w["_id"])
        perf = w.get("performance") or []
        if key not in records and perf:
            records[key] = normalize_snapshot({
                "work_type": "overseas", "work_id": w["_id"],
                "title": (w.get("title_candidates") or ["Untitled"])[0],
                "genre": w.get("trope_key") or "", "platform": w.get("platform") or "KDP",
                "reads": sum(int(p.get("reads") or 0) for p in perf),
                "revenue": round(sum(float(p.get("revenue_usd") or 0) for p in perf), 2),
                "currency": "USD", "signed_status": "published",
                "source": "存量海外复盘"})
    # 头条无存量表现字段，仅统一快照
    # 模型成本：model_usage 按 project_id 汇总（长篇）；其余线用快照 cost
    cost_by_project: dict[str, float] = {}
    model_by_project: dict[str, str] = {}
    async for u in db.col("model_usage").find({}, {"project_id": 1, "cost": 1,
                                                  "model_name": 1, "model_display_name": 1}):
        pid = u.get("project_id")
        if pid:
            cost_by_project[pid] = cost_by_project.get(pid, 0.0) + float(u.get("cost") or 0)
            if u.get("model_name"):
                model_by_project[pid] = u["model_name"]
    for rec in records.values():
        if rec["work_type"] == "novel" and rec.get("work_id") in cost_by_project:
            if rec.get("cost") is None:
                rec["cost"] = round(cost_by_project[rec["work_id"]], 4)
            if not rec.get("model_name"):
                rec["model_name"] = model_by_project.get(rec["work_id"], "")
    return list(records.values())


# ---------- 校准分析（纯函数，可测） ----------

def pearson(pairs: list[tuple[float, float]]) -> float | None:
    if len(pairs) < 3:
        return None
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    if statistics.pstdev(xs) == 0 or statistics.pstdev(ys) == 0:
        return None
    mx, my = statistics.mean(xs), statistics.mean(ys)
    num = sum((x - mx) * (y - my) for x, y in pairs)
    den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
    return round(num / den, 3) if den else None


def _mean(vals: list[float]) -> float | None:
    return round(statistics.mean(vals), 4) if vals else None


def score_bands(records: list[dict]) -> list[dict]:
    bands = [(0, 80, "<80"), (80, 85, "80-85"), (85, 88, "85-88"),
             (88, 90, "88-90"), (90, 101, "≥90")]
    out = []
    for lo, hi, label in bands:
        rows = [r for r in records if r.get("review_score") is not None
                and lo <= r["review_score"] < hi]
        signed = [r for r in rows if r.get("signed_status") in ("signed", "rejected")]
        out.append({
            "band": label, "count": len(rows),
            "avg_completion_rate": _mean([r["completion_rate"] for r in rows
                                          if r.get("completion_rate") is not None]),
            "avg_follow_rate": _mean([r["follow_rate"] for r in rows
                                      if r.get("follow_rate") is not None]),
            "avg_reads": _mean([r["reads"] for r in rows if r.get("reads") is not None]),
            "avg_revenue": _mean([r["revenue"] for r in rows if r.get("revenue") is not None]),
            "sign_rate": (round(sum(1 for r in signed if r["signed_status"] == "signed")
                                / len(signed), 3) if signed else None),
            "sign_sample": len(signed),
            "conclusive": len(rows) >= MIN_SAMPLE_BAND,
        })
    return out


def dimension_predictiveness(records: list[dict]) -> list[dict]:
    dims: dict[str, list[tuple[float, float]]] = {}
    for r in records:
        target = r.get("completion_rate")
        if target is None:
            target = r.get("follow_rate")
        if target is None:
            continue
        for k, v in (r.get("dimensions") or {}).items():
            n = _num(v)
            if n is not None:
                dims.setdefault(k, []).append((n, target))
    out = [{"dimension": k, "sample": len(pairs), "correlation": pearson(pairs),
            "conclusive": len(pairs) >= MIN_SAMPLE_CORRELATION}
           for k, pairs in dims.items()]
    return sorted(out, key=lambda d: -(abs(d["correlation"]) if d["correlation"] is not None else -1))


def genre_ranking(records: list[dict]) -> list[dict]:
    by: dict[str, list[dict]] = {}
    for r in records:
        if r.get("genre"):
            by.setdefault(r["genre"], []).append(r)
    out = []
    for genre, rows in by.items():
        out.append({
            "genre": genre, "count": len(rows),
            "avg_reads": _mean([r["reads"] for r in rows if r.get("reads") is not None]),
            "avg_completion_rate": _mean([r["completion_rate"] for r in rows
                                          if r.get("completion_rate") is not None]),
            "total_revenue": round(sum(r["revenue"] for r in rows
                                       if r.get("revenue") is not None), 2),
            "avg_revenue": _mean([r["revenue"] for r in rows if r.get("revenue") is not None]),
            "sign_rate": _sign_rate(rows),
            "weight": genre_weight(rows, records),
        })
    return sorted(out, key=lambda g: (-(g["avg_revenue"] or 0), -g["count"]))


def _sign_rate(rows: list[dict]) -> float | None:
    signed = [r for r in rows if r.get("signed_status") in ("signed", "rejected")]
    if not signed:
        return None
    return round(sum(1 for r in signed if r["signed_status"] == "signed") / len(signed), 3)


def genre_weight(genre_rows: list[dict], all_records: list[dict]) -> float:
    """题材真实权重：收益/完读相对全体中位，小样本收缩，钳制 [0.8, 1.25]。"""
    def signal(rows):
        rev = [r["revenue"] for r in rows if r.get("revenue") is not None]
        comp = [r["completion_rate"] for r in rows if r.get("completion_rate") is not None]
        vals = []
        if rev:
            vals.append(statistics.mean(rev))
        if comp:
            vals.append(statistics.mean(comp) * 1000)  # 与收益同量级粗对齐
        return statistics.mean(vals) if vals else None

    g, overall = signal(genre_rows), signal(all_records)
    if g is None or not overall:
        return 1.0
    ratio = g / overall
    shrink = len(genre_rows) / (len(genre_rows) + 5)  # 小样本向 1 收缩防过拟合
    weight = 1.0 + (ratio - 1.0) * shrink * 0.5
    return round(max(WEIGHT_MIN, min(WEIGHT_MAX, weight)), 3)


def model_roi(records: list[dict]) -> list[dict]:
    by: dict[str, list[dict]] = {}
    for r in records:
        if r.get("model_name"):
            by.setdefault(r["model_name"], []).append(r)
    out = []
    for model, rows in by.items():
        cost = sum(r["cost"] for r in rows if r.get("cost") is not None)
        revenue = sum(r["revenue"] for r in rows if r.get("revenue") is not None)
        publishable = sum(1 for r in rows if r.get("signed_status") in ("signed", "published"))
        out.append({
            "model_name": model, "works": len(rows),
            "total_cost": round(cost, 4), "total_revenue": round(revenue, 2),
            "roi": round((revenue - cost) / cost, 3) if cost > 0 else None,
            "publishable_rate": round(publishable / len(rows), 3) if rows else None,
            "avg_review_score": _mean([r["review_score"] for r in rows
                                       if r.get("review_score") is not None]),
            "avg_completion_rate": _mean([r["completion_rate"] for r in rows
                                          if r.get("completion_rate") is not None]),
        })
    return sorted(out, key=lambda m: -(m["roi"] if m["roi"] is not None else -999))


def title_performance(records: list[dict]) -> dict:
    rows = [r for r in records if r.get("title") and r.get("reads") is not None]
    def bucket(pred):
        sel = [r for r in rows if pred(r["title"])]
        return {"count": len(sel), "avg_reads": _mean([r["reads"] for r in sel]),
                "avg_completion_rate": _mean([r["completion_rate"] for r in sel
                                              if r.get("completion_rate") is not None])}
    return {
        "sample": len(rows),
        "conclusive": len(rows) >= MIN_SAMPLE_CORRELATION,
        "short_title_le15": bucket(lambda t: len(t) <= 15),
        "long_title_gt15": bucket(lambda t: len(t) > 15),
        "with_question_or_exclaim": bucket(lambda t: any(c in t for c in "？?！!")),
        "with_number": bucket(lambda t: any(c.isdigit() for c in t)),
        "top_titles": [{"title": r["title"], "reads": r["reads"],
                        "completion_rate": r.get("completion_rate")}
                       for r in sorted(rows, key=lambda r: -r["reads"])[:5]],
    }


def threshold_suggestions(records: list[dict], settings: dict) -> list[dict]:
    """基于分数段真实签约/完读给出建议线；只建议不生效，样本不足不建议。"""
    out = []
    for work_type, setting_key, label in (
            ("novel", "quality_pass_score", "长篇质量通过线"),
            ("short_story", "short_story_pass_score", "短故事投稿线")):
        rows = [r for r in records if r["work_type"] == work_type
                and r.get("review_score") is not None
                and r.get("signed_status") in ("signed", "rejected", "published")]
        current = float(settings.get(setting_key) or (85 if work_type == "novel" else 88))
        item = {"work_type": work_type, "setting_key": setting_key, "label": label,
                "current": current, "sample": len(rows), "suggested": None,
                "reason": "", "conclusive": False}
        if len(rows) < MIN_SAMPLE_SUGGESTION:
            item["reason"] = (f"样本不足（{len(rows)}/{MIN_SAMPLE_SUGGESTION}），"
                              "暂不建议调整，继续回填真实结果")
            out.append(item)
            continue
        # 找签约率明显跃升的最低分数档（80/83/85/88/90）
        best = None
        for cand in (80, 83, 85, 88, 90):
            above = [r for r in rows if r["review_score"] >= cand]
            below = [r for r in rows if r["review_score"] < cand]
            if len(above) < 3 or len(below) < 2:
                continue
            rate_above = _sign_rate(above) or 0
            rate_below = _sign_rate(below) or 0
            if best is None or (rate_above - rate_below) > best[1]:
                best = (cand, rate_above - rate_below, rate_above, rate_below,
                        len(above), len(below))
        if best and best[1] >= 0.2 and best[0] != current:
            item.update({"suggested": float(best[0]), "conclusive": True,
                         "reason": (f"≥{best[0]}分签约/发布率{best[2]:.0%}（{best[4]}篇），"
                                    f"低于{best[0]}分仅{best[3]:.0%}（{best[5]}篇），"
                                    f"建议线由{current:g}调整为{best[0]}")})
        else:
            item.update({"suggested": current, "conclusive": True,
                         "reason": "各分数段真实通过率无明显跃升，现行线合理，保持不变"})
        out.append(item)
    return out


def analyze(records: list[dict], settings: dict) -> dict:
    scored = [r for r in records if r.get("review_score") is not None]
    comp_pairs = [(r["review_score"], r["completion_rate"]) for r in scored
                  if r.get("completion_rate") is not None]
    follow_pairs = [(r["review_score"], r["follow_rate"]) for r in scored
                    if r.get("follow_rate") is not None]
    revenue_pairs = [(r["review_score"], r["revenue"]) for r in scored
                     if r.get("revenue") is not None]
    return {
        "sample": {"works": len(records), "scored": len(scored),
                   "with_completion": len(comp_pairs), "with_follow": len(follow_pairs),
                   "with_revenue": len(revenue_pairs),
                   "by_type": {t: sum(1 for r in records if r["work_type"] == t)
                               for t in WORK_TYPES}},
        "correlation": {
            "score_vs_completion": pearson(comp_pairs),
            "score_vs_follow": pearson(follow_pairs),
            "score_vs_revenue": pearson(revenue_pairs),
            "conclusive": len(comp_pairs) >= MIN_SAMPLE_CORRELATION
                          or len(follow_pairs) >= MIN_SAMPLE_CORRELATION,
            "note": ("相关系数为皮尔逊 r，样本<5 不下结论"
                     if len(comp_pairs) < MIN_SAMPLE_CORRELATION
                     and len(follow_pairs) < MIN_SAMPLE_CORRELATION
                     else "r 越接近 1 审稿分越能预测真实表现，接近 0 说明审稿与读者脱节"),
        },
        "score_bands": score_bands(records),
        "dimensions": dimension_predictiveness(records),
        "genres": genre_ranking(records),
        "models": model_roi(records),
        "titles": title_performance(records),
        "threshold_suggestions": threshold_suggestions(records, settings),
        "records": serialize(records),
    }


# ---------- 反哺：题材权重与调整留痕 ----------

def sanitize_weights(weights) -> dict:
    """脏权重清洗：非 dict/空键/非有限数/布尔一律丢弃，值钳制有界。"""
    out = {}
    if not isinstance(weights, dict):
        return out
    for k, v in weights.items():
        key = str(k or "").strip()[:60]
        if not key or isinstance(v, bool):
            continue
        n = _num(v)
        if n is None:
            continue
        out[key] = round(max(WEIGHT_MIN, min(WEIGHT_MAX, n)), 3)
    return out


async def current_genre_weights(db: Database) -> dict:
    settings = await db.get_settings()
    return sanitize_weights(settings.get("feedback_genre_weights"))


async def _cas_setting(db: Database, key: str, expected, value) -> bool:
    """设置 CAS：仅当现值仍为 expected 才写（防刷新/回滚并发互覆盖）。"""
    col = db.col("system_settings")
    doc = await col.find_one({"_id": key})
    if doc is None:
        if expected not in (None, {}, ""):
            return False
        try:
            await col.insert_one({"_id": key, "value": value,
                                  "updated_at": now()})
        except DuplicateKeyError:
            return False
    else:
        res = await col.update_one(
            {"_id": key, "value": expected},
            {"$set": {"value": value, "updated_at": now()}})
        if not res.matched_count:
            return False
    await col.update_one({"_id": "__settings_version__"},
                         {"$inc": {"value": 1},
                          "$set": {"updated_at": now()}}, upsert=True)
    db._settings_cache = None  # type: ignore[attr-defined]
    return True



async def _raw_setting(db: Database, key: str):
    doc = await db.col("system_settings").find_one({"_id": key})
    return doc.get("value") if doc else None


async def refresh_genre_weights(db: Database, *, actor: str = "系统") -> dict:
    """按真实数据重算题材权重并留痕；CAS 写防并发刷新/回滚互覆盖。"""
    records = await collect_records(db)
    new_weights = sanitize_weights(
        {g["genre"]: g["weight"] for g in genre_ranking(records)
         if g["count"] >= 1 and g.get("genre")})
    for _ in range(3):
        raw_old = await _raw_setting(db, "feedback_genre_weights")
        old = sanitize_weights(raw_old)
        if new_weights == old:
            return {"weights": new_weights, "changed": False}
        expected = raw_old if raw_old is not None else {}
        if await _cas_setting(db, "feedback_genre_weights",
                              expected, new_weights):
            await db.col("feedback_adjustments").insert_one({
                "_id": new_id("fadj_"), "kind": "genre_weights",
                "actor": actor, "before": old, "after": new_weights,
                "sample_works": len(records), "created_at": now(),
                "note": "按真实收益/完读重算题材权重（0.8-1.25，小样本收缩）"})
            return {"weights": new_weights, "changed": True, "before": old}
    raise ValueError("题材权重刚被其他操作更新，请刷新后重试")


def apply_genre_weight(candidate: dict, weights: dict) -> dict:
    """选题候选总分叠加真实题材权重（有界），保留原始分可追溯。

    空题材不匹配任何权重（旧逻辑 genre="" 时 "" in key 恒真误配）；
    脏权重（字符串/NaN/布尔）跳过不崩。精确匹配优先于子串匹配。
    """
    genre = str(candidate.get("genre") or "").strip()
    clean = sanitize_weights(weights)
    weight = 1.0
    if genre:
        if genre in clean:
            weight = clean[genre]
        else:
            for key, w in clean.items():
                if key in genre or genre in key:
                    weight = w
                    break
    base = _num(candidate.get("total_score")) or 0.0
    candidate["base_total_score"] = base
    candidate["genre_weight"] = weight
    candidate["total_score"] = round(max(0.0, min(100.0, base * weight)), 1)
    return candidate


async def rollback_adjustment(db: Database, adjustment_id: str) -> dict:
    """回滚带版本守卫：现值已被后续调整改过时拒绝回滚旧记录，
    防把新权重/新阈值静默覆盖回旧值。"""
    adj = await db.col("feedback_adjustments").find_one({"_id": adjustment_id})
    if not adj:
        raise ValueError("调整记录不存在")
    if adj.get("kind") == "genre_weights":
        raw_cur = await _raw_setting(db, "feedback_genre_weights")
        if sanitize_weights(raw_cur) != sanitize_weights(adj.get("after")):
            raise ValueError(
                "题材权重已被后续调整更新，不能回滚这条旧记录；"
                "请回滚最新一条或重新刷新权重")
        expected = raw_cur if raw_cur is not None else {}
        if not await _cas_setting(db, "feedback_genre_weights", expected,
                                  sanitize_weights(adj.get("before"))):
            raise ValueError("题材权重刚被其他操作更新，请刷新后重试")
    elif adj.get("kind") == "threshold":
        settings = await db.get_settings()
        cur = settings.get(adj["setting_key"])
        if _num(cur) != _num(adj.get("after")):
            raise ValueError(
                "该阈值已被后续调整更新，不能回滚这条旧记录")
        await db.set_setting(adj["setting_key"], adj.get("before"))
    else:
        raise ValueError("该调整类型不可回滚")
    await db.col("feedback_adjustments").insert_one({
        "_id": new_id("fadj_"), "kind": "rollback", "actor": "用户",
        "rollback_of": adjustment_id, "before": adj.get("after"),
        "after": adj.get("before"), "created_at": now(), "note": "用户回滚"})
    return {"rolled_back": adjustment_id}


async def confirm_threshold(db: Database, setting_key: str, value: float) -> dict:
    """阈值建议须用户确认才调用此处生效，并留痕可回滚。"""
    if setting_key not in ("quality_pass_score", "short_story_pass_score"):
        raise ValueError("不支持的阈值项")
    num = _num(value)
    if num is None or not 50 <= num <= 100:
        raise ValueError("阈值须在 50-100 之间")
    settings = await db.get_settings()
    before = settings.get(setting_key)
    await db.set_setting(setting_key, float(num))
    await db.col("feedback_adjustments").insert_one({
        "_id": new_id("fadj_"), "kind": "threshold", "actor": "用户确认",
        "setting_key": setting_key, "before": before, "after": float(num),
        "created_at": now(), "note": "真实数据校准建议，用户确认后生效"})
    return {"setting_key": setting_key, "before": before, "after": float(num)}


def completion_drop_hint(records: list[dict], project_id: str) -> dict | None:
    """趋势守卫参考：该项目真实完读/追读掉点提示（无数据返回 None 不编造）。"""
    rows = [r for r in records if r["work_type"] == "novel"
            and r.get("work_id") == project_id]
    if not rows:
        return None
    r = rows[0]
    comp, follow = r.get("completion_rate"), r.get("follow_rate")
    if comp is None and follow is None:
        return None
    level = "未见明显"
    if (comp is not None and comp < 0.3) or (follow is not None and follow < 0.2):
        level = "主要可能"
    elif (comp is not None and comp < 0.5) or (follow is not None and follow < 0.35):
        level = "可能"
    parts = []
    if comp is not None:
        parts.append(f"真实完读率{comp:.0%}")
    if follow is not None:
        parts.append(f"追读/留存{follow:.0%}")
    return {"code": "real_completion_drop", "label": "真实读者掉点", "level": level,
            "evidence": {"completion_rate": comp, "follow_rate": follow,
                         "reads": r.get("reads")},
            "conclusion": "、".join(parts) + ("，读者在中途流失明显，优先强化章末钩子与冲突。"
                                              if level != "未见明显" else "，读者留存尚可。")}
