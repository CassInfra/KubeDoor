<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { ElMessage, ElMessageBox } from "element-plus";
import dayjs from "dayjs";
import UpdateIcon from "@iconify-icons/ri/download-cloud-2-line";
import {
  applyAgentImageUpdates,
  applyImageUpdate,
  checkImageUpdates,
  getImageUpdates,
  type AgentClusterUpdate,
  type ImageDigest,
  type ImageUpdateRow,
  type ImageUpdatesPayload
} from "@/api/image-updates";
import { usePermission } from "@/utils/usePermission";
import { buildUpdateAllTasks, type UpdateAllTask } from "./update-all";

defineOptions({ name: "LayImageUpdate" });

const { t } = useI18n();
const { isAdmin } = usePermission();

const data = ref<ImageUpdatesPayload | null>(null);
const loading = ref(false);
const checking = ref(false);
const applyingKey = ref("");

const updateAllRunning = ref(false);
const updateAllTotal = ref(0);
const updateAllDone = ref(0);
const submittedKeys = ref<string[]>([]);

const batchVisible = ref(false);
const batchApplying = ref(false);
const batchTableRef = ref();
const batchRows = ref<AgentClusterUpdate[]>([]);
const selectedAgents = ref<AgentClusterUpdate[]>([]);

let refreshTimer: ReturnType<typeof setTimeout> | null = null;

const rows = computed(() => data.value?.rows ?? []);
const iconRed = computed(() => !!data.value?.icon_red);

const updateAllText = computed(() => {
  if (updateAllRunning.value && updateAllTotal.value > 0) {
    return t("imageUpdate.updateAllProgress", {
      done: updateAllDone.value,
      total: updateAllTotal.value
    });
  }
  return t("imageUpdate.updateAll");
});

const checkedAt = computed(() => {
  const value = data.value?.checked_at;
  if (!value) return t("imageUpdate.notChecked");
  const parsed = dayjs(value);
  return parsed.isValid()
    ? parsed.format("YYYY-MM-DD HH:mm:ss")
    : String(value);
});

function errorText(reason: unknown): string {
  const error = reason as any;
  return (
    error?.response?.data?.message ||
    error?.response?.data?.error ||
    error?.message ||
    t("imageUpdate.requestFailed")
  );
}

function imageText(image?: ImageDigest): string {
  if (!image) return "—";
  const tag = image.tag?.trim();
  const digest = image.digest?.trim();
  if (tag && digest) return `${tag} · ${digest}`;
  return tag || digest || image.full || "—";
}

function currentText(row: ImageUpdateRow): string {
  return row.current?.text || imageText(row.current);
}

function runningTagType(
  status: string
): "success" | "danger" | "warning" | "info" {
  switch (status) {
    case "running":
      return "success";
    case "error":
      return "danger";
    case "offline":
      return "warning";
    default:
      return "info";
  }
}

/** 状态列的悬浮说明：kubedoor-agent 这一行要说明它是控制端 agent 的状态 */
function statusTip(row: ImageUpdateRow): string {
  const tip =
    row.key === "kubedoor-agent" ? t("imageUpdate.agentStatusTip") : "";
  if (row.message && tip) return `${row.message}；${tip}`;
  return row.message || tip;
}

/** 有更新时「最新」列标红 */
function latestClass(row: { status: string }): string {
  return row.status === "update_available" ? "is-update" : "";
}

async function loadData(background = false) {
  if (background && updateAllRunning.value) return;
  if (!background) loading.value = true;
  try {
    // 后台加载(打开站点后的首次加载、定时刷新)静默:不拉进度条,失败也不弹提示
    const res = await getImageUpdates(
      background ? { silent: true } : undefined
    );
    if (res.success) {
      data.value = res.data;
    } else if (!background) {
      ElMessage.error(res.message || res.error || t("imageUpdate.loadFailed"));
    }
  } catch {
    // getImageUpdates 不是 silent 请求，失败提示由 http 拦截器统一处理
  } finally {
    if (!background) loading.value = false;
  }
}

function scheduleRefresh() {
  if (refreshTimer) clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => {
    refreshTimer = null;
    loadData(true);
  }, 30000);
}

const sleep = (ms: number) =>
  new Promise<void>(resolve => setTimeout(resolve, ms));

function isAgentUnavailable(message: string): boolean {
  return /不在线|未收到.*响应|响应超时|客户端未响应/.test(message);
}

