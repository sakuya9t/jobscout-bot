<template>
  <span class="brand-lockup">
    <img class="brand-icon" :src="iconUrl" alt="" width="24" height="24" />
    <span>JobScout</span>
  </span>
</template>

<script setup lang="ts">
const iconUrl = `${import.meta.env.BASE_URL}icons/icon-48x48.png`;
</script>

<style scoped>
.brand-lockup {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: inherit;
  white-space: nowrap;
}
.brand-icon {
  width: var(--brand-icon-size, 24px);
  height: var(--brand-icon-size, 24px);
  flex: 0 0 auto;
  border-radius: 22%;
}
</style>
