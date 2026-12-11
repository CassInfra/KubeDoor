<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import { useMediaQuery } from "@vueuse/core";
import { ElMessage, ElMessageBox, ElNotification } from "element-plus";
import {
  ArrowDown,
  Close,
  QuestionFilled,
  Share
} from "@element-plus/icons-vue";
import { useAIStoreHook } from "@/store/modules/ai";
import { useUserStoreHook } from "@/store/modules/user";
import {
  AI_BATCH_DEFAULT_CONCURRENCY,
  CONTEXT_HINT_RATIO,
  aiActivity,
  aiActivityLabel,
  aiRoleLabel,
  canReplaceLastTurn,
  composerKey,
  contextShare,
  formatAIElapsed,
  formatAIStatus,
  formatJsonContent,
  isSteerMessage,
  isTerminalRun,
  lastQuestionIndex,
  mcpMissingReplyText,
  normalizeAIMessages,
  parseMcpRequest,
  prependInput,
  shareLink,
  steerNowStep,
  steerStatusText
} from "@/utils/ai";
import { copyText } from "@/utils/clipboard";
import {
  aiApi,
  type AIBatchMode,
  type AIBatchItem,
  type AIScope,
  type AIMessage,
  type AISession,
  type AISessionOrigin,
  type AIMemoryDraft
} from "@/api/ai";
import AIScopeSelector from "./AIScopeSelector.vue";
import AIProviderDialog from "./AIProviderDialog.vue";
import AIMcpDialog from "./AIMcpDialog.vue";
import AIToolGroup from "./AIToolGroup.vue";
import AIMarkdown from "./AIMarkdown.vue";
import AIMemoryDialog from "./AIMemoryDialog.vue";
import AIMemoryEditor from "./AIMemoryEditor.vue";
import AIMemoryAttachments from "./AIMemoryAttachments.vue";
import AIBrandAvatar from "./AIBrandAvatar.vue";
import AISessionExportDialog from "./AISessionExportDialog.vue";
import AISessionListExportDialog from "./AISessionListExportDialog.vue";
import AIMessageFeedback from "./AIMessageFeedback.vue";
import AISessionTags from "./AISessionTags.vue";
import AIShareDialog from "./AIShareDialog.vue";
import type { AITag } from "@/api/aiQuality";
import { getUsers } from "@/api/system";

const ai = useAIStoreHook();
const userStore = useUserStoreHook();
const mobile = useMediaQuery("(max-width: 760px)");
const providerVisible = ref(false);
const mcpVisible = ref(false);
const memoryVisible = ref(false);
const memoryEditorVisible = ref(false);
const memoryDraft = ref<AIMemoryDraft>({ title: "", content: "" });
let summaryGeneration = 0;
const showSessions = ref(false);
const input = ref("");
const operating = ref(false);
const scrollRef = ref<HTMLElement | null>(null);
const followBottom = ref(true);
const expandedToolGroups = ref(new Set<string>());
// —— 系统管理员视图 ——
// 全量列表和只读详情放在组件里，不经过 store：store 的会话操作（发送、分享、审批、删除）都只针对自己的会话
const allSessions = ref(false);
const isAdmin = computed(() => ai.bootstrap?.is_admin === true);
// 左上角问候：姓名（工号），您好！姓名来自用户 store，工号来自 AI bootstrap
const meUsername = computed(
  () => ai.bootstrap?.username || userStore.username || ""
);
const meName = computed(() => userStore.nickname || meUsername.value);
// 每次打开对话框异步生成一条运维 / 开发小技巧，不阻塞其它内容
const tipTypes = ["primary", "success", "warning", "danger", "info"] as const;
const opsTip = ref("");
const opsTipType = ref<(typeof tipTypes)[number]>("primary");
let opsTipGeneration = 0;
async function loadOpsTip() {
  const generation = ++opsTipGeneration;
  try {
    const tip = await ai.opsTip();
    if (generation !== opsTipGeneration || !ai.visible || !tip) return;
    opsTip.value = tip;
    opsTipType.value = tipTypes[Math.floor(Math.random() * tipTypes.length)];
  } catch {
    // 小技巧只是装饰，失败不影响对话框
  }
}
// 只有多选 / 批量执行权限且勾选了系统管理员视图，才允许 K8S 集群多选和独立会话执行
const canBatch = computed(
  () =>
    isAdmin.value &&
    ai.bootstrap?.multi_cluster_runs === true &&
    allSessions.value
);
const executionMode = ref<AIBatchMode>("shared");
const batchConcurrency = ref(AI_BATCH_DEFAULT_CONCURRENCY);
const batchPanelExpanded = ref(true);
const independentMode = computed(
  () =>
    canBatch.value &&
    !!ai.scope.envs?.length &&
    executionMode.value === "independent"
);
const targetsAvailable = computed(() =>
  (ai.scope.envs ?? [ai.scope.env]).every(env =>
    ai.bootstrap?.clusters.some(cluster => cluster.env === env)
  )
);
const batchFinishedCount = computed(
  () => ai.batchItems.filter(item => isTerminalRun(item.status)).length
);
const batchFailed = computed(() =>
  ai.batchItems.some(item => item.status === "failed")
);
const scopeLabel = (scope?: AIScope) =>
  scope?.envs?.length ? `${scope.envs.length} 个集群` : scope?.env;
/** 管理员在全量视图里的删除都是彻底删除（包括自己的会话）；没勾选时和普通用户一样软删除 */
const purgeTarget = computed(() => isAdmin.value && allSessions.value);
const allList = ref<AISession[]>([]);
const allLoading = ref(false);
const readOnlyActive = ref(false);
const readOnlySession = ref<AISession | null>(null);
const readOnlyMessages = ref<AIMessage[]>([]);
const readOnlyLoading = ref(false);
// 管理员全量视图里把用户名换成姓名；tooltip 仍显示工号
const userNames = ref<Record<string, string>>({});
let userNamesLoaded = false;
async function loadUserNames() {
  if (!isAdmin.value || userNamesLoaded) return;
  try {
    const res = await getUsers();
    userNames.value = Object.fromEntries(
      (res.data || []).map(user => [
        user.username.toLowerCase(),
        user.display_name || user.username
      ])
    );
    userNamesLoaded = true;
  } catch {
    // 取不到姓名时继续显示用户名
  }
}
const displayName = (username?: string) => {
  if (!username) return "";
  const name = userNames.value[username.toLowerCase()];
  if (name) return name;
  if (username === meUsername.value && meName.value) return meName.value;
  return username;
};
const userLabel = (username?: string) => {
  if (!username) return "未知";
  const name = displayName(username);
  return name === username ? username : `${name}（${username}）`;
};
let allGeneration = 0;
let readOnlyGeneration = 0;
/** 别人的会话，或已被软删除的会话（含自己的）：只能查看。已删除的本人会话详情也要带 all=1 才能打开 */
const isReadOnlySession = (session: AISession) =>
  !!session.deleted_at ||
  (!!session.username && session.username !== ai.bootstrap?.username);
const selectedSession = computed<AISession | undefined>(() =>
  readOnlyActive.value
    ? readOnlySession.value || undefined
    : ai.sessions.find(item => item.id === ai.sessionId)
);
// 模板里统一用这几个：只读视图读组件状态，自己的会话读 store
const viewSessionId = computed(() =>
  readOnlyActive.value ? readOnlySession.value?.id || "" : ai.sessionId
);
const viewMessages = computed(() =>
  readOnlyActive.value ? readOnlyMessages.value : ai.messages
);
const viewLoading = computed(() =>
  readOnlyActive.value ? readOnlyLoading.value : ai.sessionLoading
);
const viewReady = computed(() =>
  readOnlyActive.value ? !readOnlyLoading.value : ai.sessionReady
);
// 外部 MCP 的调用记录：只能查看和批准，不能继续提问
const currentIsMcp = computed(() =>
  readOnlyActive.value
    ? readOnlySession.value?.origin === "mcp"
    : ai.currentIsMcp
);
// 左下角「查看 MCP 请求」：会话列表、搜索、全量列表、导出都只向服务端要这一类
const mcpView = computed({
  get: () => ai.listOrigin === "mcp",
  set: value => void switchListOrigin(value ? "mcp" : "chat")
});
async function switchListOrigin(origin: AISessionOrigin) {
  await action(async () => {
    // 只读视图里的会话不一定属于新视图
    closeReadOnly();
    await ai.setListOrigin(origin);
  });
}
// MCP 调用记录的请求（{"operation","source","arguments"}）和旧格式的返回 JSON：只在 MCP 会话里解析
const mcpRequests = computed(() => {
  const map = new Map<string, ReturnType<typeof parseMcpRequest>>();
  if (!currentIsMcp.value) return map;
  for (const message of viewMessages.value)
    if (message.role === "user") {
      const parsed = parseMcpRequest(message.content);
      if (parsed) map.set(message.id, parsed);
    }
  return map;
});
const mcpResults = computed(() => {
  const map = new Map<string, string>();
  if (!currentIsMcp.value) return map;
  for (const message of viewMessages.value)
    if (message.role === "assistant") {
      const formatted = formatJsonContent(message.content);
      if (formatted) map.set(message.id, formatted);
    }
  return map;
});
const prettyJson = (value: unknown) => {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
};
// MCP 调用记录没有返回、也没有进行中的任务：说明原因（升级前的版本出错时不写结果）
const mcpMissingReply = computed(() => {
  if (!currentIsMcp.value || !viewReady.value) return "";
  const list = viewMessages.value;
  if (!list.length || list.some(message => message.role === "assistant"))
    return "";
  const session = readOnlyActive.value
    ? readOnlySession.value
    : ai.currentSession;
  if (!readOnlyActive.value && ai.busy) return "";
  const active = session?.active_run;
  if (active && typeof active === "object" && !isTerminalRun(active.status))
    return "";
  return mcpMissingReplyText(session?.last_run);
});
// 全量视图里自己新建的草稿不在服务端，放在最前面，新建会话后能立刻看到
const baseList = computed(() =>
  allSessions.value
    ? [...ai.sessions.filter(item => item.draft), ...allList.value]
    : ai.sessions
);
const exportVisible = ref(false);
const listExportVisible = ref(false);
const shareVisible = ref(false);
const maximized = ref(true);
const currentTags = computed<AITag[]>(
  () =>
    (readOnlyActive.value
      ? readOnlySession.value?.tags
      : ai.currentSession?.tags) || []
);
const currentTagSuggestions = computed<AITag[]>(
  () =>
    (readOnlyActive.value
      ? readOnlySession.value?.tag_suggestions
      : ai.currentSession?.tag_suggestions) || []
);
function updateTags(tags: AITag[]) {
  if (readOnlyActive.value && readOnlySession.value)
    readOnlySession.value = { ...readOnlySession.value, tags };
  else if (ai.currentSession) ai.currentSession.tags = tags;
}
const canExport = computed(
  () =>
    !!selectedSession.value &&
    !selectedSession.value.draft &&
    !operating.value &&
    (readOnlyActive.value ? !readOnlyLoading.value : ai.sessionReady)
);
const skillLabel = (name: string) =>
  ai.bootstrap?.skills.find(skill => (skill.id || skill.name) === name)?.name ||
  name;
