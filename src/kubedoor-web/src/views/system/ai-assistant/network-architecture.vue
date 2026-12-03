<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import dayjs from "dayjs";
import { ElMessageBox } from "element-plus";
import {
  CircleCheckFilled,
  CircleCloseFilled,
  Loading,
  WarningFilled
} from "@element-plus/icons-vue";
import { message } from "@/utils/message";
import {
  type ClusterArchitectureGroup,
  type ClusterArchitectureSettings,
  getClusterArchitectureConfig,
  getLogSourcesConfig,
  saveClusterArchitectureConfig
} from "@/api/system";
import {
  type ArchitectureDraftEvent,
  type ArchitectureDraftMode,
  optimizeArchitectureSummary,
  streamArchitectureDraft
} from "@/api/ai";
import MarkdownEditor from "@/views/system/log-sources/components/MarkdownEditor.vue";
import {
  ARCHITECTURE_MAX_LENGTH,
  DRAFT_MODE_STORAGE_KEY,
  NOTES_FOLDED,
  SUMMARY_MAX_LENGTH,
  type DraftPhase,
  aiErrorText,
  appendDelta,
  channelText,
  draftBlockedReason,
  draftStatusText,
  formatCount,
  lengthProblem,
  modeLabel,
  optimizeBlockedReason,
  storedMode,
  visibleNotes
} from "./architecture-draft-utils";

defineOptions({ name: "SystemClusterArchitecture" });

const SUMMARY_PLACEHOLDER = [
  "例如：公网 CLB → istio-ingressgateway-ext → 各服务",
  "例外：beta-wms 不在本集群"
].join("\n");
const TRUNCATED_TEXT = `生成的正文超过 ${formatCount(ARCHITECTURE_MAX_LENGTH)} 字的上限，后面的部分已截断，检查结尾是否完整`;
let groupSeq = 0;

const loading = ref(false);
const saving = ref(false);
const loaded = ref(false);
const loadError = ref("");
const settings = ref<ClusterArchitectureSettings | null>(null);
const form = reactive<{ enabled: boolean; groups: ClusterArchitectureGroup[] }>(
  {
    enabled: true,
    groups: []
  }
);
const snapshot = ref("");
const legacyArchitecture = ref("");

/** 「AI 生成明细」：同一页面同时只有一个生成任务；完成 / 失败 / 停止后保留，直到撤销、再次生成或重新加载 */
interface DraftState {
  groupId: string;
  env: string;
  mode: ArchitectureDraftMode;
  phase: DraftPhase;
  /** 服务端最近一条 status 的文字 */
  status: string;
  /** start.source：首选通道 */
  source: string;
  model: string;
  startedAt: number;
  /** 已用时（前端每秒更新） */
  elapsedMs: number;
  /** 生成前的正文（撤销用） */
  original: string;
  /** 已经写进输入框的生成内容 */
  generated: string;
  truncated: boolean;
  notes: string[];
  sources: { agent: number; direct: number } | null;
  error: string;
  notesExpanded: boolean;
}

const draft = ref<DraftState | null>(null);
let draftController: AbortController | null = null;
let tickTimer = 0;
const draftDialog = reactive<{
  visible: boolean;
  groupId: string;
  mode: ArchitectureDraftMode;
}>({ visible: false, groupId: "", mode: "quick" });

/** 正在「AI 优化」摘要的说明 */
const optimizing = reactive<Record<string, boolean>>({});
/** 优化前后的摘要：摘要还等于优化结果时可以撤销 */
const summaryUndo = reactive<Record<string, { before: string; after: string }>>(
  {}
);
const optimizeControllers = new Map<string, AbortController>();

const busy = computed(() => loading.value || saving.value);
const known = computed(() => settings.value?.clusters_known ?? []);
const dirty = computed(
  () => loaded.value && JSON.stringify(form) !== snapshot.value
);
/** 正在生成明细的说明 ID，没有时为空 */
const runningGroupId = computed(() =>
  draft.value?.phase === "running" ? draft.value.groupId : ""
);
const generating = computed(() => !!runningGroupId.value);

const clusterOptions = computed(() => {
  const knownItems = known.value;
  const extra = new Set<string>();
  for (const group of form.groups) {
    for (const env of group.envs) {
      if (!knownItems.some(item => item.env === env)) extra.add(env);
    }
  }
  return [
    ...knownItems.map(item => ({
      value: item.env,
      aliases: item.aliases.join("、"),
      online: item.online,
      removed: false
    })),
    ...[...extra].map(env => ({
      value: env,
      aliases: "",
      online: false,
      removed: true
    }))
  ];
});

const overview = computed(() => {
  const clusters = new Set(form.groups.flatMap(group => group.envs)).size;
  return `${form.groups.length} 套说明 · 覆盖 ${clusters} 个集群`;
});