/** master 更新前确认控制端可访问（web 可能正在滚动更新） */
async function waitForApi(attempts = 12, delayMs = 5000): Promise<boolean> {
  for (let attempt = 0; attempt < attempts; attempt++) {
    try {
      const res = await getImageUpdates({ silent: true });
      if (res.success) return true;
    } catch {
      // 控制端可能正在重启，继续等待
    }
    if (attempt < attempts - 1) await sleep(delayMs);
  }
  return false;
}

function markRowUpdated(key: string) {
  const row = data.value?.rows.find(item => item.key === key);
  if (row) row.can_update = false;
  if (!submittedKeys.value.includes(key)) {
    submittedKeys.value = [...submittedKeys.value, key];
  }
}

function taskLabel(task: UpdateAllTask): string {
  if (task.kind === "agents") {
    return task.local
      ? t("imageUpdate.updateAllLocalAgentTask", {
          env: task.envs.join("、")
        })
      : t("imageUpdate.updateAllAgentTask", { count: task.envs.length });
  }
  return (
    data.value?.rows.find(row => row.component === task.component)?.label ||
    task.component
  );
}

async function runCheck(notify: boolean): Promise<ImageUpdatesPayload | null> {
  checking.value = true;
  try {
    const res = await checkImageUpdates();
    if (!res.success) {
      ElMessage.error(res.message || res.error || t("imageUpdate.checkFailed"));
      return null;
    }
    data.value = res.data;
    submittedKeys.value = [];
    if (notify) ElMessage.success(t("imageUpdate.checkSuccess"));
    return res.data;
  } catch (error) {
    ElMessage.error(errorText(error));
    return null;
  } finally {
    checking.value = false;
  }
}

async function handleCheck() {
  if (checking.value || updateAllRunning.value) return;
  await runCheck(true);
}

async function applyMasterUpdate(component: string): Promise<void> {
  let lastError = "";
  for (let attempt = 1; attempt <= 6; attempt++) {
    try {
      const res = await applyImageUpdate(component);
      if (res.success) return;
      lastError = res.message || res.error || t("imageUpdate.applyFailed");
      if (!isAgentUnavailable(lastError)) throw new Error(lastError);
    } catch (error) {
      lastError = errorText(error);
      if (!isAgentUnavailable(lastError)) throw error;
    }
    if (attempt < 6) await sleep(10000);
  }
  throw new Error(lastError || t("imageUpdate.applyFailed"));
}

async function applyOneClickTask(task: UpdateAllTask): Promise<void> {
  if (task.kind === "agents") {
    // 本集群 agent 要等 web/master 恢复后再更新，否则请求发不出去
    if (task.local && !(await waitForApi())) {
      throw new Error(t("imageUpdate.updateAllUnavailable"));
    }
    applyingKey.value = "kubedoor-agent";
    const res = await applyAgentImageUpdates(task.envs);
    if (!res.success) {
      throw new Error(res.message || res.error || t("imageUpdate.applyFailed"));
    }
    const results = Array.isArray(res.data) ? res.data : [];
    const failed = results.filter(item => !item.success);
    if (failed.length) {
      throw new Error(
        failed
          .map(
            item =>
              `${item.env}（${
                item.error || item.message || t("imageUpdate.applyFailed")
              }）`
          )
          .join("；")
      );
    }
    return;
  }

  if (!(await waitForApi())) {
    throw new Error(t("imageUpdate.updateAllUnavailable"));
  }
  applyingKey.value = task.component;
  if (task.master) {
    await applyMasterUpdate(task.component);
    markRowUpdated("master");
    return;
  }
  const res = await applyImageUpdate(task.component);
  if (!res.success) {
    throw new Error(res.message || res.error || t("imageUpdate.applyFailed"));
  }
  markRowUpdated(task.component);
}

