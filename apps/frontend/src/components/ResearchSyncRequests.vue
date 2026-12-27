<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from "vue";
import { progressText, stopResearchSync, listResearchSyncRequests, listResearchSyncControls, updateResearchSyncControl,
  type ResearchSyncControl, type ResearchSyncRequest } from "@/api/dataCenter";
import { fundEventLabel, seriesLabel } from "@/researchPreparation";

const props = withDefaults(defineProps<{ view?: "personal" | "operations" }>(), { view: "personal" });
const requests = ref<ResearchSyncRequest[]>([]);
const controls = ref<ResearchSyncControl[]>([]);
const selected = ref<ResearchSyncControl | null>(null);
const reason = ref("");
const paused = ref(false);
const maximum = ref<number | undefined>();
const editing = ref(false);
const stopTarget = ref<ResearchSyncRequest | null>(null);
const stopReason = ref("");
const stopError = ref("");
const confirmingStop = ref(false);
const saving = ref(false);
const busy = ref(false);
const error = ref("");
const states: Record<string, string> = {
  stopping: "正在停止", stopped: "已停止", queued: "已排队", running: "同步中", syncing: "准备中", waiting_for_sessions: "等待交易日数据",
  ready: "数据已就绪", completed: "同步已完成", partial: "部分就绪", failed: "失败", cancelled: "已停止",
  waiting: "等待数据", dispatching: "正在启动续研", bound: "正在续研", succeeded: "续研已完成",
};
const activeStates = new Set(["stopping", "queued", "running", "syncing", "waiting_for_sessions", "waiting", "dispatching", "bound"]);
let timer: number | undefined;

function label(status?: string | null) {
  return status ? states[status] ?? status : "—";
}

function scopeLabel(row: ResearchSyncRequest) {
  if (row.capability_id === "market_series") return [...row.symbols, ...(row.fields ?? []).map(seriesLabel)].join(" · ");
  if (row.capability_id === "cn_macro_release_research") return "内置宏观历史样本";
  if (row.capability_id === "sw2021_comparison") return "申万一级与宽基对照";
  if (row.capability_id === "sw2021_breadth") {
    return ["申万一级历史成分与广度", row.industry_code].filter(Boolean).join(" · ");
  }
  const event = fundEventLabel(row.capability_id);
  return [event, row.symbols.join("、")].filter(Boolean).join(" · ") || "—";
}

function editControl(row: ResearchSyncControl) {
  selected.value = row;
  reason.value = "";
  paused.value = row.paused;
  maximum.value = row.max_active ?? undefined;
  editing.value = true;
}

async function saveControl() {
  const original = selected.value;
  if (!original || !reason.value.trim() || saving.value) return;
  saving.value = true;
  try {
    await updateResearchSyncControl(original.capability_id, {
      paused: paused.value, max_active: maximum.value ?? null, revision: original.revision, reason: reason.value.trim(),
    });
    editing.value = false;
    await refresh();
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : "接单设置更新失败";
  } finally {
    saving.value = false;
  }
}

function confirmStop(row: ResearchSyncRequest) {
  stopTarget.value = row;
  stopReason.value = "";
  stopError.value = "";
  confirmingStop.value = true;
}

async function submitStop() {
  const target = stopTarget.value;
  if (!target?.sync_id || !target.stop_attempt || !stopReason.value.trim() || saving.value) return;
  saving.value = true;
  try {
    await stopResearchSync(target.sync_id, target.stop_attempt, stopReason.value.trim());
    confirmingStop.value = false;
    await refresh();
  } catch (cause) {
    stopError.value = cause instanceof Error ? cause.message : "停止请求提交失败";
  } finally {
    saving.value = false;
  }
}

