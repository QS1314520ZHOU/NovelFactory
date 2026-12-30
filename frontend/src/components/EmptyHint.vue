<template>
  <div class="nf-empty">
    <el-empty :description="text" :image-size="imageSize" />
  </div>
</template>

<script setup lang="ts">
withDefaults(defineProps<{ text?: string; imageSize?: number }>(), {
  text: '暂无数据',
  imageSize: 80,
})
</script>
