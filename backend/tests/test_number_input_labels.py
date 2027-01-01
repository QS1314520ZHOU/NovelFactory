"""数字输入框标签静态回归。

背景：润色费用上限框只有 placeholder，默认值 0 显示时 placeholder
被遮住，Qin 看不出框里 0 是什么意思。凡数字框必须有常驻中文
标签（表单 label / 表格列名 / 相邻文字），placeholder 不算标签。
前端无单测框架，用静态扫描锁定全仓。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "frontend" / "src"


def test_detemplate_cost_cap_label_and_zero_semantics():
    pub = (SRC / "views/Publishing.vue").read_text(encoding="utf-8")
    assert "费用上限（元，0=只受全局上限）" in pub
    assert "费用上限填 0 表示本次不另设上限" in pub
    assert "仍受全局上限约束，全局默认100元" in pub
    # 后端语义一致：cost_cap 0=不设金额上限，正数达到即停
    router = (ROOT / "backend/app/routers/publishing.py").read_text(encoding="utf-8")
    assert "0=本次不另设上限" in router
    det = (ROOT / "backend/app/detemplate.py").read_text(encoding="utf-8")
    assert "if cost_cap > 0 and" in det


def test_all_number_inputs_have_visible_label():
    offenders = []
    for path in sorted(SRC.rglob("*.vue")):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"<el-input-number\b[^>]*>", text, re.S):
            window = text[max(0, m.start() - 400):m.start()]
            labelled = (
                'label="' in window                      # el-form-item / 表格列名
                or "aria-label" in m.group()
                or bool(re.search(r"<span[^>]*>[^<]{2,}</span>\s*$",
                                  window.strip()[-160:]))
            )
            if not labelled:
                line = text[:m.start()].count("\n") + 1
                offenders.append(f"{path.relative_to(SRC)}:{line}")
    assert offenders == [], f"无常驻标签的数字框: {offenders}"