const skillDescription = (name: string) =>
  ai.bootstrap?.skills.find(skill => (skill.id || skill.name) === name)
    ?.description || "使用此 Skill";
const role = (message: AIMessage) => aiRoleLabel(message.role);
// 普通用户自己的会话保持「你」；管理员全量视图和只读视图显示「姓名（工号）」
const messageRoleName = (message: AIMessage) => {
  if (message.role !== "user") return role(message).name;
  if (!isAdmin.value || (!readOnlyActive.value && !allSessions.value))
    return "你";
  return userLabel(
    readOnlyActive.value
      ? readOnlySession.value?.username
      : ai.bootstrap?.username
  );
};
// 上下文占用 = 最近一次请求的输入 ÷ 模型窗口；较大时提示新建会话
const contextPercent = computed(() => {
  const share = contextShare(ai.contextUsage);
  return share === null ? null : Math.floor(share * 100);
});
const contextLarge = computed(
  () => (contextShare(ai.contextUsage) ?? 0) >= CONTEXT_HINT_RATIO
);
// 和模型设置里的「K token」同一单位（1K = 1024）
const tokensText = (value = 0) =>
  value >= 1024 ? `${Math.round(value / 1024)}K` : String(value);
const contextTip = computed(() => {
  const usage = ai.contextUsage;
  if (!usage) return "";
  const hit = usage.input_tokens
    ? `；本轮输入命中缓存 ${Math.round(((usage.cache_read_tokens || 0) / usage.input_tokens) * 100)}%`
    : "";
  return (
    `最近一次请求输入 ${tokensText(usage.last_input_tokens)} token，模型窗口 ${tokensText(usage.max_input_tokens)} token${hit}。` +
    (contextLarge.value ? "上下文较大时回答更慢，可以新建会话重新开始；" : "") +
    "达到压缩阈值后会自动摘要较早的对话。"
  );
});
const canSend = computed(
  () =>
    !!input.value.trim() &&
    !ai.busy &&
    ai.sessionReady &&
    !operating.value &&
    !readOnlyActive.value &&
    !currentIsMcp.value &&
    ai.configured &&
    (!independentMode.value || !ai.batchRunning) &&
    targetsAvailable.value &&
    ai.bootstrap?.enabled
);
// 当前会话的任务还在跑：输入框发的是补充，AI 在当前这批工具调用结束后读取
const steering = computed(
  () => !readOnlyActive.value && ai.busy && ai.canSteer
);
const canSteerInput = computed(
  () => steering.value && !!input.value.trim() && !operating.value
);
const waitingApproval = computed(
  () => aiActivity(ai.activeRun?.status) === "waiting_approval"
);
const inputDisabled = computed(
  () =>
    readOnlyActive.value ||
    currentIsMcp.value ||
    (ai.busy && !steering.value) ||
    !ai.bootstrap?.enabled
);
const inputPlaceholder = computed(() => {
  if (readOnlyActive.value) return "只读会话：只能查看，不能发送消息";
  if (currentIsMcp.value)
    return "MCP 请求记录：只能查看和批准，不能在这里继续提问";
  if (steering.value)
    return waitingApproval.value
      ? "补充说明…（批准或拒绝后交给 AI）"
      : "补充说明或修正方向…（Enter 发送，AI 在当前工具调用结束后读取）";
  return "描述问题或操作要求…（Enter 发送，Shift + Enter 换行）";
});
/** 执行中补充：输入框清空，失败时放回；返回服务端是否收下了 */
async function steer() {
  if (!canSteerInput.value) return false;
  const text = input.value;
  input.value = "";
  followBottom.value = true;
  try {
    return await ai.sendSteer(text);
  } catch (reason) {
    input.value = prependInput(input.value, text);
    ElMessage.error(
      redact(
        reason instanceof Error ? reason.message : "补充发送失败，请稍后重试。"
      )
    );
    return false;
  }
}
// 排队区有等 AI 读取的补充：显示「立即发送」
const hasQueuedSteer = computed(() =>
  ai.queuedSteers.some(item => item.state === "queued")
);
// 立即发送的快捷键：Mac 上是 Cmd + Enter
const steerNowKey = /Mac|iPhone|iPad|iPod/i.test(navigator.userAgent)
  ? "⌘ + Enter"
  : "Ctrl + Enter";
/**
 * 立即发送（排队区按钮、Ctrl + Enter）：打断 AI 当前的工作，马上用排队的补充开始新一轮，不弹确认。
 * Ctrl + Enter 时输入框里的草稿先作为补充入队（同 Enter），服务端收下后再立即发送
 */
async function steerNow(withDraft: boolean) {
  if (!steering.value || operating.value || ai.steeringNow) return;
  const step = steerNowStep(withDraft ? input.value : "", ai.queuedSteers);
  if (!step) return;
  const runId = ai.activeRun?.id;
  // 草稿没被收下（失败时已放回输入框；本轮刚好结束时它会在收尾后发出）或期间换了任务：不再立即发送
  if (step === "enqueue" && (!(await steer()) || ai.activeRun?.id !== runId))
    return;
  if (!ai.canSteerNow) return;
  try {
    const notice = await ai.steerNow();
    if (notice) ElMessage.warning(redact(notice));
    followBottom.value = true;
    await scrollToBottom(true);
  } catch (reason) {
    ElMessage.error(
      redact(
        reason instanceof Error ? reason.message : "立即发送失败，请稍后重试。"
      )
    );
  }
}
/** 撤回还没交给 AI 的补充：内容放回输入框 */
async function withdrawSteer(id: string) {
  try {
    const content = await ai.withdrawSteer(id);
    if (content) input.value = prependInput(input.value, content);
  } catch (reason) {
    ElMessage.warning(
      redact(
        reason instanceof Error ? reason.message : "撤回失败，请稍后重试。"
      )
    );
  }
}
function restoreDropped(id: string) {
  const content = ai.takeDroppedSteer(id);
  if (content) input.value = prependInput(input.value, content);
}
function restoreToInput(text: string) {
  input.value = prependInput(input.value, text);
}
const runStatus = computed(() =>
  ai.activeRun ? formatAIStatus(ai.activeRun.status) : ""
);
const canSummarize = computed(
  () =>
    ai.configured &&
    ai.sessionReady &&
    !ai.busy &&
    !ai.summarizingMemory &&
    !operating.value &&
    !readOnlyActive.value &&
    !!ai.sessionId &&
    !selectedSession.value?.draft &&
    ai.messages.some(
      message => message.role === "assistant" && !!message.content.trim()
    )
);
watch(
  () => [ai.visible, ai.bootstrap?.username, ai.sessionId],
  () => {
    summaryGeneration++;
    memoryEditorVisible.value = false;
    memoryVisible.value = false;
    shareVisible.value = false;
    memoryDraft.value = { title: "", content: "" };
  }
);

async function summarize() {
  if (!canSummarize.value || readOnlyActive.value) return;
  const generation = summaryGeneration;
  const owner = ai.bootstrap?.username;
  const session = ai.sessionId;
  try {
    const draft = await ai.summarizeMemory();
    if (
      !draft ||
      generation !== summaryGeneration ||
      owner !== ai.bootstrap?.username ||
      session !== ai.sessionId ||
      !ai.visible
    )
      return;
    memoryDraft.value = {
      title: redact(draft.title),
      content: redact(draft.content)
    };
    memoryEditorVisible.value = true;
  } catch (reason) {
    if (generation === summaryGeneration && ai.visible)
      ElMessage.error(
        redact(
          reason instanceof Error
            ? reason.message
            : "会话总结失败，请稍后重试。"
        )
      );
  }
}

function handleMemoryCommand(command: string) {
  if (command === "summarize") void summarize();
  else if (command === "import") memoryVisible.value = true;
}
function toolGroupKeys(message: AIMessage) {
  // Cards retain their ID when later events add approval/action metadata.
  // Keep every card as an anchor so parallel history reordering is harmless.
  return (message.tools || []).map(tool => `${viewSessionId.value}:${tool.id}`);
}
function isToolGroupExpanded(message: AIMessage) {
  return toolGroupKeys(message).some(key => expandedToolGroups.value.has(key));
}
function setToolGroupExpanded(message: AIMessage, expanded: boolean) {
  for (const key of toolGroupKeys(message)) {
    if (expanded) expandedToolGroups.value.add(key);
    else expandedToolGroups.value.delete(key);
  }
  void scrollToBottom();
}

function redact(value: string) {
  return ai.provider.api_key
    ? value.split(ai.provider.api_key).join("[已隐藏]")
    : value;
}
function onScroll() {
  const element = scrollRef.value;
  if (element)
    followBottom.value =
      element.scrollHeight - element.scrollTop - element.clientHeight < 100;
}
async function scrollToBottom(force = false) {
  await nextTick();
  if (scrollRef.value && (force || followBottom.value))
    scrollRef.value.scrollTop = scrollRef.value.scrollHeight;
}
watch(
  () => ai.visible,
  value => {
    if (value) void scrollToBottom(true);
  }
);

async function action(work: () => Promise<unknown>) {
  if (operating.value) return;
  operating.value = true;
  try {
    await work();
  } catch (reason) {
    if (reason !== "cancel" && reason !== "close")
      ElMessage.error(
        redact(
          reason instanceof Error ? reason.message : "操作失败，请稍后重试。"
        )
      );
  } finally {
    operating.value = false;
  }
}
async function selectSession(session: AISession) {
  // 当前会话在跑也能切走：它在后台继续执行
  if (operating.value) return;
  showSessions.value = false;
  if (allSessions.value && isReadOnlySession(session)) {
    await openReadOnly(session);
    return;
  }
  closeReadOnly();
  try {
    await ai.selectSession(session.id);
    if (ai.sessionId !== session.id) return;
    followBottom.value = true;
    showSessions.value = false;
    await scrollToBottom(true);
  } catch (reason) {
    ElMessage.error(reason instanceof Error ? reason.message : "历史加载失败");
  }
}
/**
 * 打开他人 / 已删除的会话：只读。详情直接向服务端要（带 all=1），不进 store，
 * 这样不会触发连接 run、审批、分享状态这些只属于自己的会话的写操作
 */