const dialogGroup = computed(() => findGroup(draftDialog.groupId));
const dialogEnv = computed(() => dialogGroup.value?.envs[0] ?? "");
const dialogCluster = computed(() =>
  clusterOptions.value.find(item => item.value === dialogEnv.value)
);

/** 状态行要显示的内容（只显示在 groupId 那套说明里） */
const draftView = computed(() => {
  const state = draft.value;
  if (!state) return null;
  const notes = visibleNotes(state.notes, state.notesExpanded);
  return {
    groupId: state.groupId,
    phase: state.phase,
    text: draftStatusText({
      phase: state.phase,
      status: state.status,
      elapsedMs: state.elapsedMs,
      chars: state.generated.length,
      error: state.error
    }),
    mode: modeLabel(state.mode),
    channel: channelText(state.source, state.sources),
    truncated: state.truncated,
    notes: notes.items,
    hiddenNotes: notes.hidden,
    foldable: state.notes.length > NOTES_FOLDED,
    expanded: state.notesExpanded,
    canUndo: state.phase !== "running" && !!state.generated
  };
});

function newGroupId(): string {
  groupSeq += 1;
  return `arch-${Date.now().toString(36)}-${groupSeq}`;
}

function emptyGroup(envs: string[] = []): ClusterArchitectureGroup {
  return {
    id: newGroupId(),
    name: "",
    envs: [...envs],
    summary: "",
    architecture: "",
    architecture_enabled: true,
    updated_by: "",
    updated_at: ""
  };
}

function findGroup(id: string): ClusterArchitectureGroup | undefined {
  return id ? form.groups.find(group => group.id === id) : undefined;
}

function architectureTemplate(): string {
  return [
    "## 入口",
    "",
    "- 客户端 → 公网 CLB/WAF → istio-ingressgateway-ext",
    "- 域名 → VirtualService 的映射",
    "",
    "## 网关 / 路由",
    "",
    "- external Gateway → 各业务 VirtualService",
    "- internal Gateway → 内部东西向流量",
    "",
    "## 服务",
    "",
    "- 前端：namespace/... → Service → Deployment",
    "- 后端：namespace/... → Service → Deployment",
    "",
    "## 日志源对应",
    "",
    "- 入口网关访问日志：`ingress`",
    "- 应用日志：`app`",
    "- 链路 ID：`trace_id` / `request_id`",
    "",
    "## 域名归属 / 例外",
    "",
    "- beta-wms.casstime.com 不在本集群，属于 xxx"
  ].join("\n");
}

function errorText(reason: unknown, fallback: string): string {
  const error = reason as {
    response?: { data?: { message?: string } };
    message?: string;
  };
  return error?.response?.data?.message || error?.message || fallback;
}

function applySettings(data: ClusterArchitectureSettings) {
  settings.value = data;
  form.enabled = data.enabled;
  form.groups = data.groups.map(group => ({
    ...group,
    envs: [...group.envs],
    // 滚动升级时旧 master 可能还没返回这个字段，按开启处理
    architecture_enabled: group.architecture_enabled !== false
  }));
  snapshot.value = JSON.stringify(form);
  loaded.value = true;
}

/** 重新加载后，上次生成明细的结果、摘要的撤销都不再对应输入框里的内容 */
function forgetAssist() {
  if (draft.value?.phase !== "running") draft.value = null;
  for (const id of Object.keys(summaryUndo)) delete summaryUndo[id];
}

async function load() {
  if (busy.value || generating.value) return;
  loading.value = true;
  loadError.value = "";
  try {
    const res = await getClusterArchitectureConfig();
    applySettings(res.data);
    forgetAssist();
    // 旧的全局说明只在历史日志配置里；提供“复制”迁移，不自动覆盖
    try {
      const legacy = await getLogSourcesConfig();
      legacyArchitecture.value = legacy.data.architecture || "";
    } catch {
      legacyArchitecture.value = "";
    }
  } catch (reason) {
    loadError.value = errorText(reason, "读取网络架构说明失败");
  } finally {
    loading.value = false;
  }
}

function validate(): string {
  const seenEnv = new Map<string, string>();
  const seenId = new Set<string>();
  for (const [index, group] of form.groups.entries()) {
    const label = `第 ${index + 1} 套说明`;
    if (!group.id) return `${label}缺少 ID`;
    if (seenId.has(group.id)) return `${label}的 ID 重复`;
    seenId.add(group.id);
    if (!group.envs.length) return `${label}至少选择一个集群`;
    for (const env of group.envs) {
      if (seenEnv.has(env)) {
        return `集群 ${env} 已经绑定在说明 ${seenEnv.get(env)} 里；一个集群只能属于一套说明`;
      }
      seenEnv.set(env, group.name || group.id);
    }
    if (group.name.length > 50) return `${label}的名称最长 50 个字符`;
    if (group.summary.length > SUMMARY_MAX_LENGTH) {
      return `${label}的摘要最长 ${SUMMARY_MAX_LENGTH} 个字符`;
    }
    if (group.architecture.length > ARCHITECTURE_MAX_LENGTH) {
      return `${label}的正文最长 ${ARCHITECTURE_MAX_LENGTH} 个字符`;
    }
  }
  return "";
}

