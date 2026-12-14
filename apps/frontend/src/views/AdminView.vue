<script setup lang="ts">
import { onMounted, ref } from "vue";
import { disableUser, listUsers, setResearchSyncGroups } from "@/api/admin";
import { useAuthStore } from "@/stores/auth";

const users = ref<Array<Record<string, unknown>>>([]);
const error = ref("");
const busy = ref(false);
const selected = ref<Record<string, unknown> | null>(null);
const currentGroups = ref<string[]>([]);
const nextGroups = ref<string[]>([]);
const reason = ref("");
const dialogOpen = ref(false);
const auth = useAuthStore();

function groupsFor(row: Record<string, unknown>): string[] {
  return Array.isArray(row.research_sync_groups) ? row.research_sync_groups
    : row.role === "admin" ? ["research", "operations"] : ["research"];
}

function editGroups(row: Record<string, unknown>) {
  selected.value = row;
  currentGroups.value = [...groupsFor(row)];
  nextGroups.value = [...currentGroups.value];
  reason.value = "";
  dialogOpen.value = true;
}

async function saveGroups() {
  if (!selected.value || !reason.value.trim() || busy.value) return;
  const username = selected.value.username;
  busy.value = true;
  try {
    await setResearchSyncGroups(String(selected.value.user_id), nextGroups.value, currentGroups.value, reason.value.trim());
    dialogOpen.value = false;
    if (auth.user?.subject === username) await auth.fetchMe();
    await refresh();
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : "更新同步权限失败";
  } finally {
    busy.value = false;
  }
}

async function refresh() {
  error.value = "";
  busy.value = true;
  try {
    users.value = (await listUsers()).users;
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : "加载失败";
  } finally {
    busy.value = false;
  }
}

async function disable(userId: unknown) {
  busy.value = true;
  try {
    await disableUser(String(userId));
    await refresh();
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : "禁用失败";
  } finally {
    busy.value = false;
  }
}

onMounted(refresh);
</script>

<template>
  <section class="system-page">
    <el-card shadow="never" class="top-band">
      <template #header>
        <div class="panel-heading">
          <div class="card-title">用户管理</div>
          <el-button :loading="busy" @click="refresh">刷新</el-button>
        </div>
      </template>
      <p v-if="error" class="page-error">{{ error }}</p>
      <el-table :data="users" v-loading="busy">
        <el-table-column prop="username" label="Username" min-width="180" />
        <el-table-column prop="role" label="Role" width="140" />
        <el-table-column prop="status" label="Status" width="140" />
        <el-table-column label="数据中心权限" min-width="180">
          <template #default="{ row }">
            {{ groupsFor(row).map(group => group === "research" ? "业务" : "运维").join("、") || "无" }}
          </template>
        </el-table-column>
        <el-table-column label="操作" min-width="180">
          <template #default="{ row }">
            <el-button plain size="small" @click="editGroups(row)">同步权限</el-button>
            <el-button type="danger" plain size="small" @click="disable(row.user_id)">禁用</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>
    <el-dialog v-model="dialogOpen" title="数据中心同步权限" width="min(460px, 95vw)">
      <p>{{ selected?.username }}</p>
      <el-checkbox-group v-model="nextGroups">
        <el-checkbox value="research">业务组</el-checkbox>
        <el-checkbox value="operations">运维组</el-checkbox>
      </el-checkbox-group>
      <label for="sync-group-reason">变更原因</label>
      <el-input id="sync-group-reason" v-model="reason" maxlength="240" />
      <template #footer>
        <el-button @click="dialogOpen = false">取消</el-button>
        <el-button type="primary" :disabled="!reason.trim()" :loading="busy" @click="saveGroups">保存</el-button>
      </template>
    </el-dialog>
  </section>
</template>