async function handleUpdateAll() {
  if (
    updateAllRunning.value ||
    checking.value ||
    loading.value ||
    applyingKey.value
  )
    return;
  if (refreshTimer) {
    clearTimeout(refreshTimer);
    refreshTimer = null;
  }
  updateAllRunning.value = true;
  updateAllTotal.value = 0;
  updateAllDone.value = 0;

  const payload = await runCheck(false);
  if (!payload) {
    updateAllRunning.value = false;
    return;
  }

  let tasks = buildUpdateAllTasks(payload);
  if (!tasks.length) {
    updateAllRunning.value = false;
    ElMessage.success(t("imageUpdate.updateAllUpToDate"));
    return;
  }

  const names = tasks.map(task => taskLabel(task)).join("、");
  const masterLast = tasks.some(
    task => task.kind === "component" && task.master
  );
  try {
    await ElMessageBox.confirm(
      t(
        masterLast
          ? "imageUpdate.updateAllConfirm"
          : "imageUpdate.updateAllConfirmNoMaster",
        { names }
      ),
      t("imageUpdate.updateAllTitle"),
      {
        type: "warning",
        confirmButtonText: t("imageUpdate.updateAll"),
        cancelButtonText: t("buttons.pureCancel")
      }
    );
  } catch {
    updateAllRunning.value = false;
    return;
  }

  tasks = buildUpdateAllTasks(payload);
  updateAllTotal.value = tasks.length;
  updateAllDone.value = 0;
  const failures: string[] = [];
  const failedTasks: UpdateAllTask[] = [];
  for (const task of tasks) {
    const label = taskLabel(task);
    try {
      await applyOneClickTask(task);
    } catch (error) {
      failures.push(
        task.kind === "component" && task.master
          ? t("imageUpdate.updateAllMasterFailed", {
              detail: errorText(error)
            })
          : `${label}（${errorText(error)}）`
      );
      failedTasks.push(task);
    } finally {
      applyingKey.value = "";
      updateAllDone.value += 1;
    }
  }

  // 只有所有 agent 集群都更新成功才禁用汇总行，部分失败时还能重新选择集群重试
  const agentTasks = tasks.filter(task => task.kind === "agents");
  const agentFailed = failedTasks.some(task => task.kind === "agents");
  if (agentTasks.length && !agentFailed) markRowUpdated("kubedoor-agent");

  updateAllRunning.value = false;
  if (failures.length) {
    ElMessage.error({
      message: t("imageUpdate.updateAllPartial", {
        detail: failures.join("；")
      }),
      duration: 8000,
      showClose: true
    });
  } else {
    ElMessage.success({
      message: t(
        masterLast
          ? "imageUpdate.updateAllMasterSuccess"
          : "imageUpdate.updateAllSuccess",
        { count: tasks.length }
      ),
      duration: 6000,
      showClose: true
    });
  }
  scheduleRefresh();
}

function openBatch(row: ImageUpdateRow) {
  batchRows.value = row.agent_summary?.clusters ?? [];
  selectedAgents.value = [];
  batchVisible.value = true;
  if (!batchRows.value.some(cluster => selectableCluster(cluster))) {
    ElMessage.warning(t("imageUpdate.noSelectable"));
  }
}

function selectDefaultRows() {
  const table = batchTableRef.value;
  if (!table) return;
  table.clearSelection();
  batchRows.value.forEach(row => {
    if (selectableCluster(row)) table.toggleRowSelection(row, true);
  });
}

const selectableCluster = (row: AgentClusterUpdate) =>
  row.status === "update_available" && row.online;

function batchRowClassName({ row }: { row: AgentClusterUpdate }): string {
  return selectableCluster(row) ? "" : "is-disabled";
}

async function handleUpdate(row: ImageUpdateRow) {
  if (
    !row.can_update ||
    updateAllRunning.value ||
    submittedKeys.value.includes(row.key)
  )
    return;
  if (row.key === "kubedoor-agent") {
    openBatch(row);
    return;
  }

  const from = row.current?.tag?.trim() || "";
  const to = row.latest?.tag?.trim() || "";
  const sameTag = !!from && from === to;
  const controlPlane =
    row.key === "master" || row.key === "web"
      ? t("imageUpdate.controlPlaneWarning")
      : "";
  const message = sameTag
    ? t("imageUpdate.sameTagConfirm", { name: row.label }) + controlPlane
    : t("imageUpdate.diffTagConfirm", { from: from || "—", to: to || "—" }) +
      controlPlane;

  try {
    await ElMessageBox.confirm(message, t("imageUpdate.confirmTitle"), {
      type: "warning",
      confirmButtonText: t("imageUpdate.update"),
      cancelButtonText: t("buttons.pureCancel")
    });
  } catch {
    return;
  }

  applyingKey.value = row.key;
  try {
    const res = await applyImageUpdate(row.component);
    if (!res.success) {
      ElMessage.error(res.message || res.error || t("imageUpdate.applyFailed"));
      return;
    }
    ElMessage.success(
      res.message || t("imageUpdate.applySuccess", { name: row.label })
    );
    markRowUpdated(row.key);
    scheduleRefresh();
  } catch (error) {
    ElMessage.error(errorText(error));
  } finally {
    applyingKey.value = "";
  }
}

