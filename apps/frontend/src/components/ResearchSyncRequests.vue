<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from "vue";
import { listResearchSyncRequests, type ResearchSyncRequest } from "@/api/dataCenter";
import { fundEventLabel } from "@/researchPreparation";

const props = withDefaults(defineProps<{ view?: "personal" | "operations" }>(), { view: "personal" });
const requests = ref<ResearchSyncRequest[]>([]);
const busy = ref(false);
const error = ref("");
const states: Record<string, string> = {
  queued: "已排队", running: "同步中", syncing: "准备中", waiting_for_sessions: "等待交易日数据",
  ready: "数据已就绪", completed: "同步已完成", partial: "部分就绪", failed: "失败", cancelled: "已停止",
  waiting: "等待数据", dispatching: "正在启动续研", bound: "正在续研", succeeded: "续研已完成",
};
const activeStates = new Set(["queued", "running", "syncing", "waiting_for_sessions", "waiting", "dispatching", "bound"]);
let timer: number | undefined;

function label(status?: string | null) {
  return status ? states[status] ?? status : "—";
}

function scopeLabel(row: ResearchSyncRequest) {
  if (row.capability_id === "cn_macro_release_research") return "中国宏观官方历史发布";
  if (row.capability_id === "sw2021_comparison") return "申万一级与宽基对照";
  if (row.capability_id === "sw2021_breadth") {
    return ["申万一级历史成分与广度", row.industry_code].filter(Boolean).join(" · ");
  }
  const event = fundEventLabel(row.capability_id);
  return [event, row.symbols.join("、")].filter(Boolean).join(" · ") || "—";
}

async function refresh() {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  try {
    requests.value = (await listResearchSyncRequests(props.view)).requests;
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : "同步任务暂不可用";
  } finally {
    busy.value = false;
  }
}

onMounted(() => {
  void refresh();
  timer = window.setInterval(() => {
    if (!document.hidden && requests.value.some((row) =>
      [row.status, row.continuation_status, row.sync_status].some((state) => state && activeStates.has(state)))) {
      void refresh();
    }
  }, 5000);
});
onBeforeUnmount(() => window.clearInterval(timer));
</script>

<template>
  <el-card shadow="never">
    <template #header>
      <div class="request-heading">
        <strong>{{ view === "personal" ? "我的同步任务" : "会话补数请求" }}</strong>
        <el-button :loading="busy" @click="refresh">刷新</el-button>
      </div>
    </template>
    <el-alert v-if="error" :title="error" type="warning" :closable="false" show-icon />
    <el-table v-loading="busy && !requests.length" :data="requests" row-key="request_id" empty-text="暂无会话补数请求">
      <el-table-column label="范围" min-width="220">
        <template #default="{ row }">
          <div>{{ scopeLabel(row) }}</div>
          <small v-if="row.capability_id !== 'cn_macro_release_research'">{{ row.start_date }} 至 {{ row.end_date }}</small>
          <div v-if="row.as_of_date"><small>日终截止 {{ row.as_of_date }}</small></div>
        </template>
      </el-table-column>
      <el-table-column label="数据准备" min-width="110">
        <template #default="{ row }">{{ label(row.status) }}</template>
      </el-table-column>
      <template v-if="view === 'personal'">
        <el-table-column label="自动续研" min-width="110">
          <template #default="{ row }">{{ row.continuation_status ? label(row.continuation_status) : "未安排" }}</template>
        </el-table-column>
        <el-table-column label="原会话" min-width="110">
          <template #default="{ row }">
            <RouterLink v-if="row.conversation_id" :to="{ name: 'agent', query: { session: row.conversation_id } }">返回会话</RouterLink>
            <span v-else>会话不可用</span>
          </template>
        </el-table-column>
      </template>
      <template v-else>
        <el-table-column prop="requested_by" label="发起用户" min-width="110" />
        <el-table-column prop="sync_id" label="共享同步任务" min-width="170" show-overflow-tooltip />
        <el-table-column label="同步状态" min-width="110">
          <template #default="{ row }">{{ label(row.sync_status) }}</template>
        </el-table-column>
      </template>
    </el-table>
  </el-card>
</template>

<style scoped>
.request-heading { display: flex; align-items: center; justify-content: space-between; gap: 1rem; }
</style>
