<template>
  <div style="position: relative">
    <el-button
      size="small"
      text
      type="primary"
      style="position: absolute; right: 6px; top: 6px; z-index: 2"
      @click="copy"
    >
      {{ copied ? '已复制' : '复制' }}
    </el-button>
    <pre class="nf-json">{{ text }}</pre>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'

const props = defineProps<{ value: any }>()

const text = computed(() => {
  try {
    return JSON.stringify(props.value ?? null, null, 2)
  } catch (e) {
    return String(props.value)
  }
})

const copied = ref(false)
async function copy() {
  try {
    await navigator.clipboard.writeText(text.value)
    copied.value = true
    ElMessage.success('已复制到剪贴板')
    setTimeout(() => (copied.value = false), 1500)
  } catch (e) {
    ElMessage.warning('复制失败，请手动选择文本')
  }
}
</script>
