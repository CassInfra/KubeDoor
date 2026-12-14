<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { agentInstallApi, type AgentInstallTask } from "@/api/agent-install";
import { installError } from "./install-utils";

type RepairStatus =
  | "pending"
  | "running"
  | "succeeded"
  | "partial"
  | "skipped"
  | "failed";

type RepairItem = {
  env: string;
  status: RepairStatus;
  message: string;
  taskId?: string;
};

const STATUS_TEXT: Record<RepairStatus, string> = {
  pending: "待修复",
  running: "修复中",
  succeeded: "成功",
  partial: "部分成功",
  skipped: "已跳过",
  failed: "失败"
};

const STATUS_TYPE: Record<
  RepairStatus,
  "info" | "warning" | "success" | "danger"
> = {
  pending: "info",
  running: "warning",
  succeeded: "success",
  partial: "warning",
  skipped: "info",
  failed: "danger"
};

const TERMINAL = new Set<RepairStatus>([
  "succeeded",
  "partial",
  "skipped",
  "failed"
]);
/** 同时建任务、预检的集群数 */
const REPAIR_CONCURRENCY = 5;

const visible = defineModel<boolean>({ default: false });
const props = defineProps<{
  rows: Array<{ key: string; online: boolean }>;
}>();
const emit = defineEmits<{ changed: [] }>();

const items = ref<RepairItem[]>([]);
const version = ref("");
/** 勾选后覆盖各集群上次安装的采集选项：补装 vmagent，另外两个自动检测 */
const installCollectors = ref(false);
/** 通用配置里有没有时序库远程写地址；没有时不能补装 vmagent */
const metricsAvailable = ref(true);
const force = ref(true);
const confirmed = ref(false);
const running = ref(false);
/** 关闭再打开时让上一轮循环停下，避免旧任务改到新一轮的列表 */
let generation = 0;

const doneCount = computed(
  () => items.value.filter(item => TERMINAL.has(item.status)).length
);
const percentage = computed(() =>
  items.value.length
    ? Math.round((doneCount.value / items.value.length) * 100)
    : 0
);
const progressStatus = computed(() => {
  if (!items.value.length) return undefined;
  if (items.value.some(item => item.status === "failed")) return "exception";
  if (items.value.some(item => item.status === "partial")) return "warning";
  if (doneCount.value === items.value.length) return "success";
  return undefined;
});
const retryable = computed(() =>
  items.value.some(item => item.status === "failed")
);
const summary = computed(() => {
  if (!doneCount.value) return "";
  const count = (status: RepairStatus) =>
    items.value.filter(item => item.status === status).length;
  const parts: string[] = [];
  if (count("succeeded")) parts.push(`成功 ${count("succeeded")}`);
  if (count("partial")) parts.push(`部分成功 ${count("partial")}`);
  if (count("skipped")) parts.push(`跳过 ${count("skipped")}`);
  if (count("failed")) parts.push(`失败 ${count("failed")}`);
  return parts.join("，");
});

watch(
  visible,
  open => {
    generation++;
    if (!open) return;
    const current = generation;
    items.value = props.rows.map(row => ({
      env: row.key,
      status: "pending",
      message: row.online ? "" : "Agent 离线，经 Agent 的检查会跳过"
    }));
    force.value = true;
    confirmed.value = false;
    running.value = false;
    version.value = "";
    installCollectors.value = false;
    metricsAvailable.value = true;
    agentInstallApi
      .defaults()
      .then(defaults => {
        if (current !== generation) return;
        version.value = defaults.agent_tag || "";
        metricsAvailable.value = defaults.metrics_available !== false;
        if (!metricsAvailable.value) installCollectors.value = false;
      })
      .catch(() => {});
  },
  { immediate: true }
);

