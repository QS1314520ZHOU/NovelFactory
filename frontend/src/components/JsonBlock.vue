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
import { copyText } from '../clipboard'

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
  if (await copyText(text.value, '已复制到剪贴板')) {
    copied.value = true
    setTimeout(() => (copied.value = false), 1500)
  }
}
</script>