async function refresh() {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  try {
    const [tasks, policy] = await Promise.all([
      listResearchSyncRequests(props.view),
      props.view === "operations" ? listResearchSyncControls() : Promise.resolve(null),
    ]);
    requests.value = tasks.requests;
    if (policy) controls.value = policy.controls;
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
    <el-collapse v-if="view === 'operations'">
      <el-collapse-item title="能力接单与容量" name="controls">
        <el-table :data="controls" row-key="capability_id">
          <el-table-column prop="label" label="能力" min-width="180" />
          <el-table-column label="接单" width="90">
            <template #default="{ row }">{{ row.paused ? "暂停" : "开放" }}</template>
          </el-table-column>
          <el-table-column label="活动任务 / 上限" min-width="140">
            <template #default="{ row }">{{ row.active }} / {{ row.max_active ?? "默认" }}</template>
          </el-table-column>
          <el-table-column label="最近变更" min-width="230">
            <template #default="{ row }">
              <template v-if="row.last_change">
                {{ row.last_change.actor }} · {{ row.last_change.reason }}
                <small>{{ row.last_change.changed_at }}</small>
              </template>
              <span v-else>—</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="95">
            <template #default="{ row }"><el-button link type="primary" @click="editControl(row)">编辑</el-button></template>
          </el-table-column>
        </el-table>
      </el-collapse-item>
    </el-collapse>
    <el-dialog v-model="editing" title="编辑接单与容量" width="min(480px, 95vw)">
      <p>{{ selected?.label }}</p>
      <el-form label-position="top">
        <el-form-item label="接单状态"><el-switch v-model="paused" active-text="暂停" inactive-text="开放" /></el-form-item>
        <el-form-item label="共享活动任务上限">
          <el-input-number v-model="maximum" :min="1" :max="1000" :precision="0" />
          <el-button link @click="maximum = undefined">使用默认</el-button>
        </el-form-item>
        <el-form-item label="变更原因"><el-input v-model="reason" maxlength="240" /></el-form-item>
      </el-form>
      <p v-if="error" role="alert">{{ error }}</p>
      <template #footer>
        <el-button @click="editing = false">取消</el-button>
        <el-button type="primary" :loading="saving" :disabled="!reason.trim()" @click="saveControl">保存</el-button>
      </template>
    </el-dialog>
    <el-dialog v-model="confirmingStop" title="停止共享同步" width="min(460px, 94vw)" :close-on-click-modal="false">
      <p v-if="stopTarget">{{ scopeLabel(stopTarget) }} · {{ stopTarget.start_date }} 至 {{ stopTarget.end_date }}</p>
      <p>所有等待此任务的用户都将停止自动续研。正在执行的读写步骤会先完成。</p>
      <el-input v-model="stopReason" type="textarea" maxlength="240" aria-label="停止原因" placeholder="填写停止原因" />
      <el-alert v-if="stopError" type="error" :title="stopError" />
      <template #footer>
        <el-button :disabled="saving" @click="confirmingStop = false">取消</el-button>
        <el-button type="danger" :loading="saving" :disabled="!stopReason.trim()" @click="submitStop">确认停止</el-button>
      </template>
    </el-dialog>
    <el-table v-loading="busy && !requests.length" :data="requests" row-key="request_id" empty-text="暂无会话补数请求">
      <el-table-column label="范围" min-width="220">
        <template #default="{ row }">
          <div>{{ scopeLabel(row) }}</div>
          <small v-if="row.start_date && row.end_date">
            {{ row.capability_id === "cn_macro_release_research" ? "样本期末日范围 " : "" }}{{ row.start_date }} 至 {{ row.end_date }}
          </small>
          <div v-if="row.as_of_date"><small>日终截止 {{ row.as_of_date }}</small></div>
        </template>
      </el-table-column>
      <el-table-column label="数据准备" min-width="110">
        <template #default="{ row }">{{ row.paused ? "已暂停" : row.status === "cancelled" ? (row.stop_audit ? "运维已停止" : "已取消") : label(row.status) }}
          <div v-if="row.progress"><small>{{ progressText(row.progress) }}</small></div></template>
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
          <template #default="{ row }">
            {{ label(row.sync_status) }}
            <el-button v-if="row.stop_attempt" link type="danger" @click="confirmStop(row)">停止共享同步</el-button>
            <div v-if="row.stop_audit">
              <small>{{ row.stop_audit.actor }} · {{ row.stop_audit.reason }} · {{ new Date(row.stop_audit.requested_at).toLocaleString() }}</small>
            </div>
          </template>
        </el-table-column>
      </template>
    </el-table>
  </el-card>
</template>

<style scoped>
.request-heading { display: flex; align-items: center; justify-content: space-between; gap: 1rem; }
</style>