function failureOf(task: AgentInstallTask): string {
  const checks = task.checks || [];
  const message =
    checks
      .filter(check => check.status === "error")
      .map(check => check.message)
      .filter(Boolean)
      .join("；") ||
    task.error ||
    task.summary ||
    "预检未通过";
  if (!force.value && checks.some(check => check.forceable))
    return `${message}（需要勾选「强制覆盖」）`;
  return message;
}

function resultMessage(task: AgentInstallTask): string {
  if (task.error) return task.error;
  const failed = (task.steps || []).find(step => step.status === "error");
  if (failed?.message) return `${failed.name}：${failed.message}`;
  return task.summary || "修复失败";
}

/** 把任务状态写回这一行：安装结果直接显示在修复弹框里，不用再去安装对话框看 */
function applyTask(item: RepairItem, task: AgentInstallTask) {
  item.taskId = task.id;
  if (task.status === "succeeded") {
    item.status = "succeeded";
    item.message = "修复完成";
  } else if (task.status === "partial") {
    item.status = "partial";
    item.message = task.error || task.summary || "修复完成，但指标验证未通过";
  } else if (task.status === "interrupted") {
    item.status = "failed";
    item.message = task.error || "修复被中断";
  } else if (task.status === "expired") {
    item.status = "failed";
    item.message = "修复任务已过期";
  } else if (task.status === "failed") {
    item.status = "failed";
    item.message = resultMessage(task);
  } else {
    item.status = "running";
    const current = (task.steps || []).find(step => step.status === "running");
    item.message = current ? `${current.name}…` : "修复中…";
  }
}

async function repairOne(item: RepairItem) {
  item.status = "running";
  item.message = "正在创建修复任务…";
  try {
    const started = await agentInstallApi.repair(item.env);
    if (!started.task) {
      item.status = "skipped";
      item.message =
        started.message || "这个集群没有可用的 AI Kubeconfig，请单独修复";
      return;
    }
    let task = started.task;
    if (task.status === "running") {
      applyTask(item, task);
      item.message = started.message || item.message;
      return;
    }
    if (task.status !== "ready") {
      item.message = "正在预检…";
      const opts = { ...task.options, notification: null };
      // 不勾选时沿用各集群上次安装的采集组件；上次选「不安装」的不会补装 vmagent
      if (installCollectors.value) {
        opts.vmagent = "install";
        opts.ksm = "install";
        opts.node_exporter = "auto";
      }
      task = await agentInstallApi.preflight(
        task.id,
        task.context,
        opts,
        force.value
      );
    }
    if (task.status === "ready") {
      const startedTask = await agentInstallApi.start(task.id, task.revision);
      applyTask(item, startedTask);
      item.message = "修复任务已开始";
    } else {
      item.status = "failed";
      item.message = failureOf(task);
    }
  } catch (reason) {
    item.status = "failed";
    item.message = installError(reason);
  }
}

async function refreshItem(item: RepairItem, current: number) {
  if (!item.taskId) return;
  try {
    const task = await agentInstallApi.get(item.taskId);
    if (current !== generation) return;
    applyTask(item, task);
  } catch {
    // 轮询失败不影响后台任务，下一轮再试
  }
}

/** 轮询还在修复中的任务，直到全部结束；弹框关闭后停止 */
async function pollActive(current: number) {
  while (current === generation) {
    const active = items.value.filter(
      item => item.status === "running" && item.taskId
    );
    if (!active.length) return;
    await Promise.all(active.map(item => refreshItem(item, current)));
    if (current !== generation) return;
    if (!items.value.some(item => item.status === "running" && item.taskId))
      return;
    await new Promise(resolve => setTimeout(resolve, 2000));
  }
}

