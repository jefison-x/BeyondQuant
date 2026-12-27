<script setup lang="ts">
import { computed, defineAsyncComponent } from "vue";
import { RouterView, useRoute } from "vue-router";
import { useAuthStore } from "@/stores/auth";

const auth = useAuthStore();
const route = useRoute();
const ModelSetup = defineAsyncComponent(() => import("./views/ModelsView.vue"));
const scope = computed(() => auth.user && JSON.stringify([auth.user.subject, auth.user.workspace.workspace_id]));
</script>

<template>
  <RouterView />
  <ModelSetup v-if="scope && route.name === 'agent' && auth.modelSetupChecked !== scope"
    :key="scope" automatic />
</template>
