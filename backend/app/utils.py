"""通用工具：时间、ID、序列化、分页、相似度、CSV、文本处理。"""
from __future__ import annotations

import csv
import io
import json
import math
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any


# 用户可见中文标签（日志/接口文案用；枚举存储值不变）
STATUS_LABELS_CN = {
    "PENDING": "待处理", "RUNNING": "进行中", "REVIEWING": "审查中", "REVISING": "修订中",
    "APPROVED": "已通过", "ARCHIVED": "已归档", "PUBLISH_PENDING": "待发布",
    "PUBLISHED": "已发布", "FAILED": "失败", "QUARANTINED": "已隔离",
}
TASK_TYPE_LABELS_CN = {
    "write_chapter": "章节生产", "plan_novel": "整本策划", "publish_prepare": "发布包准备",
    "write_short_story": "短故事生产", "detemplate_polish": "去模板化批量润色",
}
SETTING_LABELS_CN = {
    "worker_concurrency": "全局并发任务数", "project_concurrency": "单项目并发任务数",
    "task_lease_seconds": "任务租约秒数", "task_timeout_seconds": "任务超时秒数",
    "max_rework_rounds": "最大返工轮数", "quality_pass_score": "长篇质量通过分数",
    "short_story_pass_score": "短故事投稿线分数",
    "quality_dimension_floor": "单维度最低分",
    "word_count_min": "章节最少字数", "word_count_max": "章节最多字数",
    "word_count_tolerance_ratio": "字数容忍倍率",
    "word_count_split_ratio": "严重超量拆章倍率",
    "rework_word_count_min": "返工稿最少字数",
    "originality_internal_threshold": "项目内相似度阈值",
    "originality_cross_threshold": "跨项目相似度阈值",
    "global_cost_limit": "全局费用上限", "max_llm_calls_per_task": "单任务模型调用上限",
    "backup_interval_minutes": "自动备份间隔（分钟）",
    "default_max_tokens": "默认最大输出长度", "default_temperature": "默认温度",
    "initial_plan_chapters": "初始策划章节数", "worker_enabled": "启用后台任务",
    "model_assignments": "任务模型分配", "default_model_id": "默认模型",
    "auto_publish_enabled": "自动发布开关", "publish_mode": "发布模式",
    "market_auto_enabled": "主动市场研究", "market_auto_interval_hours": "市场研究间隔（小时）",
    "market_focus_keywords": "市场关注题材",
    "auto_create_from_topics": "自动选题并创作",
    "auto_create_min_score": "自动创作最低分",
    "auto_create_max_per_run": "每轮自动创作上限",
    "toutiao_focus_domains": "头条关注领域",
    "toutiao_auto_enabled": "头条主动采集",
    "toutiao_collect_interval_hours": "头条采集间隔（小时）",
    "score_guard_enabled": "分数趋势守卫", "score_guard_decline_chapters": "守卫连降章数",
    "score_guard_mean_window": "守卫均分窗口（章）",
    "score_guard_mean_drop_threshold": "守卫均分下降阈值",
    "score_guard_observation_chapters": "守卫观察章数",
    "score_guard_switch_backup_model": "守卫换备用模型",
}


def status_cn(v) -> str:
    return STATUS_LABELS_CN.get(str(v), str(v or "无"))


def task_type_cn(v) -> str:
    return TASK_TYPE_LABELS_CN.get(str(v), str(v or ""))


def setting_cn(v) -> str:
    return SETTING_LABELS_CN.get(str(v), str(v or ""))


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex}" if prefix else uuid.uuid4().hex


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_dt(s: str | datetime | None) -> datetime | None:
    if s is None or isinstance(s, datetime):
        return s
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


_INTERNAL_FIELDS = {
    "shingle_hashes", "shingle_backfilled", "applied_memory_ids",
    "execution_token", "api_key_enc", "api_key", "_plain_key",
    "generation_segments", "generation_key", "dedupe_key", "snapshot_key",
    "toutiao_dedupe_key", "topic_dedupe_key", "active_key",
    "idempotency_key", "_deduplicated",
}
_PATH_FIELDS = {"archive_path", "package_path", "zip_path", "dir",
                "data_dir", "archive_dir", "export_dir", "package_dir",
                "backup_dir", "log_dir"}