async function openReadOnly(session: AISession) {
  void loadUserNames();
  const generation = ++readOnlyGeneration;
  readOnlyActive.value = true;
  readOnlySession.value = session;
  readOnlyMessages.value = [];
  readOnlyLoading.value = true;
  input.value = "";
  editing.value = false;
  followBottom.value = true;
  try {
    const detail = await aiApi.session(session.id, undefined, true, true);
    if (generation !== readOnlyGeneration) return;
    if (detail.id !== session.id)
      throw new Error("会话返回的标识不匹配，请刷新后重试。");
    readOnlySession.value = { ...session, ...detail };
    readOnlyMessages.value = normalizeAIMessages(detail.messages);
    await scrollToBottom(true);
  } catch (reason) {
    if (generation !== readOnlyGeneration) return;
    readOnlyActive.value = false;
    readOnlySession.value = null;
    ElMessage.error(reason instanceof Error ? reason.message : "会话加载失败");
  } finally {
    if (generation === readOnlyGeneration) readOnlyLoading.value = false;
  }
}
function closeReadOnly() {
  readOnlyGeneration++;
  readOnlyActive.value = false;
  readOnlySession.value = null;
  readOnlyMessages.value = [];
  readOnlyLoading.value = false;
}
/** 系统管理员的全量列表（含已删除）；失败只提示，不影响自己的列表 */
async function loadAllSessions() {
  const generation = ++allGeneration;
  allLoading.value = true;
  try {
    const result = await aiApi.sessions("", true, ai.listOrigin);
    if (generation !== allGeneration) return;
    allList.value = result.sessions || [];
  } catch (reason) {
    if (generation !== allGeneration) return;
    ElMessage.error(
      reason instanceof Error ? reason.message : "加载所有用户的会话失败"
    );
  } finally {
    if (generation === allGeneration) allLoading.value = false;
  }
}
async function newSession() {
  await action(async () => {
    closeReadOnly();
    await ai.createSession();
    input.value = "";
    showSessions.value = false;
  });
}
/** 按会话里第一条用户提问用 AI 重新生成名称；管理员在全量视图里也可以给其他用户的会话改名 */
async function updateTitle() {
  const session = selectedSession.value;
  if (!session || session.draft) return;
  const adminAll = isAdmin.value && allSessions.value;
  if (readOnlyActive.value && !adminAll) return;
  await action(async () => {
    const title = await ai.regenerateSessionTitle(session.id, adminAll);
    if (!title) return;
    if (readOnlyActive.value && readOnlySession.value?.id === session.id) {
      readOnlySession.value = { ...readOnlySession.value, title };
    } else if (ai.currentSession?.id === session.id) {
      ai.currentSession.title = title;
    }
    const listed = allList.value.find(item => item.id === session.id);
    if (listed) listed.title = title;
    if (searchResults.value) {
      const found = searchResults.value.find(item => item.id === session.id);
      if (found) found.title = title;
    }
    ElMessage.success("会话名称已更新。");
  });
}
/**
 * 删除当前会话：普通用户和管理员未开全量视图时软删除；管理员在「系统管理员视图」下
 * 删除（包括自己的会话）走 purge，彻底删除。
 */
async function remove() {
  const session = selectedSession.value;
  if (!session || readOnlyLoading.value) return;
  if (purgeTarget.value) {
    await purge(session);
    return;
  }
  await action(async () => {
    await ElMessageBox.confirm(`删除会话“${session.title}”？`, "删除会话", {
      type: "warning",
      confirmButtonText: "删除"
    });
    await ai.deleteSession(session.id);
  });
}
/**
 * 系统管理员在全量视图里删除（包括自己的会话）：彻底删除，一次确认。
 * 会话、消息、工具调用记录、运行记录都会从数据库删除，不可恢复
 */
async function purge(session: AISession) {
  await action(async () => {
    await ElMessageBox.confirm(
      `确定彻底删除会话“${session.title}”？会话、消息、工具调用记录、运行记录都会从数据库删除，且不可恢复。`,
      "彻底删除会话",
      {
        type: "warning",
        confirmButtonText: "彻底删除",
        cancelButtonText: "取消"
      }
    );
    await ai.purgeSession(session.id);
    allList.value = allList.value.filter(item => item.id !== session.id);
    if (searchResults.value)
      searchResults.value = searchResults.value.filter(
        item => item.id !== session.id
      );
    if (readOnlySession.value?.id === session.id) closeReadOnly();
    ElMessage.success("会话已彻底删除。");
  });
}
async function openBatchSession(item: AIBatchItem) {
  if (!item.sessionId) return;
  try {
    await ai.selectSession(item.sessionId);
    followBottom.value = true;
    await scrollToBottom(true);
  } catch (reason) {
    ElMessage.error(
      redact(reason instanceof Error ? reason.message : "打开批量会话失败")
    );
  }
}

function batchTagType(status: string) {
  if (status === "failed") return "danger";
  if (status === "completed") return "success";
  if (status === "waiting_approval") return "warning";
  if (status === "running") return "primary";
  return "info";
}

function batchStatusText(status: string) {
  if (status === "queued") return "排队中";
  if (status === "starting") return "提交中";
  return formatAIStatus(status);
}

async function send() {
  if (!canSend.value) return;
  if (independentMode.value && ai.scope.envs) {
    batchPanelExpanded.value = true;
    // 排队与状态刷新由 store 维护，界面可以继续切换会话处理审批。
    const started = ai.startBatch(
      ai.scope.envs,
      input.value,
      batchConcurrency.value
    );
    if (ai.batchRunning) input.value = "";
    void started.catch(reason =>
      ElMessage.error(
        redact(reason instanceof Error ? reason.message : "提交批量任务失败")
      )
    );
    return;
  }
  await action(async () => {
    const message = input.value;
    await ai.send(message, editing.value ? { replaceLast: true } : {});
    input.value = "";
    editing.value = false;
    followBottom.value = true;
    await scrollToBottom(true);
    if (allSessions.value) void loadAllSessions();
  });
}

// 会话搜索：按标题和消息内容，结果单独放，不打乱会话列表的刷新
const sessionQuery = ref("");
const searchResults = ref<AISession[] | null>(null);
const searching = ref(false);
let searchTimer: number | undefined;
let searchGeneration = 0;
async function runSearch() {
  const query = sessionQuery.value.trim();
  const generation = ++searchGeneration;
  if (!query) {
    searchResults.value = null;
    searching.value = false;
    return;
  }
  searching.value = true;
  try {
    // 全量视图下搜索所有用户的会话（含已删除）；对话和 MCP 请求按左下角的勾选分开
    const result = await aiApi.sessions(
      query,
      allSessions.value,
      ai.listOrigin
    );
    if (generation === searchGeneration)
      searchResults.value = result.sessions || [];
  } catch (reason) {
    if (generation !== searchGeneration) return;
    searchResults.value = [];
    ElMessage.error(reason instanceof Error ? reason.message : "搜索失败");
  } finally {
    if (generation === searchGeneration) searching.value = false;
  }
}
function scheduleSearch(immediate = false) {
  window.clearTimeout(searchTimer);
  searchGeneration++;
  if (immediate) {
    void runSearch();
    return;
  }
  searchTimer = window.setTimeout(() => void runSearch(), 300);
}
watch(sessionQuery, () => scheduleSearch());
watch(allSessions, async value => {
  if (value) {
    void loadUserNames();
    await loadAllSessions();
    if (sessionQuery.value.trim()) scheduleSearch(true);
    return;
  }
  // 回到自己的列表：丢掉全量数据和只读视图，store 里还记着上一个自己的会话
  allGeneration++;
  allLoading.value = false;
  allList.value = [];
  closeReadOnly();
  if (!ai.sessionId && ai.sessions.length && !ai.busy)
    void ai.selectSession(ai.sessions[0].id).catch(() => undefined);
  if (sessionQuery.value.trim()) scheduleSearch(true);
});
// 关掉系统管理员视图后只允许单选：把之前多选的集群收回成第一个
watch(
  [allSessions, () => ai.busy, () => ai.sessionReady],
  () => {
    if (allSessions.value) return;
    const envs = ai.scope.envs;
    if (!envs || envs.length <= 1) return;
    ai.changeScope({
      ...ai.scope,
      env: envs[0],
      envs: undefined,
      namespace: null,
      deployment: null,
      pod: null
    });
  },
  { immediate: true }
);
// 换账号后全量视图必须关掉（新账号不一定是管理员，也不能看上一个账号看过的会话）
watch(
  () => ai.bootstrap?.username,
  () => {
    allSessions.value = false;
    userNames.value = {};
    userNamesLoaded = false;
  }
);
// 页面带 ai_session 参数打开别人的会话链接等情况：store 切到了别的会话，离开只读视图
watch(
  () => ai.sessionId,
  (id, previous) => {
    if (readOnlyActive.value && id && id !== previous) closeReadOnly();
  }
);
watch(readOnlyActive, value => {
  if (value) shareVisible.value = false;
});
// 对话 / MCP 请求视图切换（勾选框、链接打开 MCP 调用记录、新建会话都会改）：全量列表和搜索结果跟着重新要
watch(
  () => ai.listOrigin,
  () => {
    if (allSessions.value) void loadAllSessions();
    if (sessionQuery.value.trim()) scheduleSearch(true);
  }
);
const listedSessions = computed(() => searchResults.value ?? baseList.value);
// 会话列表徽标：执行中 / 待批准（当前会话看事件流，其它会话看后台轮询，再退回列表快照）
const activityText = (session: AISession) => {
  const activity = ai.activityOf(session);
  return activity ? aiActivityLabel(activity) : "";
};
const sessionTitle = (session: AISession) =>
  `${session.title || "新会话"}${
    session.deleted_at
      ? `（已删除${session.username ? `，用户 ${session.username}` : ""}）`
      : session.public_shared
        ? "（公网分享中）"
        : session.shared
          ? "（内网分享中）"
          : ""
  }${allSessions.value && session.username ? ` · ${session.username}` : ""}`;