async function save() {
  if (busy.value || generating.value) return;
  const problem = validate();
  if (problem) {
    message(problem, { type: "warning" });
    return;
  }
  saving.value = true;
  try {
    const res = await saveClusterArchitectureConfig({
      enabled: form.enabled,
      groups: form.groups
    });
    applySettings(res.data);
    message("保存成功", { type: "success" });
  } catch (reason) {
    message(errorText(reason, "保存失败"), { type: "error" });
  } finally {
    saving.value = false;
  }
}

function addGroup() {
  form.groups.push(emptyGroup());
}

async function reset() {
  if (generating.value) return;
  if (dirty.value) {
    try {
      await ElMessageBox.confirm("有未保存的修改，是否放弃？", "未保存的修改", {
        confirmButtonText: "放弃修改",
        cancelButtonText: "继续编辑",
        type: "warning"
      });
    } catch {
      return;
    }
  }
  await load();
}

async function removeGroup(index: number) {
  const group = form.groups[index];
  if (!group) return;
  const label = group.name || group.id;
  try {
    await ElMessageBox.confirm(
      isGenerating(group)
        ? `「${label}」正在 AI 生成明细，删除会先停止生成。删除后它绑定的集群将不再有网络架构说明。`
        : `删除「${label}」？它绑定的集群将不再有网络架构说明。`,
      "删除说明",
      { type: "warning", confirmButtonText: "删除", cancelButtonText: "取消" }
    );
  } catch {
    return;
  }
  if (isGenerating(group)) stopDraft();
  if (draft.value?.groupId === group.id) draft.value = null;
  delete summaryUndo[group.id];
  const at = form.groups.indexOf(group);
  if (at >= 0) form.groups.splice(at, 1);
}

async function insertTemplate(group: ClusterArchitectureGroup) {
  if (isGenerating(group)) return;
  const template = architectureTemplate();
  if (!group.architecture.trim()) {
    group.architecture = template;
    return;
  }
  try {
    await ElMessageBox.confirm(
      "已经写了内容，示例会追加到末尾，改成实际的情况后再保存",
      "插入示例",
      { type: "info", confirmButtonText: "追加", cancelButtonText: "取消" }
    );
  } catch {
    return;
  }
  group.architecture = `${group.architecture.trim()}\n\n${template}`;
}

async function copyLegacy(group: ClusterArchitectureGroup) {
  if (isGenerating(group)) return;
  if (!legacyArchitecture.value.trim()) {
    message("历史日志里没有旧的网络架构说明", { type: "warning" });
    return;
  }
  if (group.architecture.trim()) {
    try {
      await ElMessageBox.confirm(
        "当前说明已有内容，旧的全局说明会覆盖它。建议先复制到空说明，再按集群拆分。",
        "从历史日志复制",
        { type: "warning", confirmButtonText: "覆盖", cancelButtonText: "取消" }
      );
    } catch {
      return;
    }
  }
  group.architecture = legacyArchitecture.value;
}

function updatedText(group: ClusterArchitectureGroup): string {
  if (!group.updated_at) return "尚未保存过";
  const who = group.updated_by || "-";
  const when = dayjs(group.updated_at).format("YYYY-MM-DD HH:mm:ss");
  return `上次修改：${who} · ${when}`;
}

// ---------------------------------------------------------------------------
// 摘要「AI 优化」
// ---------------------------------------------------------------------------
function optimizeReason(group: ClusterArchitectureGroup): string {
  return optimizeBlockedReason({
    summary: group.summary,
    architecture: group.architecture,
    generating: isGenerating(group)
  });
}

function canUndoSummary(group: ClusterArchitectureGroup): boolean {
  const undo = summaryUndo[group.id];
  return !!undo && group.summary === undo.after;
}