async function start() {
  if (!confirmed.value || running.value) return;
  const current = generation;
  running.value = true;
  const queue = items.value.filter(item =>
    ["pending", "failed"].includes(item.status)
  );
  let index = 0;
  const worker = async () => {
    while (index < queue.length) {
      if (current !== generation) return;
      const item = queue[index++];
      await repairOne(item);
    }
  };
  // 同时最多 5 个：预检要连目标集群，太多会挤占 master 和 Agent；
  // 和后端的安装名额（service.INSTALL_CONCURRENCY）一致，多出的任务在后端排队
  await Promise.all(
    Array.from({ length: Math.min(REPAIR_CONCURRENCY, queue.length) }, worker)
  );
  if (current !== generation) return;
  await pollActive(current);
  if (current !== generation) return;
  running.value = false;
  emit("changed");
}
</script>

<template>
  <el-dialog
    v-model="visible"
    :title="
      items.length === 1
        ? '修复 Agent（覆盖安装）'
        : '批量修复 Agent（覆盖安装）'
    "
    width="min(880px, 96vw)"
    top="6vh"
    append-to-body
    :close-on-click-modal="false"
  >
    <el-alert
      type="warning"
      show-icon
      :closable="false"
      title="将使用每个集群保存的 AI Kubeconfig 覆盖安装 Agent；没有 AI Kubeconfig 的集群会跳过，请单独修复。"
    />
    <div class="batch-repair-toolbar">
      <span>共 {{ items.length }} 个集群</span>
      <span v-if="version">Agent 版本：{{ version }}</span>
      <el-checkbox
        v-model="installCollectors"
        :disabled="!metricsAvailable"
      >
        补装 vmagent 和 kube-state-metrics（node-exporter 自动检测）
      </el-checkbox>
      <el-checkbox v-model="force">强制覆盖已有 Agent 资源</el-checkbox>
      <el-checkbox v-model="confirmed">我确认执行覆盖安装</el-checkbox>
    </div>
    <p v-if="!metricsAvailable" class="batch-repair-note">
      通用配置里还没有时序库远程写地址，不能补装 vmagent；请先在系统管理 → 通用配置填写。
    </p>
    <p class="batch-repair-note">
      不勾选时沿用各集群上次安装的采集组件；上次选「不安装」的集群不会补装
      vmagent。
    </p>
    <el-progress
      :percentage="percentage"
      :status="progressStatus"
      :stroke-width="8"
    />
    <p v-if="summary" class="batch-repair-summary">{{ summary }}</p>
    <p class="batch-repair-note">
      修复结果会直接显示在这里；关闭弹框不会中断后台任务。
    </p>
    <div class="batch-repair-list">
      <div v-for="item in items" :key="item.env" class="batch-repair-item">
        <span class="env">{{ item.env }}</span>
        <el-tag :type="STATUS_TYPE[item.status]" size="small">
          {{ STATUS_TEXT[item.status] }}
        </el-tag>
        <span class="message">{{ item.message }}</span>
      </div>
    </div>
    <template #footer>
      <el-button @click="visible = false">关闭</el-button>
      <el-button
        type="primary"
        :loading="running"
        :disabled="!items.length || running || !confirmed"
        @click="start"
      >
        {{ running ? "修复中…" : retryable ? "重试失败项" : "开始修复" }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.batch-repair-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 20px;
  align-items: center;
  margin: 14px 0 10px;
  color: var(--el-text-color-regular);
}

.batch-repair-toolbar .el-checkbox {
  margin-right: 0;
}

.batch-repair-summary {
  margin: 8px 0 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.batch-repair-note {
  margin: 6px 0 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.batch-repair-list {
  max-height: min(52vh, 520px);
  margin-top: 10px;
  overflow-y: auto;
}

.batch-repair-item {
  display: flex;
  gap: 10px;
  align-items: baseline;
  padding: 7px 0;
  line-height: 1.6;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.batch-repair-item:last-child {
  border-bottom: 0;
}

.batch-repair-item .env {
  flex: 0 0 auto;
  min-width: 120px;
  font-weight: 600;
  overflow-wrap: anywhere;
}

.batch-repair-item .el-tag {
  flex: 0 0 auto;
}

.batch-repair-item .message {
  flex: 1 1 auto;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  overflow-wrap: anywhere;
}
</style>