def relativize_path(value: Any) -> Any:
    """绝对路径对外只保留 data/ 起的相对段（无则文件名），不泄本机目录。"""
    if not isinstance(value, str) or not value:
        return value
    norm = value.replace("\\", "/")
    if not (norm.startswith("/") or re.match(r"^[A-Za-z]:/", norm)):
        return value
    parts = [p for p in norm.split("/") if p and p != "."]
    if "data" in parts:
        return "/".join(parts[parts.index("data"):])
    return parts[-1] if parts else value


def serialize(doc: Any) -> Any:
    """把 Mongo 文档转换为可 JSON 序列化的结构（_id -> id，datetime -> ISO）。

    内部去重/租约/密钥字段不下发；路径字段相对化，不泄本机绝对路径。
    """
    if doc is None:
        return None
    if isinstance(doc, (list, tuple)):
        return [serialize(d) for d in doc]
    if isinstance(doc, datetime):
        return iso(doc)
    if isinstance(doc, dict):
        out = {}
        for k, v in doc.items():
            if k in _INTERNAL_FIELDS or str(k).startswith("_plain"):
                continue  # 内部/敏感字段不下发
            if k == "checkpoint" and isinstance(v, dict):
                # 只下发检查点摘要，不回全文（正文/pending_issues 等体积大且含内部状态）
                out["checkpoint"] = {ck: serialize(v.get(ck)) for ck in
                            ("stage", "round", "rework_count", "current_version_number",
                             "current_title", "memory_version", "split_to_chapter",
                             # 去模板化批量润色进度（前端常驻可见）
                             "progress_detail", "before", "after_rounds", "result")
                            if v.get(ck) is not None}
                continue
            key = "id" if k == "_id" else k
            out[key] = relativize_path(v) if k in _PATH_FIELDS \
                else serialize(v)
        return out
    if isinstance(doc, float):
        return doc if math.isfinite(doc) else None
    if isinstance(doc, (str, int, bool)):
        return doc
    return str(doc)


def page_args(page: int, page_size: int) -> tuple[int, int]:
    page = max(1, page)
    page_size = min(100, max(1, page_size))
    return (page - 1) * page_size, page_size


