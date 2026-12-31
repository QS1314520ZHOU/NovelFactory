"""全站UI审计静态回归：空状态收纳、数据闭环不重复样本不足。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "frontend" / "src"


def test_empty_hint_compact_no_big_image():
    empty = (SRC / "components/EmptyHint.vue").read_text(encoding="utf-8")
    assert "el-empty" not in empty
    assert "nf-empty-compact" in empty
    styles = (SRC / "styles.css").read_text(encoding="utf-8")
    assert ".el-table__empty-block { min-height: 44px" in styles
    assert ".el-empty__image { display: none; }" in styles


def test_feedback_no_repeated_sample_insufficient():
    fb = (SRC / "views/Feedback.vue").read_text(encoding="utf-8")
    assert "'样本不足'" not in fb
    assert "some((b: any) => b.count > 0)" in fb  # 空分数段不画空条形图
    ops = (SRC / "views/Operations.vue").read_text(encoding="utf-8")
    assert ops.count('text="未知（暂无真实数据）"') <= 3
    assert "暂无阅读量、留存、收益趋势数据" in ops
