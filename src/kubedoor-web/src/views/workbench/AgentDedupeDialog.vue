<script setup lang="ts">
import { computed, ref, watch } from "vue";
import {
  agentInstallApi,
  type DedupeItem,
  type DedupeResult,
  type DedupeScope
} from "@/api/agent-install";
import type { AgentComponentSummary } from "@/api/workbench";
import { installError } from "./install-utils";
import {
  DEDUPE_ACTION_TEXT,
  DEDUPE_STATE_TEXT,
  type DedupeTagType,
  componentLabel,
  dedupeActionType,
  dedupeHelmReleases,
  dedupeItemNotes,
  dedupeOutcome,
  dedupePlanned,
  dedupeSkipReason,
  dedupeStaleText,
  dedupeStateType,
  duplicateSummary,
  foreignSkipReason,
  foreignSummary
} from "./component-utils";

/**
 * idle 待检查（没有重复组件的集群一直是 idle，列在「跳过」里）；queued / checking 检查；
 * checked / check-failed 检查结果；waiting / running 清理；done / run-failed 清理结果
 */
type Phase =
  | "idle"
  | "queued"
  | "checking"
  | "checked"
  | "check-failed"
  | "waiting"
  | "running"
  | "done"
  | "run-failed";

type DedupeEntry = {
  env: string;
  phase: Phase;
  /** 检查结果（dry_run） */
  plan: DedupeResult | null;
  /** 清理结果 */
  result: DedupeResult | null;
  error: string;
};

const PHASE_TAG: Partial<Record<Phase, { type: DedupeTagType; text: string }>> =
  {
    idle: { type: "info", text: "待检查" },
    queued: { type: "info", text: "等待检查" },
    checking: { type: "warning", text: "检查中" },
    "check-failed": { type: "danger", text: "检查失败" },
    waiting: { type: "info", text: "等待清理" },
    running: { type: "warning", text: "清理中" },
    "run-failed": { type: "danger", text: "清理失败" }
  };

/** 同时检查 / 清理的集群数（和批量修复一样） */
const DEDUPE_CONCURRENCY = 5;

const visible = defineModel<boolean>({ default: false });
const props = defineProps<{
  /** 勾选的集群（打开时固定下来） */
  rows: Array<{ key: string; online: boolean }>;
  /** 各集群「组件」列的检查结果：按它判断有没有要清理的组件，没有的不发请求 */
  components: Record<string, AgentComponentSummary | undefined>;
  /** 打开时默认选中的范围；「清理非 kubedoor 组件」入口传 foreign */
  initialScope?: DedupeScope | "";
}>();
/** 清理过的集群（不管成功与否）：页面要重新检查它们的组件 */
const emit = defineEmits<{ changed: [envs: string[]] }>();

const scope = ref<DedupeScope | "">("");
const entries = ref<DedupeEntry[]>([]);
const expanded = ref<string[]>([]);
const confirmed = ref(false);
const checking = ref(false);
const running = ref(false);
/** 关闭再打开时让上一轮循环停下，避免旧请求改到新一轮的列表 */
let generation = 0;
/** 这一轮已经清理过、还没通知页面刷新的集群 */
const cleaned = new Set<string>();

const busy = computed(() => checking.value || running.value);

function skipReasonOf(env: string) {
  return scope.value === "foreign"
    ? foreignSkipReason(props.components[env])
    : dedupeSkipReason(props.components[env]);
}

function duplicateText(env: string) {
  if (scope.value === "foreign") {
    const text = foreignSummary(props.components[env]);
    return text ? `非 kubedoor：${text}` : "";
  }
  const text = duplicateSummary(props.components[env]);
  return text ? `重复：${text}` : "";
}

/** 没有重复组件、也没检查过的集群：列在「跳过」里，不发请求 */
const skippedEntries = computed(() =>
  entries.value.filter(
    entry => entry.phase === "idle" && !!skipReasonOf(entry.env)
  )
);
const activeEntries = computed(() =>
  entries.value.filter(
    entry => entry.phase !== "idle" || !skipReasonOf(entry.env)
  )
);
const eligibleCount = computed(
  () => entries.value.filter(entry => !skipReasonOf(entry.env)).length
);
const checkedOnce = computed(() =>
  entries.value.some(entry => entry.phase !== "idle")
);

