<template>
  <div class="nf-layout">
    <div v-if="drawerOpen" class="nf-drawer-mask" @click="drawerOpen = false" />
    <aside class="nf-sidebar" :class="{ open: drawerOpen }">
      <div class="nf-brand">
        <div class="nf-brand-title">Novel Factory</div>
        <div class="nf-brand-sub">智能小说生产工厂</div>
      </div>
      <el-menu
        :default-active="activeMenu"
        background-color="transparent"
        text-color="#a9b1c3"
        active-text-color="#ffffff"
        @select="onSelect"
      >
        <el-menu-item-group v-for="g in menuGroups" :key="g.title" :title="g.title">
          <el-menu-item v-for="m in g.items" :key="m.path" :index="m.path" :title="m.title">
            <el-icon><component :is="m.icon" /></el-icon>
            <span>{{ m.title }}</span>
          </el-menu-item>
        </el-menu-item-group>
      </el-menu>
    </aside>

    <div class="nf-main">
      <header class="nf-topbar">
        <el-button class="nf-hamburger" text aria-label="打开菜单" @click="drawerOpen = true">
          <el-icon :size="22"><Menu /></el-icon>
        </el-button>
        <span class="nf-topbar-title">{{ currentTitle }}</span>
        <button
          type="button"
          class="nf-health"
          :class="healthCls"
          :title="`${healthText}（点击重新检查）`"
          :aria-label="`${healthText}，点击重新检查`"
          @click="loadHealth"
        >
          <span class="dot" />
          <span class="nf-health-text">{{ healthText }}</span>
        </button>
        <span class="spacer" />
        <el-select
          :model-value="store.currentProjectId"
          placeholder="全局当前项目（可不选）"
          clearable
          filterable
          class="nf-project-select"
          :loading="store.projectsLoading"
          @update:model-value="onProjectChange"
        >
          <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id">
            <span>{{ p.name }}</span>
            <span class="text-muted" style="float: right">{{ labelOf(STATUS_LABELS, p.status) }}</span>
          </el-option>
        </el-select>
        <el-button size="small" @click="refreshAll">刷新</el-button>
      </header>

      <main class="nf-content">
        <router-view />
      </main>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import store from '../store'
import { get } from '../api'
import { labelOf, STATUS_LABELS } from '../labels'

const route = useRoute()
const router = useRouter()
const drawerOpen = ref(false)
watch(() => route.path, () => { drawerOpen.value = false })
function onResize() { if (window.innerWidth > 768) drawerOpen.value = false }

const menuGroups = [
  {
    title: '总览与项目',
    items: [
      { path: '/dashboard', title: '系统总览', icon: 'Odometer' },
      { path: '/projects', title: '项目列表', icon: 'FolderOpened' },
      { path: '/project-detail', title: '项目详情', icon: 'Document' },
    ],
  },
  {
    title: '选题与创作',
    items: [
      { path: '/market', title: '市场研究', icon: 'TrendCharts' },
      { path: '/topics', title: '题材选题', icon: 'Star' },
      { path: '/bible', title: '故事圣经', icon: 'Reading' },
      { path: '/characters', title: '人物', icon: 'User' },
      { path: '/plot', title: '剧情', icon: 'Share' },
      { path: '/chapters', title: '章节', icon: 'Files' },
      { path: '/short-stories', title: '短故事', icon: 'Collection' },
      { path: '/toutiao', title: '头条创作', icon: 'TrendCharts' },
      { path: '/overseas', title: '海外创作', icon: 'Promotion' },
    ],
  },
  {
    title: '生产与审查',
    items: [
      { path: '/agents', title: '智能体', icon: 'Cpu' },
      { path: '/tasks', title: '任务中心', icon: 'Operation' },
      { path: '/reviews', title: '质量审查', icon: 'Stamp' },
      { path: '/originality', title: '原创性审查', icon: 'MagicStick' },
      { path: '/compliance', title: '合规审查', icon: 'ShieldChecked' },
    ],
  },
  {
    title: '发布与运营',
    items: [
      { path: '/publishing', title: '发布管理', icon: 'Promotion' },
      { path: '/operations', title: '运营分析', icon: 'DataLine' },
      { path: '/feedback', title: '数据闭环', icon: 'Refresh' },
    ],
  },
  {
    title: '系统',
    items: [
      { path: '/models', title: '模型管理', icon: 'Platform' },
      { path: '/costs', title: '成本管理', icon: 'Money' },
      { path: '/settings', title: '系统配置', icon: 'Setting' },
      { path: '/logs', title: '日志中心', icon: 'Notebook' },
    ],
  },
]
const menus = menuGroups.flatMap((g) => g.items)

const activeMenu = computed(() => {
  if (route.path.startsWith('/projects/')) return '/project-detail'
  return route.path
})

const currentTitle = computed(() => {
  if (route.path.startsWith('/projects/')) return '项目详情'
  const metaTitle = (route.meta as any)?.title
  if (metaTitle) return String(metaTitle)
  const m = menus.find((x) => x.path === route.path)
  return m ? m.title : '小说生产工厂'
})

function onSelect(index: string) {
  drawerOpen.value = false
  if (index === '/project-detail') {
    if (!store.currentProjectId) {
      ElMessage.warning('请先在顶栏选择一个项目')
      return
    }
    router.push(`/projects/${store.currentProjectId}`)
    return
  }
  router.push(index)
}

function onProjectChange(id: string) {
  store.setCurrentProject(id || '')
  // 在项目详情页切换顶栏项目时，同步跳到新项目详情（页面内 watch 负责重载）
  if (id && route.path.startsWith('/projects/') && route.path !== `/projects/${id}`) {
    router.push(`/projects/${id}`)
  }
}

const health = ref<any>(null)
const healthText = computed(() => {
  if (!health.value) return '后端状态未知'
  const db = health.value.db?.ok ? '数据库正常' : '数据库异常'
  const worker = health.value.worker?.running ? '后台任务运行中' : '后台任务未运行'
  return `后端 ${labelOf(STATUS_LABELS, health.value.status)} · ${db} · ${worker}`
})
const healthCls = computed(() => (health.value?.status === 'ok' ? 'ok' : 'bad'))

async function loadHealth() {
  try {
    health.value = await get('/api/health', undefined, { silent: true })
  } catch (e) {
    health.value = null
  }
}

async function refreshAll() {
  await Promise.all([store.loadProjects(), loadHealth()])
  router.go(0)
}

let healthTimer: ReturnType<typeof setInterval> | undefined
onMounted(() => {
  store.loadProjects()
  loadHealth()
  healthTimer = setInterval(loadHealth, 30000)
  window.addEventListener('resize', onResize)
})
onBeforeUnmount(() => {
  if (healthTimer) clearInterval(healthTimer)
  window.removeEventListener('resize', onResize)
})
</script>
