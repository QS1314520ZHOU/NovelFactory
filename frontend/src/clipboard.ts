import { h } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'

/**
 * 统一复制工具。
 *
 * 局域网 http 访问时页面不是安全上下文，移动端（尤其 iOS Safari）
 * 的 navigator.clipboard 往往不存在或直接拒绝，旧代码因此只会报
 * “复制失败”。这里依次降级：
 *   1. navigator.clipboard.writeText（安全上下文优先）
 *   2. 临时 textarea + execCommand('copy')（含 iOS 选区兼容）
 *   3. 弹出可长按全选复制的文本框兜底，绝不只报错
 *
 * 返回 true 表示已自动复制成功；false 表示已弹出手动复制框（或无内容）。
 */
export async function copyText(text: unknown, successMessage = '已复制'): Promise<boolean> {
  const value = String(text ?? '')
  if (!value) {
    ElMessage.warning('暂无可复制内容')
    return false
  }

  if (await copyWithClipboardApi(value) || copyWithExecCommand(value)) {
    ElMessage.success(successMessage)
    return true
  }

  await showManualCopyDialog(value)
  return false
}

async function copyWithClipboardApi(value: string): Promise<boolean> {
  try {
    if (!window.isSecureContext || !navigator.clipboard?.writeText) return false
    await navigator.clipboard.writeText(value)
    return true
  } catch {
    return false
  }
}

function copyWithExecCommand(value: string): boolean {
  const active = document.activeElement as HTMLElement | null
  const selection = window.getSelection()
  const ranges: Range[] = []
  if (selection) {
    for (let i = 0; i < selection.rangeCount; i += 1) ranges.push(selection.getRangeAt(i).cloneRange())
  }
  const scrollX = window.scrollX
  const scrollY = window.scrollY

  const ta = document.createElement('textarea')
  ta.value = value
  ta.readOnly = true
  ta.setAttribute('readonly', 'readonly')
  ta.setAttribute('aria-hidden', 'true')
  // iOS 对完全隐藏/字号过小的 textarea 选区支持差：保持在视口内、
  // 近乎透明、16px 防自动缩放，再显式 setSelectionRange 全选。
  ta.style.position = 'fixed'
  ta.style.top = '0'
  ta.style.left = '0'
  ta.style.width = '2em'
  ta.style.height = '2em'
  ta.style.padding = '0'
  ta.style.border = 'none'
  ta.style.outline = 'none'
  ta.style.boxShadow = 'none'
  ta.style.background = 'transparent'
  ta.style.opacity = '0.01'
  ta.style.fontSize = '16px'
  ta.style.zIndex = '-1'

  try {
    document.body.appendChild(ta)
    ta.focus({ preventScroll: true })
    ta.select()
    ta.setSelectionRange(0, value.length)
    return document.execCommand('copy')
  } catch {
    return false
  } finally {
    ta.remove()
    if (selection) {
      selection.removeAllRanges()
      ranges.forEach((range) => selection.addRange(range))
    }
    if (active && typeof active.focus === 'function') {
      try {
        active.focus({ preventScroll: true })
      } catch {
        /* 原焦点元素可能已被卸载，忽略 */
      }
    }
    window.scrollTo(scrollX, scrollY)
  }
}

async function showManualCopyDialog(value: string): Promise<void> {
  const selectAll = (event: Event) => {
    const el = event.target as HTMLTextAreaElement
    el.focus({ preventScroll: true })
    el.select()
    el.setSelectionRange(0, el.value.length)
  }
  try {
    await ElMessageBox.alert(
      h('div', { class: 'nf-manual-copy' }, [
        h('p', '自动复制没成功。点一下文本框全选，或长按选择“全选”后复制。'),
        h('textarea', {
          value,
          readonly: true,
          rows: 10,
          class: 'nf-manual-copy-text',
          onFocus: selectAll,
          onClick: selectAll,
        }),
      ]),
      '手动复制',
      {
        confirmButtonText: '关闭',
        customClass: 'nf-copy-dialog',
        closeOnClickModal: true,
      },
    )
  } catch {
    /* 用户关闭弹窗即可 */
  }
}
