<script setup lang="ts">
import { computed, ref } from "vue";
import { getKeyHistory, type KeyHistoryEvent } from "@/api/settings";
import ListFilterPagination from "@/components/ui/ListFilterPagination.vue";
import { useFilteredPagination } from "@/composables/useFilteredPagination";

const actions: Record<string, string> = {
  created: "创建", updated: "更新", secret_replaced: "替换密钥", enabled: "启用",
  disabled: "停用", revoked: "撤销", revoked_noop: "确认已撤销", rewrapped: "重新加密",
  disable_profile: "停用档案", enable_profile: "启用档案",
};
const purposes: Record<string, string> = {
  model_api_key: "模型 API", web_search_api_key: "搜索服务", tushare_token: "Tushare",
};
const events = ref<KeyHistoryEvent[]>([]);
const loading = ref(false);
const failed = ref(false);
function localTime(value: string | null) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString("zh-CN", { hour12: false });
}

const rows = computed(() => events.value.map(event => ({
  action: actions[event.action ?? ""] ?? event.action ?? "—",
  purpose: purposes[event.purpose ?? ""] ?? event.purpose ?? "—",
  id: event.credential_id ?? "—",
  time: localTime(event.created_at),
})));
const { query, page, pageSize, total, pageItems } = useFilteredPagination(
  rows, row => Object.values(row).join(" "), 15,
);

async function load() {
  if (loading.value) return;
  loading.value = true;
  failed.value = false;
  try {
    events.value = (await getKeyHistory()).events;
  } catch {
    failed.value = true;
  } finally {
    loading.value = false;
  }
}
</script>

<template>
  <el-card shadow="never" class="key-history">
    <details @toggle="($event.target as HTMLDetailsElement).open && load()">
      <summary>密钥操作记录</summary>
      <p>仅显示当前账户最近 50 条操作，不含密钥内容。</p>
      <div v-if="loading" role="status">正在加载记录…</div>
      <div v-else-if="failed" role="alert">
        加载密钥操作记录失败。<el-button link type="primary" @click="load">重试</el-button>
      </div>
      <div v-else-if="!rows.length">暂无密钥操作记录</div>
      <ListFilterPagination v-else v-model:query="query" v-model:page="page"
        :page-size="pageSize" :total="total" placeholder="筛选操作、用途、密钥编号或时间" label="密钥操作记录分页">
        <el-table :data="pageItems" size="small" empty-text="没有匹配的操作记录">
          <el-table-column prop="action" label="操作" width="110" />
          <el-table-column prop="purpose" label="用途" width="110" />
          <el-table-column prop="id" label="密钥编号" min-width="180" show-overflow-tooltip />
          <el-table-column prop="time" label="时间（本地）" min-width="180" />
        </el-table>
      </ListFilterPagination>
    </details>
  </el-card>
</template>

<style scoped>
.key-history { min-width: 0; }
summary { cursor: pointer; font-size: 16px; font-weight: 700; }
p { color: var(--byq-text-muted); font-size: 13px; }
@media (max-width: 560px) {
  .key-history :deep(.filtered-list__toolbar > .el-input) { flex: 0 0 auto; }
}
</style>