/** 检查过、还没清理（或清理失败可以重试）且有待删除资源的集群 */
function runnable(entry: DedupeEntry) {
  return (
    (entry.phase === "checked" || entry.phase === "run-failed") &&
    dedupePlanned(entry.plan).length > 0
  );
}

const plannedTotal = computed(() =>
  entries.value
    .filter(runnable)
    .reduce((sum, entry) => sum + dedupePlanned(entry.plan).length, 0)
);
const canStart = computed(
  () =>
    !!scope.value && confirmed.value && plannedTotal.value > 0 && !busy.value
);

const overview = computed(() => {
  const total = entries.value.length;
  const skipped = skippedEntries.value.length;
  const skippedText = skipped ? `，${skipped} 个跳过` : "";
  const results = entries.value
    .map(entry => entry.result)
    .filter((result): result is DedupeResult => !!result);
  const runFailed = entries.value.filter(
    entry => entry.phase === "run-failed"
  ).length;
  if (results.length || runFailed) {
    const count = (state: DedupeItem["state"]) =>
      results.reduce(
        (sum, result) =>
          sum + result.items.filter(item => item.state === state).length,
        0
      );
    const parts = [`已删除 ${count("deleted")} 项`];
    if (count("failed")) parts.push(`失败 ${count("failed")} 项`);
    if (count("skipped")) parts.push(`跳过 ${count("skipped")} 项`);
    if (runFailed) parts.push(`${runFailed} 个集群清理失败`);
    return `清理结果：${parts.join("，")}${running.value ? "（进行中）" : ""}`;
  }
  const checked = entries.value.filter(entry => entry.plan).length;
  const checkFailed = entries.value.filter(
    entry => entry.phase === "check-failed"
  ).length;
  if (checked || checkFailed) {
    return (
      `检查结果：${checked} 个集群共要删除 ${plannedTotal.value} 项` +
      (checkFailed ? `，${checkFailed} 个集群检查失败` : "") +
      skippedText +
      (checking.value ? "（检查中）" : "")
    );
  }
  const kind = scope.value === "foreign" ? "非 kubedoor 组件" : "重复组件";
  return `共 ${total} 个集群：${total - skipped} 个有${kind}${skippedText}`;
});

function phaseTag(entry: DedupeEntry): { type: DedupeTagType; text: string } {
  if (entry.phase === "checked" && entry.plan) return dedupeOutcome(entry.plan);
  if (entry.phase === "done" && entry.result)
    return dedupeOutcome(entry.result);
  return PHASE_TAG[entry.phase] || { type: "info", text: entry.phase };
}

function helmText(view: DedupeResult | null) {
  const releases = dedupeHelmReleases(view?.items);
  return releases.length
    ? `有 Helm 安装的资源（release：${releases.join("、")}）：下次 helm upgrade 会装回来，建议用 helm uninstall 卸载这些 release`
    : "";
}

/** 折叠栏里每个集群显示的内容：清理结果优先，没有就是检查结果 */
const activeViews = computed(() =>
  activeEntries.value.map(entry => {
    const view = entry.result || entry.plan;
    return {
      entry,
      view,
      tag: phaseTag(entry),
      duplicates: duplicateText(entry.env),
      helm: helmText(view),
      stale: dedupeStaleText(entry.result)
    };
  })
);

function resetEntry(entry: DedupeEntry) {
  entry.phase = "idle";
  entry.plan = null;
  entry.result = null;
  entry.error = "";
}

function expand(env: string) {
  if (!expanded.value.includes(env)) expanded.value = [...expanded.value, env];
}

/** 清理完一个集群：弹框还开着就攒到结束一起通知页面刷新；已经关了就马上通知 */
function finished(env: string, current: number) {
  if (current === generation) cleaned.add(env);
  else emit("changed", [env]);
}

