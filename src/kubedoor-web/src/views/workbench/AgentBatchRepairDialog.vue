<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { agentInstallApi, type AgentInstallTask } from "@/api/agent-install";
import { installError } from "./install-utils";

type RepairStatus = "pending" | "running" | "started" | "skipped" | "failed";

type RepairItem = {
  env: string;
  status: RepairStatus;
  message: string;
};

const STATUS_TEXT: Record<RepairStatus, string> = {
  pending: "待修复",
  running: "处理中",
  started: "已开始",
  skipped: "已跳过",
  failed: "失败"
};

const STATUS_TYPE: Record<
  RepairStatus,
  "info" | "warning" | "success" | "danger"
> = {
  pending: "info",
  running: "warning",
  started: "success",
  skipped: "info",
  failed: "danger"
};

const visible = defineModel<boolean>({ default: false });
const props = defineProps<{
  rows: Array<{ key: string; online: boolean }>;
}>();
const emit = defineEmits<{ changed: [] }>();

const items = ref<RepairItem[]>([]);
const force = ref(true);
const confirmed = ref(false);
const running = ref(false);
/** 关闭再打开时让上一轮循环停下，避免旧任务改到新一轮的列表 */
let generation = 0;

const doneCount = computed(
  () =>
    items.value.filter(item =>
      ["started", "skipped", "failed"].includes(item.status)
    ).length
);
const percentage = computed(() =>
  items.value.length
    ? Math.round((doneCount.value / items.value.length) * 100)
    : 0
);
const progressStatus = computed(() => {
  if (!items.value.length) return undefined;
  if (items.value.some(item => item.status === "failed")) return "exception";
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
  return `已开始 ${count("started")}，跳过 ${count("skipped")}，失败 ${count("failed")}`;
});

watch(
  visible,
  open => {
    generation++;
    if (!open) return;
    items.value = props.rows.map(row => ({
      env: row.key,
      status: "pending",
      message: row.online ? "" : "Agent 离线，经 Agent 的检查会跳过"
    }));
    force.value = true;
    confirmed.value = false;
    running.value = false;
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
      item.status = "started";
      item.message = started.message || "这个集群正在安装或修复";
      return;
    }
    if (task.status !== "ready") {
      item.message = "正在预检…";
      task = await agentInstallApi.preflight(
        task.id,
        task.context,
        { ...task.options, notification: null },
        force.value
      );
    }
    if (task.status === "ready") {
      await agentInstallApi.start(task.id, task.revision);
      item.status = "started";
      item.message = "修复任务已开始，进度见安装任务";
    } else {
      item.status = "failed";
      item.message = failureOf(task);
    }
  } catch (reason) {
    item.status = "failed";
    item.message = installError(reason);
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
  // 同时最多两个：预检要连目标集群，太多会挤占 master 和 Agent
  await Promise.all(Array.from({ length: Math.min(2, queue.length) }, worker));
  if (current !== generation) return;
  running.value = false;
  emit("changed");
}
</script>

<template>
  <el-dialog
    v-model="visible"
    title="批量修复 Agent（覆盖安装）"
    width="min(880px, 96vw)"
    top="6vh"
    append-to-body
    :close-on-click-modal="false"
  >
    <el-alert
      type="warning"
      show-icon
      :closable="false"
      title="将使用每个集群保存的 AI Kubeconfig 覆盖安装 Agent（版本为当前推荐版本）；没有 AI Kubeconfig 的集群会跳过，请单独修复。"
    />
    <div class="batch-repair-toolbar">
      <span>共 {{ items.length }} 个集群</span>
      <el-checkbox v-model="force">强制覆盖已有 Agent 资源</el-checkbox>
      <el-checkbox v-model="confirmed">我确认执行覆盖安装</el-checkbox>
    </div>
    <el-progress
      :percentage="percentage"
      :status="progressStatus"
      :stroke-width="8"
    />
    <p v-if="summary" class="batch-repair-summary">{{ summary }}</p>
    <p class="batch-repair-note">
      修复任务在后台执行，关闭弹框不会中断；进度可在「安装
      Agent」的任务列表查看。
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
