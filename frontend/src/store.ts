import { reactive } from 'vue'
import { get } from './api'

export interface ProjectItem {
  _id: string
  name: string
  genre?: string
  status?: string
  description?: string
  target_chapters?: number
  cost_limit?: number
  created_at?: string
  updated_at?: string
  stats?: { chapters: number; archived_chapters: number; active_tasks: number; cost: number }
  [k: string]: any
}

const STORAGE_KEY = 'nf_current_project_id'

const store = reactive({
  currentProjectId: (typeof localStorage !== 'undefined' && localStorage.getItem(STORAGE_KEY)) || '',
  projects: [] as ProjectItem[],
  projectsTotal: 0,
  projectsLoading: false,

  /** 刷新顶栏“当前项目”下拉的数据源 */
  async loadProjects() {
    store.projectsLoading = true
    try {
      // 分页取全，避免当前项目不在第一页时被误清
      const items: ProjectItem[] = []
      let page = 1
      let total = 0
      for (;;) {
        const data: any = await get('/api/projects', { page, page_size: 100 }, { silent: true })
        const batch: ProjectItem[] = data?.items || []
        total = data?.total ?? batch.length
        items.push(...batch)
        if (!batch.length || items.length >= total) break
        page += 1
      }
      store.projects = items
      store.projectsTotal = total
      if (store.currentProjectId && !store.projects.some((p) => p._id === store.currentProjectId)) {
        store.currentProjectId = ''
        localStorage.removeItem(STORAGE_KEY)
      }
      if (!store.currentProjectId && store.projects.length) {
        // 不自动强制选中，仅保留空值；由用户自行选择
      }
    } catch (e) {
      // 错误已由拦截器提示
    } finally {
      store.projectsLoading = false
    }
  },

  setCurrentProject(id: string) {
    store.currentProjectId = id || ''
    if (id) localStorage.setItem(STORAGE_KEY, id)
    else localStorage.removeItem(STORAGE_KEY)
  },
})

export default store