function flushCleaned() {
  if (!cleaned.size) return;
  const envs = [...cleaned];
  cleaned.clear();
  emit("changed", envs);
}

watch(
  visible,
  open => {
    generation++;
    // 关闭（或重新打开）前清理过的集群，让页面刷新组件列
    flushCleaned();
    if (!open) return;
    scope.value = props.initialScope || "";
    entries.value = props.rows.map(row => ({
      env: row.key,
      phase: "idle",
      plan: null,
      result: null,
      error: ""
    }));
    expanded.value = [];
    confirmed.value = false;
    checking.value = false;
    running.value = false;
  },
  { immediate: true }
);

// 改范围后清空检查结果，要重新检查（检查、清理中不能改范围）
watch(scope, () => {
  if (busy.value) return;
  entries.value.forEach(resetEntry);
  expanded.value = [];
  confirmed.value = false;
});

async function runQueue(
  queue: DedupeEntry[],
  current: number,
  task: (entry: DedupeEntry) => Promise<void>
) {
  let index = 0;
  const worker = async () => {
    while (index < queue.length) {
      if (current !== generation) return;
      await task(queue[index++]);
    }
  };
  await Promise.all(
    Array.from({ length: Math.min(DEDUPE_CONCURRENCY, queue.length) }, worker)
  );
}

/** 检查：只对当前范围有要清理组件的集群发 dry_run，列出要删的资源 */
async function check() {
  if (!scope.value || busy.value) return;
  const current = generation;
  const chosen = scope.value;
  checking.value = true;
  confirmed.value = false;
  expanded.value = [];
  entries.value.forEach(resetEntry);
  const queue = entries.value.filter(entry => !skipReasonOf(entry.env));
  queue.forEach(entry => {
    entry.phase = "queued";
  });
  await runQueue(queue, current, async entry => {
    entry.phase = "checking";
    try {
      const plan = await agentInstallApi.dedupeComponents(
        entry.env,
        chosen,
        true
      );
      if (current !== generation) return;
      entry.plan = plan;
      entry.phase = "checked";
    } catch (reason) {
      if (current !== generation) return;
      entry.error = installError(reason);
      entry.phase = "check-failed";
    }
    expand(entry.env);
  });
  if (current !== generation) return;
  checking.value = false;
}

/** 清理：只提交检查时列出、用户核对过的资源（uid），服务端重新检查后只删这些 */
async function start() {
  if (!canStart.value) return;
  const current = generation;
  const chosen = scope.value as DedupeScope;
  running.value = true;
  const queue = entries.value.filter(runnable);
  queue.forEach(entry => {
    entry.phase = "waiting";
    entry.error = "";
  });
  await runQueue(queue, current, async entry => {
    entry.phase = "running";
    const confirm = dedupePlanned(entry.plan).map(item => item.uid);
    try {
      const result = await agentInstallApi.dedupeComponents(
        entry.env,
        chosen,
        false,
        confirm
      );
      if (current !== generation) return;
      entry.result = result;
      entry.phase = "done";
    } catch (reason) {
      if (current !== generation) return;
      // 请求失败时可能已经删了一部分：照样让页面重新检查这个集群
      entry.error = installError(reason);
      entry.phase = "run-failed";
    } finally {
      finished(entry.env, current);
    }
    if (current === generation) expand(entry.env);
  });
  if (current !== generation) return;
  running.value = false;
  confirmed.value = false;
  flushCleaned();
}
</script>