// 重新生成 / 编辑后重发：只针对最后一轮，服务端会再检查这一轮能不能替换。
// 执行中补充不算提问；这一轮有已经交给 AI 的补充时不能替换（会把补充丢掉）
const editing = ref(false);
const lastUser = computed(
  () => viewMessages.value[lastQuestionIndex(viewMessages.value)]
);
const lastAssistant = computed(() => {
  const last = viewMessages.value.at(-1);
  return last?.role === "assistant" ? last : undefined;
});
const canReplace = computed(
  () =>
    canReplaceLastTurn(viewMessages.value) &&
    !ai.busy &&
    ai.sessionReady &&
    !operating.value &&
    !readOnlyActive.value &&
    !currentIsMcp.value &&
    ai.configured &&
    !!ai.sessionId &&
    !selectedSession.value?.draft
);
function startEdit() {
  if (!lastUser.value) return;
  executionMode.value = "shared";
  editing.value = true;
  input.value = lastUser.value.content;
}
function cancelEdit() {
  editing.value = false;
  input.value = "";
}
async function regenerate() {
  if (readOnlyActive.value) return;
  await action(async () => {
    await ai.regenerate();
    followBottom.value = true;
    await scrollToBottom(true);
  });
}
watch(
  () => ai.sessionId,
  () => {
    executionMode.value = "shared";
    editing.value = false;
  }
);
// 页面上「问 AI」带来的问题放进输入框，由用户确认后发送；对话框是懒加载的，要立即检查一次
watch(
  () => ai.pendingInput,
  value => {
    if (!value) return;
    input.value = value;
    editing.value = false;
    ai.pendingInput = "";
  },
  { immediate: true }
);
// 本轮结束时没赶上的补充没能作为新一轮发出（会话已切换或发送失败）：放回输入框，已输入的内容保留在后面
watch(
  () => ai.restoredInput,
  value => {
    if (!value) return;
    input.value = prependInput(input.value, value);
    ai.restoredInput = "";
  },
  { immediate: true }
);
// 后台会话的提醒（结束、等待批准、自动批准）：点通知打开对话框并切到那个会话
watch(
  () => ai.notices.length,
  length => {
    if (!length) return;
    for (const notice of ai.takeNotices()) {
      ElNotification({
        title: "花折 AI",
        message: redact(notice.message),
        type: notice.type,
        position: "bottom-right",
        // 抬到输入区上方，不挡住「补充 / 停止 / 发送」按钮
        offset: 180,
        duration: 6000,
        onClick: () => void openNoticeSession(notice.sessionId)
      });
    }
  },
  { immediate: true }
);
async function openNoticeSession(id: string) {
  ai.visible = true;
  if (operating.value || (id === ai.sessionId && !readOnlyActive.value)) return;
  closeReadOnly();
  try {
    await ai.selectSession(id);
    followBottom.value = true;
    await scrollToBottom(true);
  } catch (reason) {
    ElMessage.error(
      redact(reason instanceof Error ? reason.message : "打开会话失败")
    );
  }
}
// Enter 发送 / 补充，Shift + Enter 换行；Ctrl + Enter（Mac 上 Cmd + Enter）在可补充时立即发送
function keydown(event: KeyboardEvent) {
  const key = composerKey(event, steering.value);
  if (!key) return;
  event.preventDefault();
  if (key === "steer-now") void steerNow(true);
  else void (steering.value ? steer() : send());
}
async function refresh() {
  await action(async () => {
    await ai.refreshBootstrap();
    await ai.refreshSessions();
    if (allSessions.value) await loadAllSessions();
    if (readOnlyActive.value && readOnlySession.value)
      await openReadOnly(readOnlySession.value);
    else if (ai.sessionId) await ai.selectSession(ai.sessionId);
  });
}
async function copy(message: AIMessage) {
  try {
    await navigator.clipboard.writeText(redact(message.content));
    ElMessage.success("已复制");
  } catch {
    ElMessage.warning("浏览器不允许复制，请手动选择文本。");
  }
}

// 会话分享：勾选框就是「正在分享」的开关；会话详情还没读到时按列表上的标记显示
const shareChecked = computed(() =>
  ai.shareCode !== undefined ? !!ai.shareCode : !!selectedSession.value?.shared
);
const canShare = computed(
  () =>
    !!selectedSession.value &&
    !selectedSession.value.draft &&
    !readOnlyActive.value &&
    ai.sessionReady &&
    !ai.sharing &&
    !operating.value
);
const canPublicShare = computed(
  () =>
    !!selectedSession.value &&
    !selectedSession.value.draft &&
    !readOnlyActive.value &&
    ai.sessionReady &&
    !ai.publishingPublic &&
    !operating.value
);
const publicShared = computed(() =>
  ai.publicShareUrl !== undefined
    ? !!ai.publicShareUrl
    : !!selectedSession.value?.public_shared
);
const anyShared = computed(() => shareChecked.value || publicShared.value);
const shareButtonDisabled = computed(
  () => !selectedSession.value || !!selectedSession.value.draft
);
const loginShareLink = computed(() =>
  ai.shareCode
    ? shareLink(window.location.origin, window.location.pathname, ai.shareCode)
    : ""
);
/** 全量列表和搜索结果不在 store 里，分享标记变了要在这里同步 */
function patchListed(id: string, patch: Partial<AISession>) {
  for (const list of [allList.value, searchResults.value]) {
    const item = list?.find(item => item.id === id);
    if (item) Object.assign(item, patch);
  }
}
async function copyShareLink(code = ai.shareCode) {
  if (!code) return;
  const link = shareLink(
    window.location.origin,
    window.location.pathname,
    code
  );
  if (await copyText(link)) {
    ElMessage.success("内网分享链接已复制，对方登录 KubeDoor 后即可查看。");
    return;
  }
  await ElMessageBox.alert(link, "内网分享链接（请手动复制）", {
    confirmButtonText: "知道了"
  }).catch(() => undefined);
}
async function toggleShare(value: string | number | boolean) {
  if (readOnlyActive.value) return;
  const id = ai.sessionId;
  await action(async () => {
    if (value) {
      await ElMessageBox.confirm(
        "开启后生成内网分享链接：拿到链接的登录用户都能看到这个会话的问答正文，工具调用的参数和结果只有对相应集群至少有只读权限的人能看到。之后的新消息也会同步给看链接的人；取消勾选后链接立即失效，再次开启会生成新链接。",
        "分享会话",
        {
          type: "warning",
          confirmButtonText: "开启分享",
          cancelButtonText: "取消"
        }
      );
    } else {
      await ElMessageBox.confirm(
        "关闭后内网分享链接立即失效，看链接的人不能再打开；再次开启会生成新链接。",
        "关闭分享",
        {
          type: "warning",
          confirmButtonText: "关闭分享",
          cancelButtonText: "取消"
        }
      );
    }
    const code = await ai.setShare(!!value);
    // 自己的列表由 store 更新；全量列表 / 搜索结果在这里跟着改
    patchListed(id, { shared: !!code });
    if (code) ElMessage.success("内网分享已开启，链接已生成。");
    else ElMessage.success("已关闭内网分享，原链接已失效。");
  });
}
async function copyPublicShareLink(url = ai.publicShareUrl) {
  if (!url) return;
  if (await copyText(url)) {
    ElMessage.success(
      "公网链接已复制；首次打开可能需要几十秒同步，任何拿到链接的人都能查看。"
    );
    return;
  }
  await ElMessageBox.alert(url, "公网分享链接（请手动复制）", {
    confirmButtonText: "知道了"
  }).catch(() => undefined);
}
async function publishPublicShare() {
  if (readOnlyActive.value) return;
  await action(async () => {
    // bootstrap 可能还是旧值：管理员刚在系统页配置完时，开启前再向服务端确认一次
    if (!ai.publicShareConfigured) await ai.refreshPublicShareConfigured();
    if (!ai.publicShareConfigured) {
      await ElMessageBox.alert(
        "管理员还没有配置公网分享，暂时不能开启。请管理员在「系统管理 → AI助手 → AI 公网分享」中完成 Cloudflare 配置。",
        "暂时无法开启公网分享",
        {
          type: "warning",
          confirmButtonText: "知道了"
        }
      ).catch(() => undefined);
      return;
    }
    await ElMessageBox.confirm(
      "将当前会话发布成公网快照：任何拿到链接的人都能打开，不需要登录 KubeDoor；只包含发布时的内容，之后的新消息不会同步；工具调用只显示名称，不能展开参数和结果；正文会自动脱敏密码、令牌、API Key、IP、邮箱、手机号等，集群名、命名空间等业务标识请自行确认可以公开。再次发布会生成新链接，旧链接失效。",
      "发布公网分享",
      {
        type: "warning",
        confirmButtonText: "发布并复制链接",
        cancelButtonText: "取消"
      }
    );
    await ai.publishPublicShare();
    patchListed(ai.sessionId, { public_shared: true });
    ElMessage.success("公网分享已开启，链接已生成。");
  });
}
async function unpublishPublicShare() {
  if (readOnlyActive.value) return;
  await action(async () => {
    await ElMessageBox.confirm(
      "取消后公网链接立即失效（Cloudflare 边缘节点可能需要最多一分钟同步），已经发布的内容不能再打开。",
      "取消公网分享",
      {
        type: "warning",
        confirmButtonText: "取消公网分享",
        cancelButtonText: "保留"
      }
    );
    await ai.unpublishPublicShare();
    patchListed(ai.sessionId, { public_shared: false });
    ElMessage.success("已取消公网分享，公网链接已失效。");
  });
}
const timestamp = (value?: string) => {
  if (!value) return "";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
};
// 只读会话里入库的工具可能还带着「待批准」快照，这里不允许批准 / 拒绝
const decide = (id: string, decision: "approve" | "reject") => {
  if (readOnlyActive.value) return Promise.resolve();
  return action(() => ai.decide(id, decision));
};
const canUpdateTitle = computed(
  () =>
    !!selectedSession.value &&
    !selectedSession.value.draft &&
    !readOnlyLoading.value &&
    !ai.busy &&
    !operating.value &&
    viewMessages.value.some(item => item.role === "user") &&
    (!readOnlyActive.value || (isAdmin.value && allSessions.value))
);
// 删除按钮：普通视图软删除；管理员全量视图里（自己的会话或只读的他人会话）彻底删除
const canDelete = computed(
  () =>
    !!selectedSession.value &&
    !selectedSession.value.draft &&
    !ai.busy &&
    !operating.value &&
    !readOnlyLoading.value &&
    (!readOnlyActive.value || isAdmin.value)
);
// 对话滚动跟着当前视图的消息走（只读会话用组件里的消息）
watch(
  () => [
    viewMessages.value.length,
    viewMessages.value.at(-1)?.content,
    viewMessages.value.at(-1)?.tools?.length,
    ai.pendingTools.length
  ],
  () => void scrollToBottom()
);
// 关掉弹框再打开时 store 会刷新自己的列表，全量列表也要跟着刷新
watch(
  () => ai.visible,
  value => {
    if (!value) {
      listExportVisible.value = false;
      opsTipGeneration++;
      return;
    }
    // AI 助手打开即最大化，不再提供手动还原按钮
    maximized.value = true;
    if (allSessions.value) void loadAllSessions();
    // 小技巧异步加载，不阻塞会话列表和对话内容
    void loadOpsTip();
  },
  { immediate: true }
);
</script>