async function optimizeSummary(group: ClusterArchitectureGroup) {
  const id = group.id;
  if (optimizing[id] || optimizeReason(group)) return;
  const problem = lengthProblem(group);
  if (problem) {
    message(problem, { type: "warning" });
    return;
  }
  const before = group.summary;
  const controller = new AbortController();
  optimizeControllers.set(id, controller);
  optimizing[id] = true;
  try {
    const res = await optimizeArchitectureSummary(
      {
        summary: before,
        architecture: group.architecture,
        name: group.name,
        envs: [...group.envs]
      },
      controller.signal
    );
    // 优化期间摘要只读；重新加载过、说明被删了就不替换
    const target = findGroup(id);
    if (!target || target.summary !== before) return;
    const next = typeof res.summary === "string" ? res.summary.trim() : "";
    if (!next) {
      message("AI 没有返回摘要，稍后再试", { type: "error" });
      return;
    }
    if (next === before.trim()) {
      message("AI 认为摘要已经足够清楚，没有改动", { type: "info" });
      return;
    }
    target.summary = next;
    summaryUndo[id] = { before, after: next };
    message("摘要已优化，不满意可以点「撤销」", { type: "success" });
  } catch (reason) {
    // 离开页面时中止的不提示
    if (!controller.signal.aborted)
      message(aiErrorText(reason, "AI 优化失败"), { type: "error" });
  } finally {
    delete optimizing[id];
    if (optimizeControllers.get(id) === controller)
      optimizeControllers.delete(id);
  }
}

function undoSummary(group: ClusterArchitectureGroup) {
  if (!canUndoSummary(group)) return;
  group.summary = summaryUndo[group.id].before;
  delete summaryUndo[group.id];
}

// ---------------------------------------------------------------------------
// 「AI 生成明细」
// ---------------------------------------------------------------------------
function isGenerating(group: ClusterArchitectureGroup): boolean {
  return runningGroupId.value === group.id;
}

function draftReason(group: ClusterArchitectureGroup): string {
  return draftBlockedReason({
    envs: group.envs,
    saving: saving.value,
    runningGroupId: runningGroupId.value,
    groupId: group.id
  });
}

function readMode(): ArchitectureDraftMode {
  try {
    return storedMode(localStorage.getItem(DRAFT_MODE_STORAGE_KEY));
  } catch {
    return "quick";
  }
}

function rememberMode(mode: ArchitectureDraftMode) {
  try {
    localStorage.setItem(DRAFT_MODE_STORAGE_KEY, mode);
  } catch {
    // 浏览器禁用了存储：不记，下次默认快速分析
  }
}

function stopTick() {
  window.clearInterval(tickTimer);
  tickTimer = 0;
}

function startTick() {
  stopTick();
  tickTimer = window.setInterval(() => {
    const state = draft.value;
    if (!state || state.phase !== "running") {
      stopTick();
      return;
    }
    state.elapsedMs = Date.now() - state.startedAt;
  }, 1000);
}

function openDraftDialog(group: ClusterArchitectureGroup) {
  const reason = draftReason(group) || lengthProblem(group);
  if (reason) {
    message(reason, { type: "warning" });
    return;
  }
  draftDialog.groupId = group.id;
  draftDialog.mode = readMode();
  draftDialog.visible = true;
}

function confirmDraft() {
  const group = dialogGroup.value;
  if (!group) {
    draftDialog.visible = false;
    return;
  }
  const reason = draftReason(group) || lengthProblem(group);
  if (reason) {
    message(reason, { type: "warning" });
    return;
  }
  rememberMode(draftDialog.mode);
  draftDialog.visible = false;
  void startDraft(group, draftDialog.mode);
}

/** 结束这次生成（只处理一次）；失败 / 停止时什么都没生成就恢复原文 */
function settleDraft(
  state: DraftState,
  phase: Exclude<DraftPhase, "running">,
  error = ""
) {
  if (state.phase !== "running") return;
  state.phase = phase;
  state.error = error;
  state.elapsedMs = Date.now() - state.startedAt;
  if (draft.value === state) stopTick();
  if (phase !== "done" && !state.generated) {
    const group = findGroup(state.groupId);
    if (group && !group.architecture) group.architecture = state.original;
  }
}

function failDraft(state: DraftState, reason: string) {
  if (state.phase !== "running") return;
  settleDraft(state, "error", reason);
  message(`AI 生成明细失败：${reason}`, { type: "error", duration: 5000 });
}

function onDraftEvent(state: DraftState, event: ArchitectureDraftEvent) {
  // 停止、完成、出错之后到达的事件不再处理
  if (state.phase !== "running") return;
  if (event.type === "start") {
    state.source = event.data.source || "";
    state.model = event.data.model || "";
  } else if (event.type === "status") {
    const text =
      typeof event.data.text === "string" ? event.data.text.trim() : "";
    if (text) state.status = text;
  } else if (event.type === "delta") {
    const next = appendDelta(state.generated, event.data.text);
    if (next.truncated) state.truncated = true;
    if (next.text === state.generated) return;
    state.generated = next.text;
    const group = findGroup(state.groupId);
    if (group) group.architecture = next.text;
  } else if (event.type === "done") {
    state.truncated = state.truncated || event.data.truncated === true;
    state.notes = visibleNotes(event.data.notes, true).items;
    state.sources = event.data.sources ?? null;
    if (!state.generated) {
      failDraft(state, "AI 没有生成任何内容");
      return;
    }
    settleDraft(state, "done");
    message("网络架构明细已生成，请检查后保存", { type: "success" });
  } else if (event.type === "error") {
    failDraft(state, aiErrorText(event.data, "生成失败"));
  }
}