<template>
  <el-dialog
    v-model="visible"
    :title="scope === 'foreign' ? '清理非 kubedoor 组件' : '清理重复组件'"
    width="min(980px, 96vw)"
    top="5vh"
    append-to-body
    :close-on-click-modal="false"
  >
    <el-alert
      type="warning"
      show-icon
      :closable="false"
      title="用每个集群保存的 AI Kubeconfig 连接集群：先检查列出要删除的资源，核对确认后才会删除。"
    />

    <div class="dedupe-section-title">清理范围</div>
    <el-radio-group v-model="scope" class="dedupe-scope" :disabled="busy">
      <el-radio value="kubedoor">
        <div class="dedupe-scope__title">清理 kubedoor 命名空间的重复组件</div>
        <div class="dedupe-scope__desc">
          删除 KubeDoor 安装的那套（kubedoor
          命名空间），保留其他命名空间里已有的；删了 KubeDoor 的 vmagent
          后，这个集群的指标只靠另一套采集器写进时序库。
        </div>
      </el-radio>
      <el-radio value="others">
        <div class="dedupe-scope__title">
          清理非 kubedoor 命名空间的重复组件
        </div>
        <div class="dedupe-scope__desc">
          删除其他命名空间里的那几套，保留 KubeDoor 安装的；Helm
          装的也会删（下次 helm upgrade 会装回来），operator / 集群插件 / Argo
          CD / Flux 管理的会跳过。
        </div>
      </el-radio>
      <el-radio value="foreign">
        <div class="dedupe-scope__title">
          清理非 kubedoor 命名空间的全部采集组件
        </div>
        <div class="dedupe-scope__desc">
          删除所有非 kubedoor 命名空间里的 Prometheus、vmagent、kube-state-metrics、node-exporter
          （Deployment / DaemonSet / StatefulSet），以及只给它们用的 Service、ConfigMap；ConfigMap
          删除前先备份。不要求 kubedoor 里有对应组件；Helm 装的也会删（下次 helm upgrade
          会装回来），operator / 集群插件 / Argo CD / Flux 管理的会跳过。
        </div>
      </el-radio>
    </el-radio-group>
    <ul class="dedupe-rules">
      <li v-if="scope === 'foreign'">
        只处理 Prometheus、vmagent、kube-state-metrics、node-exporter；kubedoor-agent
        不处理。
      </li>
      <li v-else>
        只处理 vmagent、kube-state-metrics、node-exporter；kubedoor-agent
        的重复和 Prometheus 只提示、不处理。
      </li>
      <li>
        删除工作负载和只给它用的 Service、ConfigMap；ConfigMap
        删除前先备份到同一命名空间（kubedoor-backup-configmap-&lt;名称&gt;-&lt;时间&gt;）。
        ServiceAccount、RBAC、Secret、PVC 不动。
      </li>
    </ul>

    <div class="dedupe-overview">{{ overview }}</div>

    <div class="dedupe-list">
      <el-collapse v-if="activeViews.length" v-model="expanded">
        <el-collapse-item
          v-for="row in activeViews"
          :key="row.entry.env"
          :name="row.entry.env"
          :disabled="!row.entry.error && !row.view"
        >
          <template #title>
            <div class="dedupe-head">
              <span class="dedupe-head__env" :title="row.entry.env">
                {{ row.entry.env }}
              </span>
              <el-tag :type="row.tag.type" size="small">
                {{ row.tag.text }}
              </el-tag>
              <span class="dedupe-head__dup">{{ row.duplicates }}</span>
            </div>
          </template>
          <div class="dedupe-body">
            <el-alert
              v-if="row.entry.error"
              class="dedupe-alert"
              type="error"
              show-icon
              :closable="false"
              :title="row.entry.error"
            />
            <template v-if="row.view">
              <el-alert
                v-for="(warning, index) in row.view.warnings || []"
                :key="`warning-${index}`"
                class="dedupe-alert"
                type="warning"
                show-icon
                :closable="false"
                :title="warning"
              />
              <el-alert
                v-if="row.helm"
                class="dedupe-alert"
                type="info"
                show-icon
                :closable="false"
                :title="row.helm"
              />
              <el-alert
                v-if="row.stale"
                class="dedupe-alert"
                type="info"
                show-icon
                :closable="false"
                :title="row.stale"
              />
              <table v-if="row.view.items?.length" class="dedupe-table">
                <colgroup>
                  <col style="width: 96px" />
                  <col style="width: 116px" />
                  <col />
                  <col />
                  <col style="width: 80px" />
                </colgroup>
                <thead>
                  <tr>
                    <th>组件</th>
                    <th>命名空间</th>
                    <th>资源</th>
                    <th>说明</th>
                    <th>状态</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="item in row.view.items"
                    :key="
                      item.uid || `${item.namespace}/${item.kind}/${item.name}`
                    "
                  >
                    <td>{{ componentLabel(item.component) }}</td>
                    <td class="dedupe-table__wrap">{{ item.namespace }}</td>
                    <td class="dedupe-table__resource">
                      {{ item.kind }}/{{ item.name }}
                    </td>
                    <td class="dedupe-table__wrap">
                      <el-tag
                        v-if="item.helm"
                        class="dedupe-note"
                        size="small"
                        type="warning"
                        effect="plain"
                      >
                        Helm：{{ item.helm }}
                      </el-tag>
                      <span
                        v-for="note in dedupeItemNotes(item)"
                        :key="note"
                        class="dedupe-note"
                      >
                        {{ note }}
                      </span>
                      <div v-if="item.error" class="dedupe-error">
                        {{ item.error }}
                      </div>
                    </td>
                    <td>
                      <el-tag :type="dedupeStateType(item.state)" size="small">
                        {{ DEDUPE_STATE_TEXT[item.state] || item.state }}
                      </el-tag>
                    </td>
                  </tr>
                </tbody>
              </table>
              <p v-else class="dedupe-muted">没有要删除的资源</p>
              <div v-if="row.view.actions?.length" class="dedupe-block">
                <div class="dedupe-block__title">其他操作</div>
                <div
                  v-for="action in row.view.actions"
                  :key="action.key"
                  class="dedupe-line"
                >
                  <el-tag :type="dedupeActionType(action.state)" size="small">
                    {{ DEDUPE_ACTION_TEXT[action.state] || action.state }}
                  </el-tag>
                  <span>{{ action.message }}</span>
                  <span v-if="action.error" class="dedupe-error">
                    {{ action.error }}
                  </span>
                </div>
              </div>
              <div v-if="row.view.skipped?.length" class="dedupe-block">
                <div class="dedupe-block__title">
                  不处理（需要时请手动处理）
                </div>
                <div
                  v-for="(skip, index) in row.view.skipped"
                  :key="`skip-${index}`"
                  class="dedupe-line"
                >
                  <span class="dedupe-line__target">
                    {{ componentLabel(skip.component) }}
                    {{ skip.namespace }}/{{ skip.workload }}
                  </span>
                  <span class="dedupe-muted">{{ skip.reason }}</span>
                </div>
              </div>
              <p v-if="row.view.summary" class="dedupe-summary">
                {{ row.view.summary }}
              </p>
            </template>
          </div>
        </el-collapse-item>
      </el-collapse>
      <div v-if="skippedEntries.length" class="dedupe-skipped">
        <div
          v-for="entry in skippedEntries"
          :key="entry.env"
          class="dedupe-skipped__row"
        >
          <span class="dedupe-head__env" :title="entry.env">
            {{ entry.env }}
          </span>
          <span class="dedupe-muted">{{ skipReasonOf(entry.env) }}</span>
        </div>
      </div>
    </div>

    <template #footer>
      <div class="dedupe-footer">
        <el-checkbox v-model="confirmed" :disabled="!plannedTotal || busy">
          我已核对以上要删除的资源
        </el-checkbox>
        <span class="dedupe-footer__buttons">
          <el-button @click="visible = false">关闭</el-button>
          <el-button
            :type="checkedOnce ? 'default' : 'primary'"
            :loading="checking"
            :disabled="!scope || busy || !eligibleCount"
            @click="check"
          >
            {{ checking ? "检查中…" : checkedOnce ? "重新检查" : "检查" }}
          </el-button>
          <el-button
            type="danger"
            :loading="running"
            :disabled="!canStart"
            @click="start"
          >
            {{ running ? "清理中…" : "开始清理" }}
          </el-button>
        </span>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.dedupe-section-title {
  margin: 14px 0 8px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.dedupe-scope {
  display: flex;
  flex-direction: column;
  gap: 8px;
  align-items: stretch;
}

.dedupe-scope .el-radio {
  align-items: flex-start;
  height: auto;
  padding: 10px 12px;
  margin-right: 0;
  white-space: normal;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
}

.dedupe-scope .el-radio.is-checked {
  background: var(--el-color-primary-light-9);
  border-color: var(--el-color-primary);
}

.dedupe-scope :deep(.el-radio__input) {
  margin-top: 3px;
}

.dedupe-scope :deep(.el-radio__label) {
  line-height: 1.6;
  white-space: normal;
}

.dedupe-scope__title {
  font-weight: 600;
}

.dedupe-scope__desc {
  margin-top: 2px;
  font-size: 12px;
  font-weight: normal;
  color: var(--el-text-color-secondary);
}

.dedupe-rules {
  padding-left: 18px;
  margin: 10px 0 0;
  font-size: 12px;
  line-height: 1.7;
  color: var(--el-text-color-secondary);
}

.dedupe-overview {
  margin: 12px 0 6px;
  font-size: 13px;
  color: var(--el-text-color-regular);
}

.dedupe-list {
  /* 1080p 屏幕上整个弹框放得下，不用滚动外层 */
  max-height: min(44vh, 560px);
  overflow-y: auto;
}

.dedupe-head {
  display: flex;
  flex: 1 1 auto;
  gap: 10px;
  align-items: center;
  min-width: 0;
  padding-right: 8px;
}

.dedupe-head__env {
  flex: 0 0 auto;
  max-width: 260px;
  overflow: hidden;
  font-weight: 600;
  /* 还没检查的集群折叠栏是禁用的，名字不跟着变灰 */
  color: var(--el-text-color-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dedupe-head__dup {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dedupe-body {
  padding: 2px 4px 4px;
}

.dedupe-alert {
  margin-bottom: 8px;
}

.dedupe-table {
  width: 100%;
  font-size: 12px;
  line-height: 1.6;
  table-layout: fixed;
  border-collapse: collapse;
}

.dedupe-table th,
.dedupe-table td {
  padding: 6px 8px;
  text-align: left;
  vertical-align: top;
  border: 1px solid var(--el-border-color-lighter);
}

.dedupe-table th {
  font-weight: 600;
  color: var(--el-text-color-regular);
  white-space: nowrap;
  background: var(--el-fill-color-light);
}

.dedupe-table__resource {
  font-family: var(--el-font-family-monospace, monospace);
  overflow-wrap: anywhere;
}

.dedupe-table__wrap {
  overflow-wrap: anywhere;
}

.dedupe-note {
  display: inline-block;
  margin: 0 6px 2px 0;
  color: var(--el-text-color-secondary);
}

.dedupe-error {
  margin-top: 2px;
  color: var(--el-color-danger);
  overflow-wrap: anywhere;
}

.dedupe-block {
  margin-top: 10px;
}

.dedupe-block__title {
  margin-bottom: 4px;
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-regular);
}

.dedupe-line {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 8px;
  align-items: baseline;
  padding: 2px 0;
  font-size: 12px;
  line-height: 1.6;
}

.dedupe-line__target {
  font-family: var(--el-font-family-monospace, monospace);
  overflow-wrap: anywhere;
}

.dedupe-muted {
  margin: 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.dedupe-summary {
  margin: 8px 0 0;
  font-size: 12px;
  color: var(--el-text-color-regular);
}

.dedupe-skipped {
  margin-top: 8px;
}

.dedupe-skipped__row {
  display: flex;
  gap: 10px;
  align-items: baseline;
  padding: 6px 0;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.dedupe-skipped__row:last-child {
  border-bottom: 0;
}

.dedupe-footer {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 16px;
  align-items: center;
  justify-content: space-between;
}

.dedupe-footer__buttons {
  margin-left: auto;
}
</style>
