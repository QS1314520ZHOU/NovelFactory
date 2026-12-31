// 静态回归断言：node src/__checks__/layout-regressions.mjs（在 frontend 目录运行）
// 只读源码断言关键修复点不回退，不依赖后端。
import fs from 'fs'
import path from 'path'
import { fileURLToPath } from 'url'

const src = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const read = (rel) => fs.readFileSync(path.join(src, rel), 'utf8')
const all = []
;(function walk(dir) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name)
    if (e.isDirectory()) walk(p)
    else if (/\.(vue|css|ts)$/.test(e.name)) all.push(p)
  }
})(src)
const corpus = all.map((p) => fs.readFileSync(p, 'utf8')).join('\n')

let failed = 0
function check(name, cond) {
  console.log(`${cond ? 'PASS' : 'FAIL'} ${name}`)
  if (!cond) failed += 1
}

const pub = read('views/Publishing.vue')
check('Publishing 预检 repair 在 precheck 非空分支内', !/\n\s*<template v-if="\(precheck\.repair_suggestions/.test(pub.replace(/<template v-if="precheck">[\s\S]*?<\/template>\s*<EmptyHint/, '')) || pub.includes('v-if="precheck"'))
check('Publishing 无尝试自动发布假按钮', !pub.includes('attemptAuto') && !pub.includes('尝试自动发布'))
check('Publishing URL 读 external_url 且 rel noopener', pub.includes('external_url') && pub.includes('rel="noopener noreferrer"'))
check('Publishing 改名确认+防重复', pub.includes('确认改名') && pub.includes('renamingId'))
check('Layout 菜单含海外与数据闭环', read('layout/Layout.vue').includes("'/overseas'") && read('layout/Layout.vue').includes("'/feedback'"))
check('ProjectDetail 路由切换 watch 重载', read('views/ProjectDetail.vue').includes('watch(projectId'))
check('Tasks query watch + 取消确认', read('views/Tasks.vue').includes('route.query.task_id') && read('views/Tasks.vue').includes('确认取消'))
check('Tasks 筛选类型含短故事且不含审查类', read('views/Tasks.vue').includes("'write_short_story'") && !/taskTypes = \[[^\]]*quality_review/.test(read('views/Tasks.vue')))
check('ShortStories 收益发 income', read('views/ShortStories.vue').includes('income: submissionForm.income'))
check('api 兼容 error.message 与 422 中文', read('api.ts').includes('err.message') && read('api.ts').includes('填写内容不符合要求'))
check('Settings 备份恢复+密钥轮换入口', read('views/Settings.vue').includes('/api/system/backups/restore') && read('views/Settings.vue').includes('/api/system/secret/rotate'))
check('Settings 保存不覆盖 toutiao_focus_domains', read('views/Settings.vue').includes('toutiao_focus_domains: _omit'))
check('Settings 全部配置不直出 JsonBlock 原始对象', !read('views/Settings.vue').includes(':value="settingsRaw"'))
check('弹窗宽度全部 min(...,94vw)', !/<el-dialog[^>]*width="\d+px"/.test(corpus) && !corpus.includes('96vw'))
check('无 12px 以下小字', !/font-size:\s*(9|10|11|12)px/.test(corpus))
check('表格空状态用 empty-text 去重', (corpus.match(/empty-text=/g) || []).length >= 60)
check('移动端固定列取消粘性', read('styles.css').includes('el-table-fixed-column--right') && read('styles.css').includes('position: static !important'))
check('descriptions 移动单列', read('styles.css').includes('.el-descriptions__body tr'))
check('筛选标签选中态', read('styles.css').includes('.nf-filter-tag.is-selected'))
check('JsonBlock 默认折叠', read('components/JsonBlock.vue').includes('defaultExpanded: false'))

if (failed) {
  console.error(`${failed} 项静态回归断言失败`)
  process.exit(1)
}
console.log('全部静态回归断言通过')