async function startDraft(
  group: ClusterArchitectureGroup,
  mode: ArchitectureDraftMode
) {
  const env = group.envs[0];
  if (!env || runningGroupId.value) return;
  const controller = new AbortController();
  draftController = controller;
  const original = group.architecture;
  const state = reactive<DraftState>({
    groupId: group.id,
    env,
    mode,
    phase: "running",
    status: "",
    source: "",
    model: "",
    startedAt: Date.now(),
    elapsedMs: 0,
    original,
    generated: "",
    truncated: false,
    notes: [],
    sources: null,
    error: "",
    notesExpanded: false
  });
  draft.value = state;
  // 原文已备份；正文清空后按 delta 追加
  group.architecture = "";
  startTick();
  try {
    await streamArchitectureDraft(
      {
        env,
        mode,
        summary: group.summary,
        architecture: original,
        name: group.name
      },
      controller.signal,
      event => {
        onDraftEvent(state, event);
        // 完成 / 出错后不再读后面的内容，连接马上释放
        if (state.phase !== "running") controller.abort();
      }
    );
  } catch (reason) {
    // 停止（含离开页面）时 phase 已经是 stopped，中止的错误不用管
    if (state.phase === "running")
      failDraft(state, aiErrorText(reason, "生成失败"));
  } finally {
    if (draftController === controller) draftController = null;
    if (state.phase === "running")
      failDraft(state, "连接中断：服务端没有返回完成结果");
  }
}

function stopDraft() {
  const state = draft.value;
  if (!state || state.phase !== "running") return;
  settleDraft(state, "stopped");
  draftController?.abort();
}

async function undoDraft() {
  const state = draft.value;
  if (!state || state.phase === "running" || !state.generated) return;
  const group = findGroup(state.groupId);
  if (!group) {
    draft.value = null;
    return;
  }
  if (group.architecture !== state.generated) {
    try {
      await ElMessageBox.confirm(
        "生成之后又改过正文，撤销会丢掉这些修改，恢复成生成前的内容。",
        "撤销生成",
        { type: "warning", confirmButtonText: "撤销", cancelButtonText: "取消" }
      );
    } catch {
      return;
    }
    if (draft.value !== state) return;
  }
  group.architecture = state.original;
  draft.value = null;
  message("已恢复生成前的内容", { type: "success" });
}

function toggleNotes() {
  if (draft.value) draft.value.notesExpanded = !draft.value.notesExpanded;
}

onMounted(load);

onBeforeUnmount(() => {
  stopDraft();
  stopTick();
  for (const controller of optimizeControllers.values()) controller.abort();
});
</script>

