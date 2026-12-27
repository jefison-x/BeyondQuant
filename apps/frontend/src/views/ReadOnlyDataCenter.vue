<script setup lang="ts">
import { useRoute } from "vue-router";
import FundCatalogue from "@/components/FundCatalogue.vue";
import MacroDatabase from "@/components/MacroDatabase.vue";

const route = useRoute();
</script>

<template>
  <section aria-label="数据中心">
    <nav aria-label="数据目录" class="catalogue-links">
      <RouterLink :to="{ name: 'macro-data' }">宏观经济</RouterLink>
      <RouterLink :to="{ name: 'fund-catalogue' }">基金目录</RouterLink>
    </nav>
    <FundCatalogue v-if="route.name === 'fund-catalogue'" standalone />
    <MacroDatabase v-else />
  </section>
</template>

<style scoped>
.catalogue-links { display: flex; gap: 1.5rem; margin-bottom: 1rem; }
.catalogue-links a { color: inherit; text-decoration: none; padding: .5rem 0; }
.catalogue-links .router-link-active { color: var(--el-color-primary); border-bottom: 2px solid; }
</style>