async function submitBatch() {
  if (!selectedAgents.value.length || batchApplying.value) return;
  if (updateAllRunning.value) return;
  batchApplying.value = true;
  try {
    const res = await applyAgentImageUpdates(
      selectedAgents.value.map(row => row.env)
    );
    if (!res.success) {
      ElMessage.error(res.message || res.error || t("imageUpdate.applyFailed"));
      return;
    }

    const results = Array.isArray(res.data) ? res.data : [];
    const ok = results.filter(item => item.success);
    const failed = results.filter(item => !item.success);

    if (ok.length) {
      ElMessage.success(
        t("imageUpdate.batchSuccess", {
          count: ok.length,
          envs: ok.map(item => item.env).join("、")
        })
      );
    }
    if (failed.length) {
      ElMessage.error(
        t("imageUpdate.batchFailed", {
          detail: failed
            .map(
              item =>
                `${item.env}（${
                  item.error || item.message || t("imageUpdate.applyFailed")
                }）`
            )
            .join("；")
        })
      );
    }
    if (ok.length) {
      if (!failed.length) markRowUpdated("kubedoor-agent");
      batchVisible.value = false;
      scheduleRefresh();
    }
  } catch (error) {
    ElMessage.error(errorText(error));
  } finally {
    batchApplying.value = false;
  }
}

// 打开站点时不和首屏请求抢连接:等 2.5 秒再在后台加载;这之前点开弹层就立即加载
let initialTimer: ReturnType<typeof setTimeout> | null = null;

function scheduleInitialLoad() {
  if (initialTimer || data.value) return;
  initialTimer = setTimeout(() => {
    initialTimer = null;
    if (isAdmin.value && !data.value) loadData(true);
  }, 2500);
}

function onPopoverShow() {
  if (data.value || loading.value) return;
  if (initialTimer) {
    clearTimeout(initialTimer);
    initialTimer = null;
  }
  loadData();
}

watch(isAdmin, value => {
  if (value) scheduleInitialLoad();
});

onMounted(() => {
  if (isAdmin.value) scheduleInitialLoad();
});

onBeforeUnmount(() => {
  if (refreshTimer) {
    clearTimeout(refreshTimer);
    refreshTimer = null;
  }
  if (initialTimer) {
    clearTimeout(initialTimer);
    initialTimer = null;
  }
});
</script>