<template>
  <div v-loading="loading" class="cluster-architecture">
    <el-alert
      v-if="loadError"
      :title="loadError"
      type="error"
      show-icon
      :closable="false"
      class="page-alert"
    >
      <el-button size="small" @click="load">重试</el-button>
    </el-alert>

    <el-alert type="info" show-icon :closable="false" class="page-alert">
      <template #title>
        每个集群可以绑定一套网络架构说明；同一业务的生产 /
        测试环境架构一样时，可以共用一套。AI
        每轮会读这套说明的「摘要」；完整正文只在 AI 排查域名 / 路由 /
        连不上时按需读取，每套说明可以单独关闭正文（关闭后只传摘要）。
        说明可能过时，以实时查询为准。可以用「AI 生成明细」让 AI
        读取集群生成初稿，检查修改后保存。
      </template>
      <div class="alert-tip">
        不要填写密码、Token、Secret；摘要每轮会发给模型服务商，正文只在 AI
        按需读取时发送。
      </div>
    </el-alert>

    <el-card shadow="never" class="switch-card">
      <div class="switch-row">
        <div>
          <strong>启用网络架构说明</strong>
          <div class="hint">
            关闭后 AI 调用 <code>cluster_architecture</code> 会得到
            <code>not_configured</code>，但实时路由工具不受影响。
          </div>
          <div v-if="settings?.updated_at" class="hint">
            上次修改：{{ settings.updated_by || "-" }} ·
            {{ dayjs(settings.updated_at).format("YYYY-MM-DD HH:mm:ss") }}
          </div>
        </div>
        <el-switch v-model="form.enabled" :disabled="!loaded || saving" />
      </div>
    </el-card>

    <div class="toolbar">
      <div>
        <strong>说明列表</strong>
        <span class="hint inline">{{ overview }}</span>
      </div>
      <div class="toolbar-actions">
        <el-tag v-if="legacyArchitecture.trim()" type="info" effect="plain">
          历史日志里有一段旧说明，可在某套说明里点「从历史日志复制」
        </el-tag>
        <el-button
          type="primary"
          size="small"
          :disabled="!loaded || saving"
          @click="addGroup"
        >
          新增一套说明
        </el-button>
      </div>
    </div>

    <el-empty
      v-if="loaded && !form.groups.length"
      description="还没有网络架构说明。点击「新增一套说明」，选择适用集群并填写入口 / 网关 / 转发关系。"
    >
      <el-button type="primary" @click="addGroup">新增一套说明</el-button>
    </el-empty>

    <el-card
      v-for="(group, index) in form.groups"
      :key="group.id"
      shadow="never"
      class="group-card"
    >
      <template #header>
        <div class="group-header">
          <div class="group-title">
            <span class="group-index">{{ index + 1 }}</span>
            <el-input
              v-model="group.name"
              placeholder="名称（可选，例如：WMS 生产 / 测试）"
              maxlength="50"
              class="name-input"
            />
            <el-tag v-if="group.id" type="info" effect="plain">{{
              group.id
            }}</el-tag>
          </div>
          <div class="group-actions">
            <span class="hint inline">{{ updatedText(group) }}</span>
            <el-button
              size="small"
              :disabled="saving || isGenerating(group)"
              @click="insertTemplate(group)"
            >
              插入示例
            </el-button>
            <el-button
              v-if="legacyArchitecture.trim()"
              size="small"
              :disabled="saving || isGenerating(group)"
              @click="copyLegacy(group)"
            >
              从历史日志复制
            </el-button>
            <el-button
              size="small"
              type="danger"
              plain
              :disabled="saving"
              @click="removeGroup(index)"
            >
              删除
            </el-button>
          </div>
        </div>
      </template>

      <el-form label-position="top" class="group-form">
        <el-form-item label="适用集群（一套说明可以绑定多个集群）">
          <el-select
            v-model="group.envs"
            multiple
            filterable
            collapse-tags
            collapse-tags-tooltip
            placeholder="选择适用集群；同一业务的生产 / 测试环境可以一起选"
            class="cluster-select"
          >
            <el-option
              v-for="item in clusterOptions"
              :key="item.value"
              :value="item.value"
              :label="item.value"
            >
              <span>{{ item.value }}</span>
              <span v-if="item.aliases" class="cluster-aliases">{{
                item.aliases
              }}</span>
              <el-tag v-if="item.removed" type="danger" size="small"
                >已移除</el-tag
              >
              <el-tag
                v-else
                :type="item.online ? 'success' : 'info'"
                size="small"
              >
                {{ item.online ? "在线" : "离线" }}
              </el-tag>
            </el-option>
          </el-select>
        </el-form-item>

        <el-form-item label="摘要（AI 每轮会看到；不填取正文第一行）">
          <el-input
            v-model="group.summary"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 6 }"
            :maxlength="SUMMARY_MAX_LENGTH"
            show-word-limit
            :readonly="!!optimizing[group.id]"
            :placeholder="SUMMARY_PLACEHOLDER"
          />
          <div class="summary-tools">
            <el-tooltip
              :content="optimizeReason(group)"
              :disabled="!optimizeReason(group)"
              placement="top"
            >
              <span>
                <el-button
                  size="small"
                  :loading="!!optimizing[group.id]"
                  :disabled="!!optimizeReason(group)"
                  @click="optimizeSummary(group)"
                >
                  {{ optimizing[group.id] ? "优化中…" : "AI 优化" }}
                </el-button>
              </span>
            </el-tooltip>
            <el-button
              v-if="canUndoSummary(group)"
              size="small"
              link
              type="primary"
              @click="undoSummary(group)"
            >
              撤销
            </el-button>
            <span class="hint">
              用公共默认模型把摘要改写得更清楚精炼，保留域名、组件名等事实
            </span>
          </div>
        </el-form-item>

        <el-form-item label="网络架构说明（Markdown）">
          <div class="architecture-tools">
            <el-switch
              v-model="group.architecture_enabled"
              :disabled="isGenerating(group) || saving"
            />
            <span class="hint">
              {{
                group.architecture_enabled
                  ? "正文开启：AI 排查域名 / 路由 / 连不上时可按需读取完整说明"
                  : "正文关闭：AI 每轮只读摘要，不读取下面的正文"
              }}
            </span>
          </div>
          <div
            v-if="draftView && draftView.groupId === group.id"
            class="draft-status"
            :class="`is-${draftView.phase}`"
          >
            <div class="draft-line">
              <el-icon
                v-if="draftView.phase === 'running'"
                class="draft-icon is-loading"
              >
                <Loading />
              </el-icon>
              <el-icon
                v-else-if="draftView.phase === 'done'"
                class="draft-icon"
              >
                <CircleCheckFilled />
              </el-icon>
              <el-icon
                v-else-if="draftView.phase === 'error'"
                class="draft-icon"
              >
                <CircleCloseFilled />
              </el-icon>
              <el-icon v-else class="draft-icon"><WarningFilled /></el-icon>
              <span class="draft-text">{{ draftView.text }}</span>
              <el-tag size="small" type="info" effect="plain">{{
                draftView.mode
              }}</el-tag>
              <el-tag
                v-if="draftView.channel"
                size="small"
                type="info"
                effect="plain"
              >
                {{ draftView.channel }}
              </el-tag>
              <el-button
                v-if="draftView.canUndo"
                size="small"
                link
                type="primary"
                @click="undoDraft"
              >
                撤销生成
              </el-button>
            </div>
            <div v-if="draftView.truncated" class="draft-warning">
              {{ TRUNCATED_TEXT }}
            </div>
            <ul v-if="draftView.notes.length" class="draft-notes">
              <li v-for="(note, noteIndex) in draftView.notes" :key="noteIndex">
                {{ note }}
              </li>
            </ul>
            <el-button
              v-if="draftView.foldable"
              size="small"
              link
              type="primary"
              @click="toggleNotes"
            >
              {{
                draftView.expanded
                  ? "收起"
                  : `展开（还有 ${draftView.hiddenNotes} 条）`
              }}
            </el-button>
          </div>
          <MarkdownEditor
            v-model="group.architecture"
            :rows="14"
            :maxlength="ARCHITECTURE_MAX_LENGTH"
            :readonly="isGenerating(group)"
            :follow="isGenerating(group)"
            placeholder="写清楚：入口、网关、DNS/CLB/WAF、Service 转发关系、各层对应哪个日志源、哪些域名不属于本集群"
          >
            <template #actions>
              <el-button
                size="small"
                :disabled="saving || isGenerating(group)"
                @click="insertTemplate(group)"
              >
                插入示例
              </el-button>
              <el-button
                v-if="isGenerating(group)"
                size="small"
                type="danger"
                @click="stopDraft"
              >
                停止
              </el-button>
              <el-tooltip
                v-else
                :content="draftReason(group)"
                :disabled="!draftReason(group)"
                placement="top"
              >
                <span>
                  <el-button
                    size="small"
                    type="primary"
                    plain
                    :disabled="!!draftReason(group)"
                    @click="openDraftDialog(group)"
                  >
                    AI 生成明细
                  </el-button>
                </span>
              </el-tooltip>
            </template>
          </MarkdownEditor>
        </el-form-item>
      </el-form>
    </el-card>

    <el-affix v-if="loaded" position="bottom" :offset="0">
      <div class="save-bar">
        <el-button
          type="primary"
          :loading="saving"
          :disabled="!loaded || generating"
          @click="save"
        >
          保存
        </el-button>
        <el-button :disabled="busy || !dirty || generating" @click="reset"
          >重置</el-button
        >
        <el-tag v-if="dirty" type="warning" effect="plain"
          >有未保存的修改</el-tag
        >
        <el-tag v-if="generating" type="info" effect="plain">
          正在 AI 生成明细，完成或停止后才能保存
        </el-tag>
        <span class="hint inline">{{ overview }}</span>
      </div>
    </el-affix>

    <el-dialog
      v-model="draftDialog.visible"
      title="AI 生成网络架构明细"
      width="620px"
      append-to-body
    >
      <div v-if="dialogGroup" class="draft-dialog">
        <div class="dialog-field">
          <div class="dialog-label">分析集群</div>
          <div class="dialog-content">
            <div class="dialog-cluster">
              <strong>{{ dialogEnv }}</strong>
              <el-tag v-if="dialogCluster?.removed" type="danger" size="small"
                >已移除</el-tag
              >
              <el-tag
                v-else
                :type="dialogCluster?.online ? 'success' : 'info'"
                size="small"
              >
                {{ dialogCluster?.online ? "在线" : "离线" }}
              </el-tag>
              <span class="hint">适用集群里的第一个</span>
            </div>
            <div class="hint">
              Agent 在线时经 Agent 读取，Agent 不可用时用该集群的 AI
              Kubeconfig。
            </div>
          </div>
        </div>

        <div class="dialog-field">
          <div class="dialog-label">分析方式</div>
          <el-radio-group v-model="draftDialog.mode" class="mode-options">
            <el-radio value="quick" border class="mode-option">
              <span class="mode-title">快速分析（推荐）</span>
              <span class="mode-desc">
                按固定清单只读读取 Istio、Ingress、Service、工作负载、CoreDNS
                等，整理后一次生成。通常 1~3 分钟，用量可预估。
              </span>
            </el-radio>
            <el-radio value="deep" border class="mode-option">
              <span class="mode-title">深度分析</span>
              <span class="mode-desc">
                先读同样的清单，再由 AI
                自己决定深入查看哪些资源（例如工作负载的环境变量，用来推断服务间调用），然后撰写。更慢（通常
                3~10 分钟）、用量更高。
              </span>
            </el-radio>
          </el-radio-group>
        </div>

        <div class="dialog-field">
          <div class="dialog-label">摘要</div>
          <div class="dialog-content">
            <span v-if="dialogGroup.summary.trim()" class="hint">
              摘要会作为分析重点发给 AI
            </span>
            <span v-else class="warning-text">
              没有填写摘要：AI
              会自行判断重点。建议先写几句（入口、主要域名），生成得更准
            </span>
          </div>
        </div>

        <el-alert
          v-if="dialogGroup.architecture.trim()"
          type="warning"
          show-icon
          :closable="false"
          title="当前说明已有内容：原文会作为参考发给 AI（保留集群里查不到的人工信息），生成结果会替换输入框；完成后可以撤销。"
        />

        <div class="dialog-foot-hint">
          读到的集群资源和摘要会发给模型服务商，Secret
          不会读取，环境变量里的密码类值会打码。
        </div>
      </div>
      <template #footer>
        <el-button @click="draftDialog.visible = false">取消</el-button>
        <el-button type="primary" @click="confirmDraft">开始生成</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped lang="scss">
