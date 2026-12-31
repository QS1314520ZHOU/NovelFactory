<template>
  <div class="nf-empty-compact">{{ text }}</div>
</template>

<script setup lang="ts">
withDefaults(defineProps<{ text?: string; imageSize?: number }>(), {
  text: '暂无数据',
  imageSize: 0,
})
</script>

<style scoped>
.nf-empty-compact {
  padding: 14px 16px;
  border: 1px dashed var(--nf-border, #e4e9f2);
  border-radius: 8px;
  color: #8a93a6;
  font-size: 13px;
  line-height: 1.6;
  text-align: center;
  overflow-wrap: anywhere;
}
</style>
