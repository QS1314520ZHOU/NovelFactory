"""移动端复制降级静态回归。

背景：局域网 http 非安全上下文下 navigator.clipboard 不可用/被拒，
移动端点复制直接报错。前端无单测框架，用静态断言锁定统一
copyText 三级降级（剪贴板 API → execCommand → 手动复制弹窗），
且所有复制入口不得再直连 navigator.clipboard。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "frontend" / "src"


def _read(rel: str) -> str:
    return (SRC / rel).read_text(encoding="utf-8")


def test_copy_text_three_level_fallback():
    util = _read("clipboard.ts")
    # 1. 安全上下文才走剪贴板 API
    assert "window.isSecureContext" in util
    assert "navigator.clipboard?.writeText" in util
    # 2. execCommand 降级 + iOS 选区兼容
    assert "document.execCommand('copy')" in util
    assert "setSelectionRange(0, value.length)" in util
    assert "readOnly = true" in util
    assert "fontSize = '16px'" in util
    # 3. 手动复制弹窗兜底，不只报错
    assert "ElMessageBox.alert" in util
    assert "手动复制" in util
    assert "长按" in util
    assert "nf-manual-copy-text" in util
    # 中文人话提示
    assert "暂无可复制内容" in util


def test_all_copy_entries_use_unified_util():
    entries = [
        "components/JsonBlock.vue",
        "views/Market.vue",
        "views/Publishing.vue",
        "views/ProjectDetail.vue",
        "views/Chapters.vue",
        "views/ShortStories.vue",
    ]
    for rel in entries:
        text = _read(rel)
        assert "copyText" in text, f"{rel} 未走统一 copyText"
        assert "navigator.clipboard" not in text, f"{rel} 仍直连剪贴板"
        assert "execCommand" not in text, f"{rel} 仍有自写降级"
    # 全仓除工具本身外不得出现直连
    for path in SRC.rglob("*.vue"):
        assert "navigator.clipboard" not in path.read_text(encoding="utf-8"), path


def test_manual_copy_dialog_styles():
    css = _read("styles.css")
    assert ".nf-copy-dialog" in css
    assert ".nf-manual-copy-text" in css
    assert "user-select: text" in css
