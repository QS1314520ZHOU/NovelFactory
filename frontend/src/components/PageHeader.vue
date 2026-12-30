<template>
  <div class="nf-page-header">
    <div>
      <div class="nf-page-title">{{ title }}</div>
      <div v-if="description" class="nf-page-desc">{{ description }}</div>
    </div>
    <div style="display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end">
      <slot name="actions" />
    </div>
  </div>
</template>

<script setup lang="ts">
defineProps<{ title: string; description?: string }>()
</script>
