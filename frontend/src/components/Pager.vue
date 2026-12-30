<template>
  <div style="display: flex; justify-content: flex-end; margin-top: 12px">
    <el-pagination
      v-model:current-page="page"
      v-model:page-size="pageSize"
      :total="total"
      :page-sizes="pageSizes"
      layout="total, sizes, prev, pager, next, jumper"
      background
      @current-change="emitChange"
      @size-change="emitChange"
    />
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'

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

function emitChange() {
  emit('change')
}
</script>