<template>
  <el-dialog
    v-model="ai.visible"
    class="kubedoor-ai-dialog"
    width="90vw"
    top="2vh"
    :fullscreen="mobile || maximized"
    :show-close="false"
    append-to-body
    :close-on-click-modal="false"
    :close-on-press-escape="false"
  >
    <template #header>
      <div class="ai-header">
        <AIBrandAvatar :size="32" />
        <span class="ai-title">花折 AI</span>
        <span v-if="meName" class="ai-owner">
          <span class="ai-owner-name">{{ meName }}</span>
          <span
            v-if="meUsername && meUsername !== meName"
            class="ai-owner-account"
            >（{{ meUsername }}）</span
          ><span class="ai-owner-hello">，您好！</span>
        </span>
        <el-tag
          v-if="opsTip"
          class="ops-tip"
          :type="opsTipType"
          size="small"
          effect="light"
          round
          :title="opsTip"
        >
          <span class="ops-tip-icon">💡</span>
          <span class="ops-tip-text">{{ opsTip }}</span>
        </el-tag>
        <el-tag
          v-if="ai.scope.env && ai.readOnly"
          size="small"
          effect="plain"
          :title="`当前账号对集群 ${ai.scope.env} 是只读权限：可以查询，修改类操作按「权限与审批」的配置判断，没有权限的会被拒绝`"
          >只读</el-tag
        >
        <el-tooltip
          v-if="contextPercent !== null"
          :content="contextTip"
          placement="bottom"
        >
          <el-tag
            size="small"
            effect="plain"
            :type="contextLarge ? 'warning' : 'info'"
            >上下文 {{ contextPercent }}%</el-tag
          >
        </el-tooltip>
        <div class="header-actions">
          <el-button
            v-if="mobile"
            size="small"
            @click="showSessions = !showSessions"
            >会话</el-button
          >
          <el-checkbox
            v-model="ai.autoApprove"
            class="auto-approve"
            size="small"
            title="勾选后需要审批的操作（含高危命令）自动批准；按账号记在当前浏览器，外部 MCP 发起的操作仍要手动批准"
            >自动批准执行</el-checkbox
          >
          <el-button
            size="small"
            :disabled="operating || ai.loading"
            @click="refresh"
            >刷新</el-button
          >
          <el-button
            size="small"
            :disabled="!ai.bootstrap?.username"
            @click="providerVisible = true"
            >模型设置</el-button
          >
          <el-button
            size="small"
            :disabled="!ai.bootstrap?.username"
            title="接入自己的 MCP 服务，对话时 AI 可以按需调用"
            @click="mcpVisible = true"
            >MCP 管理{{
              ai.enabledMcpCount ? `（${ai.enabledMcpCount}）` : ""
            }}</el-button
          >
          <el-button
            class="dialog-tool"
            link
            :icon="Close"
            title="关闭"
            aria-label="关闭"
            @click="ai.visible = false"
          />
        </div>
      </div>
    </template>

    <div v-loading="ai.loading && !ai.bootstrap" class="ai-body">
      <el-alert
        v-if="ai.error"
        :title="redact(ai.error)"
        type="error"
        show-icon
        closable
        @close="ai.error = ''"
      />
      <el-alert
        v-if="ai.bootstrap && !ai.bootstrap.enabled"
        title="AI 服务未启用，请在服务端启用后重试。"
        type="info"
        :closable="false"
        show-icon
      />
      <div
        v-if="ai.bootstrap?.enabled"
        :class="['ai-workspace', { 'is-maximized': maximized && !mobile }]"
      >
        <aside :class="['session-sidebar', { 'mobile-open': showSessions }]">
          <el-button
            type="primary"
            plain
            :disabled="operating"
            class="new-session"
            title="当前会话在执行时也可以新建，它会在后台继续"
            @click="newSession"
            >＋ 新建会话</el-button
          >
          <el-input
            v-model="sessionQuery"
            class="session-search"
            size="small"
            clearable
            maxlength="100"
            placeholder="搜索标题或消息内容"
            aria-label="搜索会话"
          />
          <div v-loading="searching || allLoading" class="session-list">
            <button
              v-for="session in listedSessions"
              :key="session.id"
              :class="[
                'session-item',
                {
                  active: session.id === viewSessionId,
                  deleted: !!session.deleted_at
                }
              ]"
              :disabled="operating"
              :title="sessionTitle(session)"
              @click="selectSession(session)"
            >
              <span class="session-title-row">
                <span class="session-title"
                  ><span v-if="session.public_shared" aria-label="公网分享中"
                    >🌐 </span
                  ><span v-else-if="session.shared" aria-label="内网分享中"
                    >🔗 </span
                  >{{ session.title || "新会话" }}</span
                >
                <el-tag
                  v-if="activityText(session)"
                  class="activity-tag"
                  size="small"
                  :type="
                    ai.activityOf(session) === 'waiting_approval'
                      ? 'warning'
                      : 'primary'
                  "
                  effect="plain"
                  disable-transitions
                  >{{ activityText(session) }}</el-tag
                >
                <el-tag
                  v-if="session.deleted_at"
                  class="deleted-tag"
                  size="small"
                  type="info"
                  effect="plain"
                  disable-transitions
                  >已删除</el-tag
                >
              </span>
              <small v-if="session.snippet" class="session-snippet">{{
                redact(session.snippet)
              }}</small>
              <small>
                <template v-if="allSessions && session.username"
                  >{{ displayName(session.username) }} ·
                </template>
                <template v-if="session.draft">未发送</template>
                <template
                  v-else-if="session.id === viewSessionId && viewLoading"
                  >正在同步…</template
                >
                <template v-else>{{
                  timestamp(session.updated_at || session.created_at)
                }}</template>
              </small>
            </button>
            <p v-if="!listedSessions.length" class="sidebar-empty">
              {{
                searchResults
                  ? "没有找到相关的会话。"
                  : mcpView
                    ? "没有 MCP 请求记录。"
                    : allSessions
                      ? "没有找到会话。"
                      : "新建会话，开始处理集群问题。"
              }}
            </p>
          </div>
          <div class="session-actions">
            <el-button
              size="small"
              :disabled="!canUpdateTitle"
              title="根据第一条提问用 AI 重新生成名称"
              @click="updateTitle"
              >更新名称</el-button
            >
            <el-button
              size="small"
              :disabled="!ai.bootstrap?.username || operating"
              title="选择会话导出复盘包（一次最多 50 个）"
              @click="listExportVisible = true"
              >导出</el-button
            >
            <el-button
              size="small"
              type="danger"
              :disabled="!canDelete"
              :title="
                purgeTarget
                  ? '彻底删除：会话、消息、工具调用记录都从数据库删除，不可恢复'
                  : '删除当前会话'
              "
              @click="remove"
              >{{ purgeTarget ? "彻底删除" : "删除" }}</el-button
            >
          </div>
          <div class="sidebar-checks">
            <!-- 外部 MCP 客户端每调用一次花折 MCP 就有一条记录：默认不拉，勾上后只拉这一类（服务端过滤） -->
            <el-checkbox
              v-model="mcpView"
              class="mcp-view"
              size="small"
              :disabled="operating"
              title="只显示外部 MCP 客户端调用花折 MCP 的记录（每次调用一条）；不勾选时只显示对话"
              >查看 MCP 请求</el-checkbox
            >
            <!-- 系统管理员视图：含已软删除的会话；勾选后才能多选集群、批量执行和给他人会话改名 -->
            <el-checkbox
              v-if="isAdmin"
              v-model="allSessions"
              class="all-sessions"
              size="small"
              title="显示所有用户的会话（含已删除），并启用集群多选、批量执行和他人会话改名"
              >系统管理员视图</el-checkbox
            >
          </div>
        </aside>

        <main class="conversation">
          <el-alert
            v-if="readOnlyActive"
            class="readonly-alert"
            type="info"
            :closable="false"
            show-icon
          >
            <template #title>
              只读：这是用户
              {{ userLabel(readOnlySession?.username) }} 的会话<template
                v-if="readOnlySession?.deleted_at"
                >，该会话已被用户删除</template
              >。可以查看消息、展开工具调用、导出复盘包；不能发送、审批或分享。<template
                v-if="isAdmin && allSessions"
                >系统管理员可以更新名称或彻底删除。</template
              >
            </template>
          </el-alert>
          <el-alert
            v-else-if="currentIsMcp"
            class="readonly-alert"
            type="info"
            :closable="false"
            show-icon
            title="这是外部 MCP 客户端的调用记录（每次调用一条）。可以查看参数和结果；有待批准的操作时可以批准、拒绝或停止，不能在这里继续提问。"
          />
          <div v-else class="context-section">
            <AIScopeSelector
              v-model:execution-mode="executionMode"
              v-model:concurrency="batchConcurrency"
              :model-value="ai.scope"
              :clusters="ai.bootstrap.clusters"
              :multiple="canBatch"
              :execution-mode-locked="editing"
              :disabled="ai.busy || operating || !ai.sessionReady"
              @update:model-value="ai.changeScope"
            >
              <!-- Skills 和资源选择排在同一行 -->
              <label v-if="ai.bootstrap.skills.length" class="skill-field">
                <span class="skill-label">
                  Skills
                  <el-tooltip placement="top" :show-after="200">
                    <template #content>
                      <div class="skill-tooltip">
                        <div class="skill-tooltip-intro">
                          默认加载全部可用 Skill；选择后只加载选中的
                          Skill；取消全部仅保留内置 kubedoor-visual
                        </div>
                        <template v-if="ai.skillIds.length">
                          <div class="skill-tooltip-divider" />
                          <div class="skill-tooltip-list">
                            <div
                              v-for="id in ai.skillIds"
                              :key="id"
                              class="skill-tooltip-item"
                            >
                              <strong>{{ skillLabel(id) }}</strong>
                              <span>{{ skillDescription(id) }}</span>
                            </div>
                          </div>
                        </template>
                      </div>
                    </template>
                    <el-icon class="skill-help" aria-label="Skills 选择说明"
                      ><QuestionFilled
                    /></el-icon>
                  </el-tooltip>
                </span>
                <el-select
                  v-model="ai.skillIds"
                  multiple
                  collapse-tags
                  collapse-tags-tooltip
                  :disabled="ai.busy"
                  placeholder="默认全部，可取消"
                  aria-label="指定 Skills"
                >
                  <el-option
                    v-for="skill in ai.bootstrap.skills"
                    :key="skill.id || skill.name"
                    :value="skill.id || skill.name"
                    :label="skill.name"
                    :title="skill.description"
                  >
                    <span>{{ skill.name }}</span>
                  </el-option>
                </el-select>
              </label>
            </AIScopeSelector>
          </div>
          <div
            v-if="!readOnlyActive && ai.batchItems.length"
            class="batch-panel"
          >
            <div class="batch-panel__head">
              <span class="batch-panel__title">
                独立会话 · {{ batchFinishedCount }}/{{ ai.batchItems.length }}
                已结束
                <el-tag v-if="ai.batchRunning" size="small" type="warning">
                  执行中
                </el-tag>
                <el-tag v-else-if="batchFailed" size="small" type="danger">
                  有失败
                </el-tag>
              </span>
              <el-button
                link
                size="small"
                :aria-expanded="batchPanelExpanded"
                @click="batchPanelExpanded = !batchPanelExpanded"
              >
                {{ batchPanelExpanded ? "收起" : "展开" }}
              </el-button>
            </div>
            <p v-if="ai.batchPollError" class="batch-panel__tip" role="status">
              {{ ai.batchPollError }}
            </p>
            <div v-if="batchPanelExpanded" class="batch-list">
              <div
                v-for="item in ai.batchItems"
                :key="item.env"
                class="batch-row"
              >
                <el-tag
                  :type="batchTagType(item.status)"
                  size="small"
                  effect="plain"
                >
                  {{ batchStatusText(item.status) }}
                </el-tag>
                <span class="batch-row__env">{{ item.env }}</span>
                <el-button
                  link
                  type="primary"
                  size="small"
                  :disabled="!item.sessionId || item.status === 'starting'"
                  @click="openBatchSession(item)"
                >
                  {{ item.status === "waiting_approval" ? "去审批" : "查看" }}
                </el-button>
                <span v-if="item.error" class="batch-row__error">
                  {{ item.error }}
                </span>
                <span v-else-if="item.snippet" class="batch-row__snippet">
                  {{ item.snippet }}
                </span>
              </div>
            </div>
          </div>
          <div
            ref="scrollRef"
            v-loading="viewLoading && !viewMessages.length"
            class="message-list"
            role="log"
            aria-label="AI 对话"
            @scroll="onScroll"
          >
            <div v-if="!viewMessages.length" class="conversation-empty">
              <AIBrandAvatar class="empty-symbol" :size="52" />
              <h3>描述你要处理的 Kubernetes 问题</h3>
              <p>可以查询日志、分析资源、修改配置或排查 Istio 路由。</p>
              <p>
                {{
                  ai.autoApprove
                    ? "助手会选择合适的数据来源，需要审批的操作将自动批准执行。"
                    : "助手会选择合适的数据来源，需要审批的操作先展示给你批准。"
                }}
              </p>
              <p v-if="!ai.configured" class="model-missing">
                {{ ai.modelHint }}
              </p>
              <el-button
                v-if="!ai.configured"
                type="primary"
                @click="providerVisible = true"
                >配置模型</el-button
              >
            </div>
            <article
              v-for="message in viewMessages"
              :key="message.id"
              :class="[
                'chat-message',
                message.role === 'user' ? 'user-message' : 'assistant-message',
                { 'steer-dropped': message.steer_state === 'dropped' }
              ]"
            >
              <div class="message-heading">
                <span class="message-role"
                  ><span class="role-icon" aria-hidden="true">{{
                    role(message).icon
                  }}</span
                  >{{ messageRoleName(message) }}</span
                >
                <el-tag
                  v-if="isSteerMessage(message)"
                  size="small"
                  type="info"
                  effect="plain"
                  disable-transitions
                  :title="
                    message.steer_state === 'dropped'
                      ? '任务结束时还没交给 AI，AI 没有看到这条消息'
                      : 'AI 执行过程中补充的消息，在它当时的位置交给了 AI'
                  "
                  >{{
                    message.steer_state === "dropped" ? "未送达" : "补充"
                  }}</el-tag
                >
                <el-tag
                  v-if="message.scope?.env"
                  size="small"
                  effect="plain"
                  disable-transitions
                  :title="message.scope.envs?.join('、')"
                  >{{ scopeLabel(message.scope) }}</el-tag
                >
                <span v-if="message.scope?.namespace" class="message-scope">{{
                  message.scope.namespace
                }}</span>
                <span class="message-time">{{
                  timestamp(message.created_at)
                }}</span>
                <el-button
                  v-if="message.content"
                  link
                  size="small"
                  @click="copy(message)"
                  >复制</el-button
                >
                <el-button
                  v-if="canReplace && message === lastUser"
                  link
                  size="small"
                  title="修改这条消息并重新提问，替换上一轮的回答"
                  @click="startEdit"
                  >编辑</el-button
                >
                <el-button
                  v-if="canReplace && message === lastAssistant"
                  link
                  size="small"
                  title="用同样的问题重新回答，替换这一轮"
                  @click="regenerate"
                  >重新生成</el-button
                >
                <el-button
                  v-if="
                    message.steer_state === 'dropped' &&
                    !readOnlyActive &&
                    !currentIsMcp
                  "
                  link
                  size="small"
                  title="把这条没送达的补充放回输入框"
                  @click="restoreToInput(message.content)"
                  >放回输入框</el-button
                >
              </div>
              <AIMemoryAttachments
                v-if="message.memories?.length"
                :memories="message.memories"
                :secret="ai.provider.api_key"
              />
              <AIToolGroup
                v-if="message.tools?.length"
                :tools="message.tools"
                :expanded="isToolGroupExpanded(message)"
                :active="
                  !readOnlyActive && ai.busy && message === viewMessages.at(-1)
                "
                :ready="viewReady && !readOnlyActive"
                :deciding="readOnlyActive ? '' : ai.deciding"
                :readonly="readOnlyActive"
                :secret="ai.provider.api_key"
                @update:expanded="value => setToolGroupExpanded(message, value)"
                @decide="decide"
              />
              <AIMarkdown
                v-if="
                  message.content &&
                  message.role === 'assistant' &&
                  !mcpResults.has(message.id)
                "
                :content="redact(message.content)"
              />
              <!-- 旧版 MCP 调用记录把整段返回 JSON 放在正文：按 JSON 折叠显示，不当 Markdown 渲染 -->
              <details v-if="mcpResults.has(message.id)" class="mcp-json">
                <summary>返回结果</summary>
                <pre>{{ redact(mcpResults.get(message.id) || "") }}</pre>
              </details>
              <details
                v-if="
                  message.role === 'assistant' &&
                  message.reasoning &&
                  message.reasoning.length
                "
                class="message-reasoning"
              >
                <summary>思考过程（{{ message.reasoning.length }} 段）</summary>
                <p
                  v-for="(block, index) in message.reasoning"
                  :key="index"
                  class="message-reasoning-text"
                >
                  {{ redact(block.text) }}
                </p>
              </details>
              <div
                v-if="message.role === 'assistant' && message.content"
                class="message-footer"
              >
                <span
                  v-if="message.elapsed_ms != null"
                  class="message-duration"
                >
                  回复耗时 {{ formatAIElapsed(message.elapsed_ms) }}
                </span>
                <AIMessageFeedback
                  class="message-feedback"
                  :message-id="message.id"
                  :feedback="message.feedback ?? null"
                  :disabled="
                    readOnlyActive ||
                    (ai.busy && message === viewMessages.at(-1))
                  "
                  @update="value => (message.feedback = value)"
                />
              </div>
              <div v-else-if="mcpRequests.get(message.id)" class="mcp-request">
                <div class="mcp-request-head">
                  <span class="mcp-request-title"
                    >MCP 请求 ·
                    {{ mcpRequests.get(message.id)?.operation }}</span
                  >
                  <el-tag
                    v-if="mcpRequests.get(message.id)?.source"
                    size="small"
                    effect="plain"
                    disable-transitions
                    >{{ mcpRequests.get(message.id)?.source }}</el-tag
                  >
                </div>
                <details class="mcp-json">
                  <summary>参数</summary>
                  <pre>{{
                    redact(prettyJson(mcpRequests.get(message.id)?.arguments))
                  }}</pre>
                </details>
              </div>
              <div v-else-if="message.content" class="message-text">
                {{ redact(message.content) }}
              </div>
              <span
                v-else-if="
                  message.role === 'assistant' &&
                  !readOnlyActive &&
                  ai.busy &&
                  !message.tools?.length &&
                  message === viewMessages.at(-1)
                "
                class="thinking"
                >正在思考并检查集群…</span
              >
            </article>
            <p v-if="mcpMissingReply" class="mcp-missing">
              {{ redact(mcpMissingReply) }}
            </p>
          </div>

          <div class="composer">
            <div
              v-if="!readOnlyActive && ai.selectedMemories.length"
              class="selected-memories"
            >
              <span>下一轮引入：</span
              ><el-tag
                v-for="memory in ai.selectedMemories"
                :key="memory.id"
                :closable="!ai.busy"
                :title="redact(memory.title)"
                @close="ai.removeSelectedMemory(memory.id)"
                >{{ redact(memory.title) }}</el-tag
              >
            </div>
            <div v-if="editing" class="edit-notice">
              <span
                >正在修改上一条消息：发送后替换上一轮的问答（执行过修改操作的一轮不能替换）。</span
              >
              <el-button link size="small" @click="cancelEdit">取消</el-button>
            </div>
            <!-- 执行中补充：还没交给 AI 的排在这里，送达后进入对话；「立即发送」打断本轮，用它们开始新一轮 -->
            <div
              v-if="!readOnlyActive && ai.queuedSteers.length"
              class="steer-queue"
              aria-label="排队中的补充"
            >
              <div class="steer-list">
                <div
                  v-for="item in ai.queuedSteers"
                  :key="item.id"
                  :class="['steer-item', `is-${item.state}`]"
                >
                  <span class="steer-text" :title="redact(item.content)">{{
                    redact(item.content)
                  }}</span>
                  <span class="steer-state">{{
                    steerStatusText(item.state, ai.activeRun?.status)
                  }}</span>
                  <el-button
                    v-if="item.state === 'queued'"
                    link
                    size="small"
                    :disabled="ai.steeringNow"
                    title="撤回这条补充，内容放回输入框"
                    @click="withdrawSteer(item.id)"
                    >撤回</el-button
                  >
                  <el-button
                    v-else-if="item.state === 'dropped'"
                    link
                    size="small"
                    title="任务结束时还没交给 AI：放回输入框"
                    @click="restoreDropped(item.id)"
                    >放回输入框</el-button
                  >
                </div>
              </div>
              <el-button
                v-if="hasQueuedSteer"
                class="steer-now"
                type="primary"
                plain
                size="small"
                :loading="ai.steeringNow"
                :disabled="!ai.canSteerNow || operating"
                :title="`打断 AI 当前的工作，马上用排队的补充开始新一轮（${steerNowKey}）`"
                @click="steerNow(false)"
                >立即发送</el-button
              >
            </div>
            <div v-if="!readOnlyActive && !viewReady" class="stream-notice">
              正在核验会话状态，可继续输入或切换；核验完成后可发送和审批。
            </div>
            <div v-if="!readOnlyActive && ai.streamError" class="stream-notice">
              {{ redact(ai.streamError) }}
            </div>
            <div v-if="!readOnlyActive && ai.busy" class="run-notice">
              <span
                >{{ scopeLabel(ai.activeRun?.scope || ai.scope) }} ·
                {{ runStatus
                }}{{
                  ai.streamState === "reconnecting" ? " · 正在重连" : ""
                }}</span
              >
              <span class="run-hint">切换会话后在后台继续执行</span>
            </div>
            <el-input
              v-model="input"
              type="textarea"
              :autosize="{ minRows: 2, maxRows: 5 }"
              maxlength="30000"
              :placeholder="inputPlaceholder"
              :disabled="inputDisabled"
              @keydown="keydown"
            />
            <div class="composer-actions">
              <template v-if="!readOnlyActive">
                <!-- 颜色和模型设置里的滑块一致：统一全局模型绿色、自定义模型蓝色，没配置好用警告色 -->
                <span
                  :class="[
                    'model-status',
                    ai.configured ? `model-${ai.modelMode}` : 'model-unset'
                  ]"
                  :title="ai.modelLabel"
                  >{{ ai.modelLabel }}</span
                >
                <span
                  v-if="ai.selectedCluster && !ai.liveAvailable"
                  class="unavailable"
                  >可查询指标和历史数据，实时操作暂不可用</span
                >
              </template>
              <span v-else class="readonly-composer-hint"
                >只读查看中 · 可以导出复盘包</span
              >
              <AISessionTags
                v-if="selectedSession?.id && !selectedSession.draft"
                class="session-tags"
                :session-id="selectedSession.id"
                :tags="currentTags"
                :suggestions="currentTagSuggestions"
                :disabled="readOnlyActive"
                @update="updateTags"
              />
              <div class="memory-actions">
                <!-- 复盘：导出这次会话（含工具输出 / 提示词 / Skills / 工具目录）给编码 Agent 分析，所有者和管理员都能用 -->
                <el-button
                  class="review-button"
                  :disabled="!canExport"
                  title="导出会话复盘包（Markdown）：包含工具调用、当时的系统提示词、Skills 和工具目录，交给编码 Agent 分析并改进"
                  @click="exportVisible = true"
                  >复盘</el-button
                >
                <template v-if="!readOnlyActive">
                  <el-button
                    :class="['share-trigger', { 'is-shared': anyShared }]"
                    :disabled="shareButtonDisabled"
                    title="管理内网分享和公网分享"
                    @click="shareVisible = true"
                  >
                    <el-icon class="share-trigger-icon"><Share /></el-icon>
                    {{ anyShared ? "已分享" : "分享" }}
                  </el-button>
                  <el-dropdown
                    trigger="click"
                    placement="top"
                    @command="handleMemoryCommand"
                  >
                    <el-button class="memory-trigger">
                      记忆
                      <el-icon class="el-icon--right"><ArrowDown /></el-icon>
                    </el-button>
                    <template #dropdown>
                      <el-dropdown-menu>
                        <el-dropdown-item
                          command="summarize"
                          :disabled="!canSummarize"
                        >
                          {{ ai.summarizingMemory ? "总结中…" : "总结为记忆" }}
                        </el-dropdown-item>
                        <el-dropdown-item command="import">
                          引入记忆（{{ ai.selectedMemories.length }}）
                        </el-dropdown-item>
                      </el-dropdown-menu>
                    </template>
                  </el-dropdown>
                  <template v-if="ai.busy">
                    <el-button
                      v-if="steering"
                      type="primary"
                      :disabled="!canSteerInput"
                      :title="
                        waitingApproval
                          ? '补充交给 AI：批准或拒绝之后 AI 才读取'
                          : '补充交给 AI：当前这批工具调用结束后 AI 就会读取，不打断执行'
                      "
                      @click="steer"
                      >补充</el-button
                    >
                    <el-button
                      type="danger"
                      plain
                      :loading="ai.cancelling"
                      :disabled="!!ai.deciding || ai.steeringNow"
                      @click="action(() => ai.cancel())"
                      >停止</el-button
                    >
                  </template>
                  <el-button
                    v-else
                    type="primary"
                    :loading="ai.submitting || operating"
                    :disabled="!canSend"
                    @click="send"
                    >发送</el-button
                  >
                </template>
              </div>
            </div>
          </div>
        </main>
      </div>
    </div>
    <AIProviderDialog v-model="providerVisible" />
    <AIMcpDialog v-model="mcpVisible" />
    <AIMemoryDialog
      v-model="memoryVisible"
      :selected="ai.selectedMemories"
      :writable="ai.globalWritable"
      :busy="ai.busy || !ai.sessionReady"
      :owner="ai.bootstrap?.username || ''"
      :secret="ai.provider.api_key"
      @select="ai.setSelectedMemories"
      @deleted="ai.removeSelectedMemory"
    />
    <AIMemoryEditor
      v-model="memoryEditorVisible"
      :draft="memoryDraft"
      :writable="ai.globalWritable"
      :owner="ai.bootstrap?.username || ''"
      :secret="ai.provider.api_key"
      @saved="ElMessage.success('记忆已保存，可通过引入记忆选择。')"
    />
    <AIShareDialog
      v-model="shareVisible"
      :login-shared="shareChecked"
      :login-link="loginShareLink"
      :login-busy="ai.sharing"
      :login-disabled="!canShare"
      :public-shared="publicShared"
      :public-link="ai.publicShareUrl || ''"
      :public-busy="ai.publishingPublic"
      :public-disabled="!canPublicShare"
      :public-configured="ai.publicShareConfigured"
      @update:login-shared="toggleShare"
      @update:public-shared="
        value => (value ? publishPublicShare() : unpublishPublicShare())
      "
      @copy-login="copyShareLink()"
      @copy-public="copyPublicShareLink()"
      @update-public="publishPublicShare"
    />
    <AISessionExportDialog
      v-model="exportVisible"
      :session="selectedSession || null"
      :all="allSessions"
    />
    <AISessionListExportDialog
      v-model="listExportVisible"
      :all="allSessions"
      :origin="ai.listOrigin"
      :user-names="userNames"
      :current-name="meName"
      :current-username="meUsername"
    />
  </el-dialog>
