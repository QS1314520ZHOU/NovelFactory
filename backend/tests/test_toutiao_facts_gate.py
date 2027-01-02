"""头条空洞文回归：结构标签剥离/标题分离/无事实不生成/空话门禁/存量自愈。"""
from __future__ import annotations

import pytest

from app import toutiao as tt
from app.utils import format_publish_text, normalize_paragraphs, strip_internal_markers

pytestmark = pytest.mark.anyio

FACTS = ("2027年1月1日，国家医保局在北京发布通知，居民医保门诊报销比例"
         "由50%提高到60%，年度封顶线从2000元提高到3000元，"
         "全国约9.6亿参保居民受益，政策自2027年3月1日起执行。")

# Qin 截图原样空洞文
HOLLOW = ("【标题钩子】医疗报销政策关系每个人的切身利益，2027年的新变化"
          "究竟意味着什么？\n\n很多人担心看病贵、报销难，而最新的政策风向"
          "似乎在释放信号。\n\n【事件脉络】近期社会关注到，关于2027年看病"
          "报销将出现一系列新变化。虽然具体实施细节仍需等待官方进一步"
          "公布。\n\n【多方观点】部分群众期待新政策能提高报销比例，但目前"
          "关于具体调整幅度的细节尚待核实。\n\n【影响分析】若报销政策在"
          "2027年实现优化，将直接影响就医者的经济压力。\n\n【结尾互动】"
          "你最希望增加哪方面的报销项目？欢迎在评论区分享你的看法。")

GOOD = ("2027年1月1日，国家医保局在北京发布通知，居民医保门诊报销比例"
        "由50%提高到60%。\n\n年度封顶线同步从2000元提高到3000元，"
        "全国约9.6亿参保居民受益。\n\n政策自2027年3月1日起执行，"
        "门诊看病自付部分将明显减少，慢病患者感受最直接。通知还明确，"
        "基层医疗机构报销比例再上浮5个百分点，异地就医备案后按参保地"
        "标准结算，参保人无需垫付后回参保地报销。各地医保部门须在"
        "2027年2月底前完成系统参数调整，定点医院同步更新结算目录，"
        "参保人刷医保码即可按新比例结算。")


def test_strip_labels_all_packages():
    assert "【" not in strip_internal_markers(HOLLOW, aggressive=True)
    # 小说合法设定保留，内部标签剥掉
    novel = "【系统】任务发布。\n\n【标题钩子】他推开门。\n\n事件脉络：众人沉默。"
    out = normalize_paragraphs(novel)
    assert "【系统】" in out and "标题钩子" not in out and "事件脉络" not in out
    pub = format_publish_text("第1章", "【大纲】他推开门，看见满院落雪。", 1)
    assert "大纲" not in pub and "他推开门" in pub


def test_empty_talk_gate_blocks_screenshot():
    q = tt.empty_talk_check(strip_internal_markers(HOLLOW, aggressive=True), FACTS)
    assert not q["passed"] and q["reasons"]
    assert tt.empty_talk_check(GOOD, FACTS)["passed"]
    ok, _ = tt.facts_sufficient("2027看病报销新变化")
    assert not ok
    assert tt.facts_sufficient(FACTS)[0]


async def test_create_work_no_facts_blocked(api):
    called = []

    async def fake(db_, **kw):
        called.append(kw)
        return {"parsed": {"titles": ["标题"], "body": GOOD, "image_tips": []}}

    work = await tt.create_work(db=api["db"], title="2027看病报销新变化",
                                event_title="2027看病报销新变化", llm_caller=fake)
    assert work["status"] == "blocked" and not called  # 无事实不调模型凑文
    assert work["package"]["body"] == "" and work["blocked_reasons"]


async def test_create_work_with_facts_clean_package(api):
    async def fake(db_, **kw):
        assert "50%" in kw["user"]  # 来源事实真喂给模型
        return {"parsed": {"titles": ["【标题钩子】医保报销比例涨到60%"],
                           "body": "医保报销比例涨到60%\n\n【事件脉络】" + GOOD,
                           "image_tips": []}}

    work = await tt.create_work(db=api["db"], title="医保新政", facts=FACTS,
                                llm_caller=fake)
    assert work["status"] == "ready", work["blocked_reasons"]
    pkg = work["package"]
    assert pkg["copy_title"] == "医保报销比例涨到60%"
    assert "【" not in pkg["copy_body"]
    assert not pkg["copy_body"].startswith(pkg["copy_title"])  # 标题不进正文
    assert "60%" in pkg["copy_body"]


async def test_create_work_hollow_retry_then_blocked(api):
    async def fake(db_, **kw):
        return {"parsed": {"titles": ["医保新变化"], "body": HOLLOW,
                           "image_tips": []}}

    work = await tt.create_work(db=api["db"], title="医保", facts=FACTS,
                                llm_caller=fake)
    assert work["status"] == "blocked" and work["package"]["body"] == ""


async def test_create_work_fetch_source_facts(api):
    async def fetcher(url):
        return f"<html><body><p>{FACTS}</p></body></html>", url

    async def fake(db_, **kw):
        return {"parsed": {"titles": ["医保报销比例涨到60%"], "body": GOOD,
                           "image_tips": []}}

    work = await tt.create_work(
        db=api["db"], title="医保", source_url="https://example.com/news",
        llm_caller=fake, fetcher=fetcher)
    assert work["status"] == "ready", work["blocked_reasons"]


async def test_overview_heals_legacy_hollow_package(api):
    from app.utils import new_id, now
    await api["db"].col("toutiao_works").insert_one({
        "_id": new_id("ttwork_"), "title": "旧稿", "domain": "综合",
        "work_type": "article", "status": "ready",
        "package": {"titles": ["【标题钩子】旧标题"], "body": HOLLOW},
        "created_at": now(), "updated_at": now()})
    ov = await tt.overview(api["db"])
    w = ov["works"][0]
    assert w["status"] == "blocked" and w["package"]["body"] == ""
    assert w["blocked_reasons"]
