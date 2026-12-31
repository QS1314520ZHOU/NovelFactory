<template>
  <div class="nf-pager">
    <el-pagination
      v-model:current-page="page"
      v-model:page-size="pageSize"
      :total="total"
      :page-sizes="pageSizes"
      :layout="layout" :pager-count="pagerCount"
      background
      @current-change="emitChange"
      @size-change="emitChange"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

const props = withDefaults(
  defineProps<{
    page: number
    pageSize: number
    total: number
    pageSizes?: number[]
  }>(),
  { pageSizes: () => [10, 12, 15, 20, 25, 50, 100] },
)

const emit = defineEmits<{
  (e: 'update:page', v: number): void
  (e: 'update:pageSize', v: number): void
  (e: 'change'): void
}>()

const page = computed({
  get: () => props.page,
  set: (v: number) => emit('update:page', v),
})
const pageSize = computed({
  get: () => props.pageSize,
  set: (v: number) => emit('update:pageSize', v),
})

const isMobile = ref(typeof window !== 'undefined' && window.innerWidth <= 768)
function onResize() { isMobile.value = window.innerWidth <= 768 }
onMounted(() => window.addEventListener('resize', onResize))
onBeforeUnmount(() => window.removeEventListener('resize', onResize))
const layout = computed(() =>
  isMobile.value ? 'prev, pager, next' : 'total, sizes, prev, pager, next, jumper')
const pagerCount = computed(() => (isMobile.value ? 5 : 7))

function emitChange() {
  emit('change')
}
</script>