</template>

<style lang="scss">
.kubedoor-ai-dialog {
  --el-dialog-padding-primary: 20px;

  display: flex;
  flex-direction: column;
  max-height: 96dvh;
  padding: 0 20px 12px;
  margin-bottom: 2vh;

  .el-dialog__body {
    display: flex;
    flex-direction: column;
    min-height: 0;
    padding: 0;
    overflow: hidden;
  }

  .el-dialog__header {
    flex-shrink: 0;
    padding: 6px 0;
    margin-right: 0;
  }

  &.is-fullscreen {
    max-height: 100dvh;
    margin: 0;
  }
}
</style>

<style scoped lang="scss">
.ai-header {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  min-height: 34px;
}

.dialog-tool {
  --el-button-hover-text-color: var(--el-text-color-secondary);
  --el-button-active-text-color: var(--el-text-color-secondary);

  width: 22px;
  height: 22px;
  padding: 0;
  margin: 0;
  font-size: 16px;
  color: var(--el-text-color-secondary);
  border: none;

  &:hover,
  &:focus {
    color: var(--el-text-color-secondary);
    background: var(--el-fill-color-light);
  }
}

// 标题用和头像同一套颜色的渐变字，颜色缓慢流动
.ai-title {
  font-size: 18px;
  font-weight: 700;
  color: transparent;
  letter-spacing: 1px;
  background: linear-gradient(
    90deg,
    #075bc6,
    #6341ce 30%,
    #b92789 55%,
    #6341ce 80%,
    #075bc6
  );
  background-clip: text;
  background-size: 300% 100%;
  animation: ai-title-flow 8s linear infinite;
}