<template>
  <div v-if="isAdmin" class="lay-image-update">
    <!-- 弹层里是一整张表:打开时才渲染,不在布局挂载时就隐藏渲染 -->
    <el-popover
      placement="bottom-end"
      :width="860"
      trigger="click"
      popper-class="image-update-popper"
      :persistent="false"
      @show="onPopoverShow"
    >
      <template #reference>
        <span
          class="image-update-trigger navbar-bg-hover"
          :class="{ 'is-update': iconRed }"
          :title="
            iconRed
              ? t('imageUpdate.updateTitle', {
                  count: data?.summary.update_available ?? 0
                })
              : t('imageUpdate.title')
          "
        >
          <IconifyIconOffline :icon="UpdateIcon" />
          <span v-if="iconRed" class="image-update-dot" />
        </span>
      </template>

      <div class="image-update-panel">
        <div class="image-update-header">
          <div class="image-update-heading">
            <div class="image-update-title">{{ t("imageUpdate.title") }}</div>
            <div class="image-update-subtitle">
              {{ t("imageUpdate.subtitle", { time: checkedAt }) }}
            </div>
          </div>
          <div class="image-update-actions">
            <el-button
              type="success"
              size="small"
              :loading="updateAllRunning"
              :disabled="checking || loading || !!applyingKey"
              @click="handleUpdateAll"
            >
              {{ updateAllText }}
            </el-button>
            <el-button
              type="primary"
              size="small"
              :loading="checking"
              :disabled="updateAllRunning"
              @click="handleCheck"
            >
              {{
                checking ? t("imageUpdate.checking") : t("imageUpdate.check")
              }}
            </el-button>
          </div>
        </div>

        <el-table
          v-loading="loading"
          :data="rows"
          size="small"
          :empty-text="t('imageUpdate.empty')"
        >
          <el-table-column
            :label="t('imageUpdate.columns.component')"
            min-width="150"
          >
            <template #default="{ row }">
              <span class="image-update-label">{{ row.label }}</span>
            </template>
          </el-table-column>
          <el-table-column :label="t('imageUpdate.columns.status')" width="110">
            <template #default="{ row }">
              <el-tooltip
                :disabled="!statusTip(row)"
                :content="statusTip(row)"
                placement="top"
              >
                <el-tag size="small" :type="runningTagType(row.running_status)">
                  {{ row.running_text || row.running_status }}
                </el-tag>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('imageUpdate.columns.current')"
            min-width="190"
          >
            <template #default="{ row }">
              <span class="image-update-text">{{ currentText(row) }}</span>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('imageUpdate.columns.latest')"
            min-width="190"
          >
            <template #default="{ row }">
              <span class="image-update-text" :class="latestClass(row)">
                {{ imageText(row.latest) }}
              </span>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('imageUpdate.columns.action')"
            width="100"
            fixed="right"
          >
            <template #default="{ row }">
              <el-button
                type="primary"
                size="small"
                link
                :disabled="
                  !row.can_update ||
                  updateAllRunning ||
                  submittedKeys.includes(row.key)
                "
                :loading="applyingKey === row.key"
                @click="handleUpdate(row)"
              >
                {{ t("imageUpdate.update") }}
              </el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </el-popover>

    <el-dialog
      v-model="batchVisible"
      :title="t('imageUpdate.batchTitle')"
      width="760px"
      append-to-body
      :close-on-click-modal="false"
      @opened="selectDefaultRows"
    >
      <div class="image-update-batch-summary">
        {{ t("imageUpdate.batchSummary") }}
      </div>
      <el-table
        ref="batchTableRef"
        :data="batchRows"
        size="small"
        max-height="400"
        row-key="env"
        :row-class-name="batchRowClassName"
        @selection-change="selectedAgents = $event"
      >
        <el-table-column
          type="selection"
          width="45"
          :selectable="selectableCluster"
        />
        <el-table-column
          :label="t('imageUpdate.cluster')"
          prop="env"
          min-width="150"
        />
        <el-table-column
          :label="t('imageUpdate.columns.current')"
          min-width="220"
        >
          <template #default="{ row }">
            <span class="image-update-text">{{ imageText(row.current) }}</span>
          </template>
        </el-table-column>
        <el-table-column
          :label="t('imageUpdate.columns.latest')"
          min-width="220"
        >
          <template #default="{ row }">
            <span class="image-update-text" :class="latestClass(row)">
              {{ imageText(row.latest) }}
            </span>
          </template>
        </el-table-column>
      </el-table>
      <template #footer>
        <el-button @click="batchVisible = false">
          {{ t("buttons.pureCancel") }}
        </el-button>
        <el-button
          type="primary"
          :loading="batchApplying"
          :disabled="!selectedAgents.length"
          @click="submitBatch"
        >
          {{ t("imageUpdate.batchUpdate", { count: selectedAgents.length }) }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style lang="scss" scoped>
.lay-image-update {
  display: flex;
  align-items: center;
}

.image-update-trigger {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 48px;
  font-size: 18px;
  color: var(--el-text-color-secondary);
  cursor: pointer;
  outline: none;

  &.is-update {
    color: var(--el-color-danger);
  }
}

.image-update-dot {
  position: absolute;
  top: 9px;
  right: 8px;
  width: 7px;
  height: 7px;
  background: var(--el-color-danger);
  border-radius: 50%;
  box-shadow: 0 0 0 2px var(--el-bg-color);
}

.image-update-header {
  display: flex;
  gap: 12px;
  align-items: flex-start;
  justify-content: space-between;
  margin-bottom: 10px;
}

.image-update-actions {
  display: flex;
  flex-shrink: 0;
  gap: 8px;
  align-items: center;

  :deep(.el-button + .el-button) {
    margin-left: 0;
  }
}

.image-update-heading {
  min-width: 0;
}

.image-update-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.image-update-subtitle {
  margin-top: 2px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.image-update-label {
  font-weight: 500;
}

.image-update-text {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  word-break: break-all;
}

.image-update-text.is-update {
  font-weight: 600;
  color: var(--el-color-danger);
}

.image-update-batch-summary {
  margin-bottom: 10px;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

:deep(.el-table__row.is-disabled) {
  color: var(--el-text-color-disabled);
  background: var(--el-fill-color-lighter);
}
</style>