def paged(items: list, total: int, page: int, page_size: int) -> dict:
    # 元数据回显钳制后的值，与 page_args 实际取数口径一致
    page = max(1, int(page or 1))
    page_size = min(100, max(1, int(page_size or 1)))
    return {"items": items, "total": total, "page": page, "page_size": page_size,
            "pages": (total + page_size - 1) // page_size if page_size else 0}


def cost_match(extra: dict | None = None) -> dict:
    """费用统计统一口径：成功调用 + 失败但已估算落账（estimated）的调用。"""
    q = dict(extra or {})
    q["$or"] = [{"success": True}, {"estimated": True}]
    return q


def local_tz_offset() -> str:
    """本机时区 UTC 偏移字符串（Mongo $dateToString timezone 参数用）。"""
    off = datetime.now().astimezone().utcoffset() or timedelta(0)
    total = int(off.total_seconds() // 60)
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 60:02d}:{total % 60:02d}"


def local_day_start_utc(days_ago: int = 0) -> datetime:
    """本机时区某日零点对应的 UTC 时刻（成本按本地日切分）。"""
    local_now = datetime.now().astimezone()
    start = (local_now - timedelta(days=days_ago)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc)


def local_date_str(days_ago: int = 0) -> str:
    return (datetime.now().astimezone() - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def parse_json_loose(text: str) -> Any:
    """容错解析 LLM 输出的 JSON：去除代码围栏，截取首个 JSON 对象/数组。"""
    if text is None:
        raise ValueError("空内容")
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except Exception:
        pass
    start_candidates = [i for i in (t.find("{"), t.find("[")) if i >= 0]
    if not start_candidates:
        raise ValueError("未找到 JSON 内容")
    start = min(start_candidates)
    opener = t[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(t)):
        ch = t[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return json.loads(t[start:i + 1])
    raise ValueError("JSON 不完整")


def safe_json_dumps(obj, **kwargs) -> str:
    """带 datetime 转字符串兜底的 json.dumps。"""
    kwargs.setdefault("ensure_ascii", False)
    kwargs.setdefault("default", str)
    return json.dumps(obj, **kwargs)


def count_cjk_words(text: str) -> int:
    """中文小说字数：统计非空白字符数（含标点），与网文平台惯例接近。"""
    return len(re.sub(r"\s+", "", text or ""))


# ---------------- 文本相似度 / 重复检测 ----------------
def _normalize(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def shingles(text: str, k: int = 8) -> set[str]:
    n = _normalize(text)
    if len(n) < k:
        return {n} if n else set()
    return {n[i:i + k] for i in range(len(n) - k + 1)}


def shingle_hashes(text: str, k: int = 8) -> list[int]:
    """8-gram 的 64 位哈希集合（排序后落库），用于原创性候选检索。

    归档时预计算并存入 chapters.shingle_hashes（多键索引），审查时用
    $in 命中的候选章节比对，不再全量加载全部章节正文。
    """
    import hashlib
    out = set()
    for s in shingles(text, k):
        digest = hashlib.sha1(s.encode("utf-8")).digest()
        out.add(int.from_bytes(digest[:8], "big", signed=True))
    return sorted(out)



def containment(a: set, b: set) -> float:
    """a 中被 b 覆盖的比例（用于检测整段搬运）。"""
    if not a:
        return 0.0
    return len(a & b) / len(a)


def write_text_lf(path, text: str, *, exclusive: bool = False) -> None:
    """以固定 LF 换行写文本文件（Windows 下也保证正文/归档内容与数据库完全一致）。exclusive=True 时不覆盖已有文件。"""
    with open(path, "x" if exclusive else "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def split_paragraphs(text: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"\n+", text or "") if p.strip()]
    return parts


def _normalize_quotes_segment(t: str) -> str:
    # 双引号：本段内成对才转换，奇数说明本段残缺、整段不动（不跨段配对，
    # 否则一段缺引号会把后面所有段落的开/闭全部翻转）
    if t.count('"') and t.count('"') % 2 == 0:
        out, opening = [], True
        for ch in t:
            if ch == '"':
                out.append("“" if opening else "”")
                opening = not opening
            else:
                out.append(ch)
        t = "".join(out)
    # 单引号：只认中文语境（前后为汉字/中文标点/空白/边界）的候选，
    # 候选数为偶数才配对转换，避免误伤英文撇号。
    cand = []
    for i, ch in enumerate(t):
        if ch != "'":
            continue
        prev = t[i - 1] if i > 0 else ""
        nxt = t[i + 1] if i + 1 < len(t) else ""
        def _cjk_ctx(c: str) -> bool:
            return c == "" or c.isspace() or "\u4e00" <= c <= "\u9fff" or c in "，。！？；：、…—“”‘’「」『』《》〈〉【】（）"
        if _cjk_ctx(prev) and _cjk_ctx(nxt):
            cand.append(i)
    if cand and len(cand) % 2 == 0:
        chars = list(t)
        for k, i in enumerate(cand):
            chars[i] = "‘" if k % 2 == 0 else "’"
        t = "".join(chars)
    return t


def normalize_quotes(text: str) -> str:
    """直引号转中文引号：按段配对（段内成对才转），不成对的段不乱转。

    模型常输出直双引号对白，发布到平台显得不规范。嵌套对白的单引号
    在段内独立配对；英文单词内的撇号（如 don't）不参与配对。
    只动标点不动内容。
    """
    return "\n".join(_normalize_quotes_segment(seg)
                      for seg in (text or "").split("\n"))


# 结构/内部标记标签：生成提示词里的结构名被模型抄进正文时剥离。
# 只认已知内部标签，不动小说正文里合法的【系统】等设定文本。
_INTERNAL_LABELS = {
    "标题钩子", "标题", "开头", "开头三行", "导语", "事件脉络", "事件经过",
    "多方观点", "各方观点", "观点", "影响分析", "影响", "结尾互动", "结尾",
    "互动", "正文", "大纲", "结构", "钩子", "爽点", "伏笔", "人物设定",
    "设定", "写作要求", "提示词", "任务", "目标", "背景", "冲突", "转折",
    "高潮", "铺垫", "起因", "经过", "结果", "总结", "分析", "解读",
    "要点", "收束", "开场", "第一段", "第二段", "第三段", "第四段", "第五段",
    "起", "承", "转", "合", "起承转合", "资讯解读", "微头条观点",
    "短故事素材", "长篇题材", "AI生成", "模型", "字数", "配图建议",
    "hook", "outline", "structure", "opening", "ending", "summary",
    "chapter outline", "scene", "beat", "beats", "note", "notes",
}
_LABEL_RE = re.compile(r"^\s*(?:【([^】]{1,16})】|\[([^\]]{1,24})\]|\*\*([^*]{1,16})\*\*)\s*[:：]?\s*")
_PLAIN_LABEL_RE = re.compile(r"^\s*([^\s，。；：:]{2,8})\s*[:：]\s*")


def strip_internal_markers(text: str, *, aggressive: bool = False) -> str:
    """剥离正文里的结构标签与内部标记（发布包/复制正文专用）。

    aggressive=True（头条资讯类）：段首任何【短标签】都剥；
    默认（小说类）：只剥已知内部标签，保留【系统】等正文设定。
    整段只有标签的段落整段删除；标签后的正文保留。
    """
    out = []
    for para in split_paragraphs((text or "").replace("\r\n", "\n").replace("\r", "\n")):
        p = para.strip()
        for _ in range(3):  # 连续多个标签逐个剥
            m = _LABEL_RE.match(p)
            if m:
                label = next(g for g in m.groups() if g).strip()
                if aggressive or label in _INTERNAL_LABELS \
                        or label.lower() in _INTERNAL_LABELS:
                    p = p[m.end():].strip()
                    continue
                break
            m2 = _PLAIN_LABEL_RE.match(p)
            if m2 and m2.group(1).strip() in _INTERNAL_LABELS:
                p = p[m2.end():].strip()
                continue
            break
        if p:
            out.append(p)
    return "\n\n".join(out)


def normalize_paragraphs(text: str) -> str:
    """发布格式规范化：段间空行 + 直引号转中文引号，只动空白/标点不动内容。

    模型常以单换行分段，粘贴到番茄作家后台会被合并成大段；
    单换行/多空行/CRLF/段首尾空白一律归一为段间一个空行；
    已知结构/内部标签（【标题钩子】等）一并剥离，不进发布正文。
    """
    body = strip_internal_markers(text or "")
    return normalize_quotes(body)


def chapter_heading(chapter_number, title: str) -> str:
    """「第N章 标题」；标题本身已带第N章前缀时不重复添加。"""
    head = (title or "").strip()
    if chapter_number is None:
        return head
    if re.match(rf"^第\s*{int(chapter_number)}\s*章", head):
        return head
    return f"第{chapter_number}章 {head}".strip()


def format_publish_text(title: str, content: str, chapter_number=None) -> str:
    """可直接粘贴到平台后台的纯文本：标题单独一行 + 空行 + 规范化正文。"""
    head = chapter_heading(chapter_number, title)
    body = normalize_paragraphs(content)
    return f"{head}\n\n{body}\n" if head else f"{body}\n"


def duplicate_paragraphs(text: str, min_len: int = 20) -> list[dict]:
    """检测章节内部重复段落（完全相同或高度相似）。"""
    paras = split_paragraphs(text)
    found = []
    seen: list[tuple[int, str, set]] = []
    for idx, p in enumerate(paras):
        norm = _normalize(p)
        if len(norm) < min_len:
            seen.append((idx, p, set()))
            continue
        sh = shingles(p, 6)
        for j, prev, psh in seen:
            if not psh:
                continue
            same = norm == _normalize(prev)
            sim = max(containment(sh, psh), containment(psh, sh))
            if same or sim >= 0.8:
                found.append({"first_paragraph": j + 1, "duplicate_paragraph": idx + 1,
                              "similarity": round(1.0 if same else sim, 3),
                              "evidence": p[:120]})
                break
        seen.append((idx, p, sh))
    return found


def repeated_sentences(text: str, min_len: int = 12, max_items: int = 10) -> list[dict]:
    """重复句检测（机械重复表达）。"""
    sents = [s.strip() for s in re.split(r"[。！？!?\n]+", text or "") if len(_normalize(s)) >= min_len]
    counter: dict[str, int] = {}
    for s in sents:
        k = _normalize(s)
        counter[k] = counter.get(k, 0) + 1
    out = []
    for s in sents:
        k = _normalize(s)
        if counter.get(k, 0) >= 3:
            out.append({"sentence": s[:100], "count": counter[k]})
            counter[k] = 0
        if len(out) >= max_items:
            break
    return out


def extract_quotes(text: str, max_quotes: int = 200) -> list[str]:
    """抽取对话句，用于人物语言风格与重复检查。"""
    quotes = re.findall(
        r"“([^”]{2,500})”|「([^」]{2,500})」|『([^』]{2,500})』|\"([^\"]{2,500})\"",
        text or "")
    quotes = [next(g for g in m if g) for m in quotes]
    return quotes[:max_quotes]


def language_profile(text: str) -> dict:
    paras = split_paragraphs(text)
    quotes = extract_quotes(text)
    n = max(1, len(_normalize(text)))
    return {
        "paragraph_count": len(paras),
        "dialogue_count": len(quotes),
        "dialogue_ratio": round(sum(len(q) for q in quotes) / n, 3),
        "avg_paragraph_len": round(sum(len(p) for p in paras) / max(1, len(paras)), 1),
    }


# ---------------- CSV ----------------
MAX_CSV_ROWS = 5000
MAX_CSV_TEXT_CHARS = 4_000_000


def parse_csv_text(csv_text: str, *, max_rows: int = MAX_CSV_ROWS,
                   max_chars: int = MAX_CSV_TEXT_CHARS) -> list[dict]:
    """解析 CSV；边读边停（超行数/超长立即报错，不全量载入再判）。

    格式损坏（NUL 字节/引号未闭合/单字段超限等）抛 ValueError 转 400。
    """
    if len(csv_text or "") > max_chars:
        raise ValueError(f"CSV 内容过长（上限 {max_chars} 字符），请分批导入")
    csv_text = (csv_text or "").lstrip("\ufeff")
    if "\x00" in csv_text:
        raise ValueError("CSV 包含非法空字节")
    try:
        reader = csv.DictReader(io.StringIO(csv_text), strict=True)
        rows = []
        for row in reader:
            clean = {(k or "").strip().lstrip("\ufeff"): (v or "").strip()
                     for k, v in row.items() if k is not None}
            if any(clean.values()):
                rows.append(clean)
                if len(rows) > max_rows:
                    raise ValueError(f"单次导入最多 {max_rows} 行，请分批导入")
    except csv.Error as e:
        raise ValueError(f"CSV 格式无效：{e}") from e
    return rows


def to_csv_text(rows: list[dict], columns: list[str]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        flat = {}
        for c in columns:
            v = r.get(c, "")
            flat[c] = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
            # CSV 公式注入防护：剥掉前导 BOM/空格/制表/回车后以 = + - @
            # 开头（Excel 会忽略前导空白仍执行公式）加单引号前缀；
            # 纯数字（含负数）不处理
            if isinstance(flat[c], str):
                probe = flat[c].lstrip("\ufeff \t\r\n")
                if probe[:1] in ("=", "+", "-", "@", "|", "%"):
                    try:
                        float(probe)
                    except ValueError:
                        flat[c] = "'" + flat[c].lstrip("\ufeff")
        w.writerow(flat)
    return buf.getvalue()



def money(v: float) -> float:
    return round(float(v) + 1e-12, 6)