:global(html.dark) .ai-title {
  background-image: linear-gradient(
    90deg,
    #5aa2ff,
    #a78bfa 30%,
    #f472b6 55%,
    #a78bfa 80%,
    #5aa2ff
  );
}

@keyframes ai-title-flow {
  to {
    background-position: 300% 0;
  }
}

@media (prefers-reduced-motion: reduce) {
  .ai-title {
    animation: none;
  }
}

.ai-owner {
  display: inline-flex;
  align-items: baseline;
  font-size: 13px;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
}

.ai-owner-name {
  font-size: 14px;
  font-weight: 700;
  color: transparent;
  letter-spacing: 0.3px;
  background: linear-gradient(
    120deg,
    var(--el-color-primary),
    var(--el-color-success)
  );
  background-clip: text;
}

.ai-owner-account {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.ai-owner-hello {
  font-size: 13px;
  color: var(--el-text-color-regular);
}

.ops-tip {
  display: inline-flex;
  align-items: center;
  max-width: min(520px, 60vw);
  height: 26px;
  padding: 0 10px;
  font-size: 12px;
  line-height: 24px;
  white-space: nowrap;
}

.ops-tip-icon {
  flex-shrink: 0;
  margin-right: 4px;
}

.ops-tip-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.header-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  // 桌面端靠 margin-left:auto 推到右侧；按钮换行时也保持右对齐
  justify-content: flex-end;
  margin-left: auto;
}

.header-actions .el-button + .el-button {
  margin-left: 0;
}

.ai-body {
  display: flex;
  flex-direction: column;
  min-height: 0;
}

.ai-body > .el-alert {
  margin-bottom: 12px;
}

.ai-workspace {
  display: flex;
  height: min(85dvh, 1000px);
  min-height: 0;
  border-top: 1px solid var(--el-border-color-lighter);
}

.ai-workspace.is-maximized {
  height: calc(100dvh - 62px);
}

.session-sidebar {
  display: flex;
  flex-shrink: 0;
  flex-direction: column;
  width: 212px;
  padding: 16px 12px 8px 0;
  border-right: 1px solid var(--el-border-color-lighter);
}

.new-session {
  width: 100%;
}

.session-search {
  margin-top: 10px;
}

.sidebar-checks {
  display: flex;
  flex-wrap: wrap;
  column-gap: 12px;
  margin-top: 8px;
}

.all-sessions,
.mcp-view {
  height: 28px;
  margin-right: 0;
}

.session-list {
  flex: 1;
  padding: 12px 0;
  overflow-y: auto;
}

.session-item {
  display: flex;
  flex-direction: column;
  gap: 6px;
  width: 100%;
  padding: 12px 10px;
  color: var(--el-text-color-primary);
  text-align: left;
  cursor: pointer;
  background: transparent;
  border: 0;
  border-radius: 6px;
}

.session-title-row {
  display: flex;
  gap: 6px;
  align-items: center;
  width: 100%;
  min-width: 0;
}

