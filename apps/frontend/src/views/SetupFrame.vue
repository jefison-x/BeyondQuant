<script setup lang="ts">
import { steps } from "./modelSetup";
defineProps<{step:number; locked:boolean}>();
defineEmits<{ close: []; back: [] }>();
</script>

<template>
  <el-dialog :model-value="true" append-to-body width="min(660px, 94vw)" align-center
    :close-on-click-modal="false" :close-on-press-escape="!locked" :show-close="!locked"
    aria-label="模型配置向导" class="setup-frame" @close="$emit('close')">
    <template #header>
      <div class="caption">小巴 · 模型配置向导</div>
      <ol>
        <li v-for="(name,index) in steps" :key="name" :aria-current="step===index?'step':undefined"
          :class="{visited:index<=step}">{{name}}</li>
      </ol>
    </template>
    <div class="step-body"><slot /></div>
    <template #footer>
      <div class="actions">
        <el-button v-if="step<4" text :disabled="locked" @click="$emit('close')">稍后配置</el-button>
        <span class="spacer" />
        <el-button v-if="step" :disabled="locked" @click="$emit('back')">上一步</el-button>
        <slot name="next" />
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.caption { font-size: 14px; color:var(--byq-text-muted); font-weight:600; }
ol { display:flex; gap:6px; list-style:none; padding:0; margin:20px 0 0; }
li { flex:1; border-top:4px solid var(--byq-border); padding-top:9px; font-size:13px; color:var(--byq-text-muted); }
.visited { border-color:var(--byq-brand-fill,var(--byq-brand)); }
[aria-current] { color:var(--byq-brand); font-weight:700; }
.step-body { max-height:55dvh; overflow:auto; padding:4px 10px 4px 2px; color:var(--byq-text); }
.step-body :deep(h2) { margin:0 0 8px; font-size:22px; line-height:1.4; }
.step-body :deep(p) { line-height:1.7; color:var(--byq-text-muted); margin:6px 0 16px; }
.actions { display:flex; flex-wrap:wrap; gap:8px; }
.spacer { flex:1; }
.actions :deep(.el-button) { margin:0; }
@media(max-width:520px) {
  li { font-size:11px; }
  .actions :deep(.el-button) { padding-inline:8px; }
  .step-body :deep(h2) { font-size:19px; }
}
</style>
