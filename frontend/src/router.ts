import { createRouter, createWebHashHistory } from 'vue-router'
import type { RouteRecordRaw } from 'vue-router'

export interface MenuMeta {
  title: string
  icon: string
  inMenu?: boolean
}

const routes: RouteRecordRaw[] = [
  {
    path: '/',
    component: () => import('./layout/Layout.vue'),
    redirect: '/dashboard',
    children: [
      { path: 'dashboard', component: () => import('./views/Dashboard.vue'), meta: { title: '系统总览', icon: 'Odometer' } },
      { path: 'projects', component: () => import('./views/Projects.vue'), meta: { title: '项目列表', icon: 'FolderOpened' } },
      { path: 'projects/:id', component: () => import('./views/ProjectDetail.vue'), meta: { title: '项目详情', icon: 'Document' } },
      { path: 'overseas', component: () => import('./views/Overseas.vue'), meta: { title: '海外创作', icon: 'Promotion' } },
      { path: 'toutiao', component: () => import('./views/Toutiao.vue'), meta: { title: '头条创作', icon: 'TrendCharts' } },
      { path: 'market', component: () => import('./views/Market.vue'), meta: { title: '市场研究', icon: 'TrendCharts' } },
      { path: 'topics', component: () => import('./views/Topics.vue'), meta: { title: '题材选题', icon: 'Star' } },
      { path: 'bible', component: () => import('./views/Bible.vue'), meta: { title: '故事圣经', icon: 'Reading' } },
      { path: 'characters', component: () => import('./views/Characters.vue'), meta: { title: '人物', icon: 'User' } },
      { path: 'plot', component: () => import('./views/Plot.vue'), meta: { title: '剧情', icon: 'Share' } },
      { path: 'chapters', component: () => import('./views/Chapters.vue'), meta: { title: '章节', icon: 'Files' } },
      { path: 'short-stories', component: () => import('./views/ShortStories.vue'), meta: { title: '短故事', icon: 'Collection' } },
      { path: 'agents', component: () => import('./views/Agents.vue'), meta: { title: '智能体', icon: 'Cpu' } },
      { path: 'tasks', component: () => import('./views/Tasks.vue'), meta: { title: '任务中心', icon: 'Operation' } },
      { path: 'reviews', component: () => import('./views/Reviews.vue'), meta: { title: '质量审查', icon: 'Stamp' } },
      { path: 'originality', component: () => import('./views/Originality.vue'), meta: { title: '原创性审查', icon: 'MagicStick' } },
      { path: 'compliance', component: () => import('./views/Compliance.vue'), meta: { title: '合规审查', icon: 'ShieldChecked' } },
      { path: 'publishing', component: () => import('./views/Publishing.vue'), meta: { title: '发布管理', icon: 'Promotion' } },
      { path: 'operations', component: () => import('./views/Operations.vue'), meta: { title: '运营分析', icon: 'DataLine' } },
      { path: 'feedback', component: () => import('./views/Feedback.vue'), meta: { title: '数据闭环', icon: 'Refresh' } },
      { path: 'models', component: () => import('./views/Models.vue'), meta: { title: '模型管理', icon: 'Platform' } },
      { path: 'costs', component: () => import('./views/Costs.vue'), meta: { title: '成本管理', icon: 'Money' } },
      { path: 'settings', component: () => import('./views/Settings.vue'), meta: { title: '系统配置', icon: 'Setting' } },
      { path: 'logs', component: () => import('./views/Logs.vue'), meta: { title: '日志中心', icon: 'Notebook' } },
    ],
  },
  { path: '/:pathMatch(.*)*', redirect: '/dashboard' },
]

const router = createRouter({
  history: createWebHashHistory(),
  routes,
})

router.afterEach((to) => {
  const t = (to.meta as unknown as MenuMeta)?.title
  document.title = t ? `${t} · Novel Factory` : 'Novel Factory · 智能小说生产工厂'
})

export default router
