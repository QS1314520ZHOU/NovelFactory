<template>
  <nav class="nf-anchor-nav" aria-label="本页导航">
    <button
      v-for="item in items"
      :key="item.id"
      type="button"
      class="nf-anchor-btn"
      @click="jump(item.id)"
    >
      {{ item.label }}
    </button>
  </nav>
</template>

<script setup lang="ts">
defineProps<{ items: { id: string; label: string }[] }>()

function jump(id: string) {
  document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}
</script>