.cluster-architecture {
  max-width: 1280px;
  padding: 16px 16px 0;
}

.page-alert {
  margin-bottom: 12px;
}

.alert-tip {
  margin-top: 4px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.switch-card {
  margin-bottom: 12px;
}

.switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}

.hint {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.7;
}

.hint.inline {
  margin-left: 8px;
}

.toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin: 8px 0 12px;
}

.toolbar-actions {
  display: flex;
  gap: 8px;
  align-items: center;
}

.group-card {
  margin-bottom: 14px;
}

.group-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.group-title {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.group-index {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: var(--el-fill-color);
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.name-input {
  width: 280px;
}

.group-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.cluster-select {
  width: 100%;
}

.cluster-aliases {
  margin-left: 8px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.group-form {
  margin-top: 4px;
}

.summary-tools {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  width: 100%;
  margin-top: 6px;
  line-height: 1.6;
}

.architecture-tools {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  width: 100%;
  margin-bottom: 8px;
  line-height: 1.6;
}

.draft-status {
  width: 100%;
  padding: 6px 10px;
  margin-bottom: 8px;
  font-size: 13px;
  line-height: 1.6;
  background: var(--el-fill-color-light);
  border-radius: 4px;
}

.draft-line {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

.draft-icon {
  font-size: 16px;
  color: var(--el-color-primary);
}

.draft-status.is-done .draft-icon {
  color: var(--el-color-success);
}

.draft-status.is-error .draft-icon {
  color: var(--el-color-danger);
}

.draft-status.is-stopped .draft-icon {
  color: var(--el-color-warning);
}

.draft-text {
  min-width: 0;
  color: var(--el-text-color-primary);
  overflow-wrap: anywhere;
}

.draft-status.is-error .draft-text {
  color: var(--el-color-danger);
}

.draft-warning {
  margin-top: 4px;
  font-size: 12px;
  color: var(--el-color-warning);
}

.draft-notes {
  padding-left: 20px;
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--el-text-color-regular);
  list-style: disc;
}

.save-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 16px;
  background: var(--el-bg-color);
  border-top: 1px solid var(--el-border-color);
}

.draft-dialog {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.dialog-field {
  display: flex;
  gap: 12px;
  align-items: flex-start;
}

.dialog-label {
  flex: none;
  width: 64px;
  padding-top: 2px;
  font-weight: 600;
  color: var(--el-text-color-regular);
}

.dialog-content {
  flex: 1;
  min-width: 0;
  line-height: 1.7;
}

.dialog-cluster {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

.mode-options {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 8px;
  align-items: stretch;
  min-width: 0;
}

/* 带边框的单选框默认一行高 32px：改成可换行的选项卡片（多一层选择器，压过 .el-radio.is-bordered） */
.mode-options .mode-option {
  align-items: flex-start;
  width: 100%;
  height: auto;
  padding: 10px 12px;
  margin-right: 0;
  white-space: normal;
}

.mode-options .mode-option :deep(.el-radio__input) {
  margin-top: 4px;
}

.mode-options .mode-option :deep(.el-radio__label) {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding-left: 8px;
  line-height: 1.6;
}

.mode-title {
  font-size: 14px;
  color: var(--el-text-color-primary);
}

.mode-desc {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.warning-text {
  font-size: 12px;
  color: var(--el-color-warning);
}

.dialog-foot-hint {
  font-size: 12px;
  line-height: 1.7;
  color: var(--el-text-color-secondary);
}

@media (width <= 640px) {
  .cluster-architecture {
    padding: 12px 12px 0;
  }

  .name-input {
    width: 100%;
  }

  .group-header,
  .toolbar,
  .switch-row {
    align-items: flex-start;
    flex-direction: column;
  }
}
</style>