.session-title {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.deleted-tag,
.activity-tag {
  flex-shrink: 0;
  height: 18px;
  padding: 0 5px;
}

// 已删除的会话弱化，但仍可点击查看
.session-item.deleted {
  opacity: 0.6;
}

.session-item.deleted:hover,
.session-item.deleted.active {
  opacity: 1;
}

.session-item.deleted.active .session-title {
  color: var(--el-text-color-regular);
}

.session-item small {
  font-size: 10px;
  color: var(--el-text-color-secondary);
}

.session-item .session-snippet {
  display: -webkit-box;
  overflow: hidden;
  font-size: 11px;
  line-height: 1.5;
  -webkit-line-clamp: 2;
  overflow-wrap: anywhere;
  -webkit-box-orient: vertical;
}

.session-item:hover,
.session-item.active {
  background: var(--el-color-primary-light-9);
}

.session-item.active span {
  color: var(--el-color-primary);
}

.session-item:disabled {
  cursor: default;
  opacity: 0.7;
}

.session-actions {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 6px;
  padding-top: 10px;
  border-top: 1px solid var(--el-border-color-lighter);

  .el-button {
    width: 100%;
    min-width: 0;
    padding: 5px 4px;
    margin-left: 0;
    overflow: hidden;
    font-size: 12px;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
}

.sidebar-empty {
  margin-top: 12px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--el-text-color-secondary);
}

.conversation {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
}

.readonly-alert {
  border-radius: 0;
  border-right: 0;
  border-left: 0;
}

.readonly-composer-hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.context-section {
  padding: 14px 18px 12px;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.auto-approve {
  height: 24px;
  margin-right: 4px;
}

// Skills 放在资源选择那一行（AIScopeSelector 的插槽），字段名和下拉框同一行
.skill-field {
  display: flex;
  flex: 1.5 1 180px;
  gap: 8px;
  align-items: center;
  min-width: 0;

  .skill-label {
    display: flex;
    flex: 0 0 auto;
    gap: 4px;
    align-items: center;
    font-size: 12px;
    color: var(--el-text-color-regular);
    white-space: nowrap;
  }

  .el-select {
    flex: 1;
    width: auto;
    min-width: 0;
  }
}

.skill-help {
  color: var(--el-color-info);
  cursor: help;

  &:hover {
    color: var(--el-color-primary);
  }
}

.skill-tooltip {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-width: 320px;
}

.skill-tooltip-intro {
  line-height: 1.5;
}

.skill-tooltip-divider {
  height: 1px;
  margin: 2px 0;
  background: var(--el-border-color);
}

.skill-tooltip-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.skill-tooltip-item {
  display: flex;
  flex-direction: column;
  gap: 2px;

  strong {
    font-weight: 600;
  }

  span {
    line-height: 1.5;
    opacity: 0.75;
  }
}

// 系统管理员批量执行结果：每个集群一行，点「查看」切到那个会话
.batch-panel {
  padding: 10px 18px 12px;
  background: var(--el-fill-color-lighter);
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.batch-panel__head {
  display: flex;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
}

.batch-panel__title {
  display: flex;
  gap: 8px;
  align-items: center;
  font-weight: 600;
}

.batch-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 220px;
  margin-top: 8px;
  overflow-y: auto;
}

.batch-row {
  display: flex;
  gap: 8px;
  align-items: center;
  font-size: 13px;
}

.batch-row__env {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.batch-row__error,
.batch-row__snippet {
  min-width: 0;
  overflow: hidden;
  font-size: 12px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.batch-row__error {
  color: var(--el-color-danger);
}

.batch-row__snippet {
  color: var(--el-text-color-secondary);
}

.batch-panel__tip {
  margin: 8px 0 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.message-list {
  /* 图示最高占输出窗口的 80%，超过这个高度才在图示内部滚动 */
  --ai-visual-max-height: 80vh;

  flex: 1;
  min-height: 0;
  padding: 20px 18px;
  overflow-y: auto;
  overscroll-behavior: contain;

  @supports (height: 1cqh) {
    --ai-visual-max-height: 80cqh;

    container-type: size;
  }
}

.conversation-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 280px;
  color: var(--el-text-color-secondary);
  text-align: center;
}

.empty-symbol {
  margin-bottom: 8px;
}

.conversation-empty h3 {
  margin: 12px 0;
  font-size: 16px;
  color: var(--el-text-color-primary);
}

.conversation-empty p {
  margin: 4px 0;
  font-size: 13px;
  line-height: 1.7;
}

.conversation-empty .el-button {
  margin-top: 18px;
}

.chat-message {
  padding: 14px;
  margin-bottom: 22px;
  background: var(--el-fill-color-lighter);
  border-radius: 10px;
}

.user-message {
  background: var(--el-color-primary-light-9);
}

.message-heading {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin-bottom: 10px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.message-heading > span:first-child {
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.role-icon {
  margin-right: 4px;
  font-size: 14px;
  line-height: 1;
}

.message-time {
  margin-left: auto;
  font-size: 11px;
}

.message-reasoning {
  margin: 0 0 10px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  background: var(--el-fill-color-lighter);
}

.message-reasoning summary {
  padding: 6px 10px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  cursor: pointer;
  user-select: none;
}

.message-reasoning-text {
  margin: 0;
  padding: 0 10px 8px;
  font-size: 12px;
  line-height: 1.7;
  color: var(--el-text-color-secondary);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.message-text {
  font-size: 14px;
  line-height: 1.75;
  color: var(--el-text-color-primary);
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.thinking {
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.message-footer {
  display: flex;
  gap: 12px;
  align-items: flex-start;
  margin-top: 8px;
}

.message-footer :deep(.ai-feedback) {
  margin-top: 0;
}

.message-feedback {
  margin-left: auto;
}

.message-duration {
  display: inline-flex;
  align-items: center;
  min-height: 24px;
  font-size: 11px;
  line-height: 1.4;
  color: var(--el-text-color-secondary);
  font-variant-numeric: tabular-nums;
}

// 任务结束时还没交给 AI 的补充：弱化显示
.chat-message.steer-dropped {
  opacity: 0.6;
}

// 外部 MCP 调用记录：请求的操作名、来源和折叠的参数 / 旧格式返回 JSON
.mcp-request-head {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 6px;
}

.mcp-request-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.mcp-json {
  margin: 0 0 10px;
  background: var(--el-fill-color-lighter);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
}

.mcp-json summary {
  padding: 6px 10px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  cursor: pointer;
  user-select: none;
}

.mcp-json pre {
  max-height: 420px;
  padding: 0 10px 8px;
  margin: 0;
  overflow: auto;
  font-size: 12px;
  line-height: 1.6;
  color: var(--el-text-color-regular);
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.mcp-missing {
  font-size: 13px;
  color: var(--el-color-warning);
}

.composer {
  padding: 12px 18px 0;
  border-top: 1px solid var(--el-border-color-lighter);
}

.composer-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  align-items: center;
  margin-top: 10px;
}

.session-tags {
  min-width: 0;
}

.memory-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin-left: auto;
}

.memory-actions .el-button + .el-button {
  margin-left: 0;
}

.share-trigger {
  font-weight: 500;

  &.is-shared {
    color: var(--el-color-primary);
    background: var(--el-color-primary-light-9);
    border-color: var(--el-color-primary-light-5);

    &:hover,
    &:focus {
      color: var(--el-color-primary);
      background: var(--el-color-primary-light-8);
      border-color: var(--el-color-primary);
    }
  }
}

.share-trigger-icon {
  margin-right: 4px;
}

.model-missing {
  color: var(--el-color-warning);
}

.selected-memories {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  max-height: 96px;
  margin-bottom: 10px;
  overflow-y: auto;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.selected-memories :deep(.el-tag__content) {
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
}

.model-status {
  max-width: 40%;
  overflow: hidden;
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-secondary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

// 和模型设置里滑块的颜色一致
.model-wecom {
  color: var(--el-color-success);
}

.model-custom {
  color: var(--el-color-primary);
}

.model-unset {
  color: var(--el-color-warning);
}

.unavailable {
  font-size: 12px;
  color: var(--el-color-warning);
}

.stream-notice {
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--el-color-warning);
}

.edit-notice {
  display: flex;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--el-color-primary);
}

// 执行中补充的排队区：灰色小气泡，最多两行；「立即发送」在右下角，列表多了只滚动列表
.steer-queue {
  display: flex;
  gap: 8px;
  align-items: flex-end;
  margin-bottom: 10px;
}

.steer-list {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
  max-height: 150px;
  overflow-y: auto;
}

.steer-now {
  flex-shrink: 0;
}

.steer-item {
  display: flex;
  gap: 8px;
  align-items: center;
  padding: 6px 10px;
  font-size: 12px;
  color: var(--el-text-color-regular);
  background: var(--el-fill-color-light);
  border-radius: 8px;
}

.steer-text {
  display: -webkit-box;
  flex: 1;
  min-width: 0;
  overflow: hidden;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}

.steer-state {
  flex-shrink: 0;
  color: var(--el-text-color-secondary);
}

.steer-item.is-dropped .steer-state {
  color: var(--el-color-warning);
}

.run-notice {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
  font-size: 12px;
  color: var(--el-color-primary);
}

.run-hint {
  font-size: 11px;
  color: var(--el-text-color-secondary);
}

@media (width <= 860px) {
  .skill-field {
    flex: 1 1 calc(50% - 4px);
    max-width: none;
  }
}

@media (width <= 760px) {
  .ai-workspace {
    position: relative;
    height: calc(100dvh - 118px);
    min-height: 0;
  }

  .ai-title {
    font-size: 15px;
  }

  .header-actions {
    width: 100%;
    margin-left: 0;
  }

  .session-sidebar {
    position: absolute;
    inset: 0 auto 0 0;
    z-index: 2;
    display: none;
    width: 230px;
    padding: 12px;
    background: var(--el-bg-color);
    box-shadow: 4px 0 10px var(--el-border-color-lighter);
  }

  .session-sidebar.mobile-open {
    display: flex;
  }

  .batch-row {
    flex-wrap: wrap;
  }

  .batch-panel {
    padding: 10px 12px;
  }

  .context-section,
  .message-list,
  .composer {
    padding-right: 8px;
    padding-left: 8px;
  }

  .skill-field {
    flex-basis: 100%;
    max-width: none;
  }

  .chat-message {
    padding: 12px 10px;
  }

  .message-time {
    display: none;
  }

  .run-hint {
    display: none;
  }

  .memory-actions {
    justify-content: flex-end;
    width: 100%;
  }

  // 手机上操作按钮另起一行，模型名不用让出位置
  .model-status {
    max-width: 100%;
  }

  .selected-memories :deep(.el-tag__content) {
    max-width: 150px;
  }
}
</style>
