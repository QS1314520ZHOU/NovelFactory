"""段落丢失修复回归测试。

背景：第1章复制进番茄作家后台段落全没了——模型单换行分段时
发布包原样导出、页面无复制按钮，粘贴被合并成大段。
"""
from __future__ import annotations

from app.checks import quality_heuristics
from app.utils import format_publish_text, normalize_paragraphs


def test_single_newline_becomes_blank_line():
    assert normalize_paragraphs("第一段。\n第二段。\n第三段。") == "第一段。\n\n第二段。\n\n第三段。"


def test_existing_blank_lines_not_duplicated():
    text = "第一段。\n\n第二段。\n\n\n\n第三段。"
    assert normalize_paragraphs(text) == "第一段。\n\n第二段。\n\n第三段。"


def test_crlf_and_whitespace_trimmed():
    assert normalize_paragraphs("  第一段。 \r\n\r\n 第二段。\r第三段。 ") == \
        "第一段。\n\n第二段。\n\n第三段。"


def test_normalize_only_whitespace_content_unchanged():
    text = "“下班了。”林知遥站起身。\n他走到门口。"
    out = normalize_paragraphs(text)
    assert out.replace("\n\n", "\n") == text


def test_publish_text_title_and_paragraphs():
    out = format_publish_text("外门账房的第一笔账", "第一段。\n第二段。", 1)
    assert out == "第1章 外门账房的第一笔账\n\n第一段。\n\n第二段。\n"


def _para(i: int, n: int) -> str:
    head = f"第{i}段林知遥推开账房的门，"
    return head + "字" * max(0, n - len(head)) + "。"


def test_huge_paragraph_major():
    text = "\n\n".join([_para(1, 900)] + [_para(i, 120) for i in range(2, 20)])
    h = quality_heuristics(text, word_count_min=100, word_count_max=0)
    struct = [i for i in h["issues"] if i["type"] == "章节结构"]
    assert struct and struct[0]["severity"] == "major"


def test_avg_paragraph_too_long_major():
    # 截图形态：全章只有几个大段，平均段长远超 300
    text = "\n\n".join(_para(i, 700) for i in range(1, 10))
    h = quality_heuristics(text, word_count_min=2000, word_count_max=0)
    struct = [i for i in h["issues"] if i["type"] == "章节结构"]
    assert struct and struct[0]["severity"] == "major"


def test_normal_paragraphs_no_false_positive():
    text = "\n\n".join(_para(i, 120) for i in range(1, 30))
    h = quality_heuristics(text, word_count_min=100, word_count_max=0)
    assert not [i for i in h["issues"] if i["type"] == "章节结构"]


def test_single_longish_paragraph_minor_only():
    text = "\n\n".join([_para(1, 600)] + [_para(i, 120) for i in range(2, 30)])
    h = quality_heuristics(text, word_count_min=100, word_count_max=0)
    struct = [i for i in h["issues"] if i["type"] == "章节结构"]
    assert struct and struct[0]["severity"] == "minor"
