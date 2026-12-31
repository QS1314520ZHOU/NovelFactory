<template>
  <div class="nf-json-wrap">
    <div class="nf-json-head">
      <el-button size="small" text type="primary" @click="expanded = !expanded">
        {{ expanded ? '收起详情' : (title || '展开详情') }}
      </el-button>
      <el-button v-if="expanded" size="small" text type="primary" @click="copy">
        {{ copied ? '已复制' : '复制' }}
      </el-button>
    </div>
    <pre v-if="expanded" class="nf-json">{{ text }}</pre>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { copyText } from '../clipboard'

const props = withDefaults(defineProps<{ value: any; title?: string; defaultExpanded?: boolean }>(), {
  title: '',
  defaultExpanded: false,
})

const expanded = ref(props.defaultExpanded)
const text = computed(() => {
  try {
    return JSON.stringify(props.value ?? null, null, 2)
  } catch (e) {
    return String(props.value)
  }
})

const copied = ref(false)
async function copy() {
  if (await copyText(text.value, '已复制到剪贴板')) {
    copied.value = true
    setTimeout(() => (copied.value = false), 1500)
  }
}
</script>

<style scoped>
.nf-json-head {
  display: flex;
  align-items: center;
  gap: 4px;
  min-height: 32px;
}
</style>
