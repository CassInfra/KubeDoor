import { computed, ref, watch } from "vue";
import { defineStore } from "pinia";
import { store } from "@/store";
import {
  aiApi,
  streamAIEvents,
  AIRequestError,
  type AIBootstrap,
  type AIEvent,
  type AIMcpServer,
  type AIMemorySummary,
  type AIMessage,
  type AIProvider,
  type AIProviderMode,
  type AIProviderRequest,
  type AIBatchItem,
  type AIReasoningEffort,
  type AIRun,
  type AIScope,
  type AISession,
  type AISharedModel,
  type AIUsage
} from "@/api/ai";
import {
  AI_BATCH_DEFAULT_CONCURRENCY,
  AI_BATCH_MAX_CONCURRENCY,
  autoApproveStorageKey,
  effectiveProviderMode,
  isTerminalRun,
  newAIId,
  normalizeAIMessages,
  providerLabel,
  providerStorageKey,
  safeAIText,
  savedProviderMode
} from "@/utils/ai";

const emptyScope = (): AIScope => ({
  env: "",
  namespace: null,
  deployment: null,
  pod: null
});
const defaultProvider = (): AIProvider => ({
  base_url: "https://api.openai.com/v1",
  api_key: "",
  model: "",
  max_input_tokens: null,
  max_output_tokens: null,
  compression_ratio: null,
  reasoning_effort: null
});
/** 浏览器里保存的上下文设置：旧数据没有这些字段时为 null，由服务端按模型推断 */
const savedNumber = (value: unknown) =>
  typeof value === "number" && Number.isFinite(value) ? value : null;
const savedEffort = (value: unknown): AIReasoningEffort | null =>
  value === "off" || value === "low" || value === "high" || value === "max"
    ? value
    : null;
const errorText = (error: unknown) =>
  error instanceof Error ? error.message : "请求失败，请稍后重试。";

export const useAIStore = defineStore("kubedoor-ai", () => {
  const visible = ref(false);
  const mounted = ref(false);
  const loading = ref(false);
  const initialized = ref(false);
  const bootstrap = ref<AIBootstrap | null>(null);
  const provider = ref<AIProvider>(defaultProvider());
  /** 模型设置里保存过的选择；null 表示没选过，按 effectiveProviderMode 推断 */
  const providerMode = ref<AIProviderMode | null>(null);
  const sessions = ref<AISession[]>([]);
  const sessionId = ref("");
  const sessionLoading = ref(false);
  const sessionReady = ref(true);
  const messages = ref<AIMessage[]>([]);
  const scope = ref<AIScope>(emptyScope());
  const skillIds = ref<string[]>([]);
  /** 首次拿到 bootstrap 时全选一次；用户手动改过选择后不再重置 */
  const skillIdsInitialized = ref(false);
  const selectedMemories = ref<AIMemorySummary[]>([]);
  const summarizingMemory = ref(false);
  const autoApprove = ref(false);
  // 自动批准执行按账号记在浏览器里，刷新页面后保持。autoApproveOwner 是当前值属于哪个账号：
  // 换账号重置时先清空它，重置就不会冲掉上一个账号的选择；自动批准失败时关掉的也会记下来
  let autoApproveOwner = "";
  watch(
    autoApprove,
    value => {
      if (!autoApproveOwner) return;
      try {
        const key = autoApproveStorageKey(autoApproveOwner);
        if (value) localStorage.setItem(key, "1");
        else localStorage.removeItem(key);
      } catch {
        // 浏览器不让存时只在当前页面有效
      }
    },
    { flush: "sync" }
  );
  const savedAutoApprove = (username: string) => {
    try {
      return localStorage.getItem(autoApproveStorageKey(username)) === "1";
    } catch {
      return false;
    }
  };
  const activeRun = ref<AIRun | null>(null);
  /** 当前会话详情（含 tags / prompt_hash 等列表接口不返回的字段） */
  const currentSession = ref<AISession | null>(null);
  /** 当前会话最近一轮的用量（会话详情和 done 事件带回），用来显示上下文占用 */
  const contextUsage = ref<AIUsage | null>(null);
  /** 页面上「问 AI」预填的问题，对话框取走后清空 */
  const pendingInput = ref("");
  /** 当前账号自己接入的外部 MCP（MCP 管理）；按钮上显示启用的个数 */
  const mcpServers = ref<AIMcpServer[]>([]);
  const enabledMcpCount = computed(
    () => mcpServers.value.filter(item => item.enabled).length
  );
  /** 当前会话的分享码：undefined 表示还没读到会话详情，null 表示没有分享 */
  const shareCode = ref<string | null | undefined>(undefined);
  /** 正在开启 / 关闭分享 */
  const sharing = ref(false);
  /** 当前会话的公网分享地址（Cloudflare Workers）：undefined 表示还没读到会话详情，null 表示没有发布 */
  const publicShareUrl = ref<string | null | undefined>(undefined);
  const publicSharedAt = ref<string | null | undefined>(undefined);
  /** 正在发布 / 取消公网分享 */
  const publishingPublic = ref(false);
  /** 管理员是否已配置公网分享；旧版 AI 服务没有这个字段时按已配置处理，服务端仍会校验 */
  const publicShareConfigured = ref(true);
  let publicShareGeneration = 0;
  const submitting = ref(false);
  const deciding = ref("");
  const cancelling = ref(false);
  const error = ref("");
  const streamError = ref("");
  const streamState = ref("idle");
  const lastSeq = ref(0);
  /** 当前用户对某个集群的权限(系统管理员一律管理员;看不到的集群不在 bootstrap 里) */
  const clusterPermission = (env?: string) => {
    const global = bootstrap.value?.permission;
    if (global === "admin") return "admin";
    const cluster = bootstrap.value?.clusters.find(item => item.env === env);
    if (!cluster) return "none";
    // 旧版 AI 服务不返回集群级权限,按全局权限处理
    return (
      cluster.permission ??
      (global === "cluster_admin" ? "admin" : global === "rw" ? "rw" : "read")
    );
  };
  /** 当前会话所在集群是只读权限(只用于提示;能不能执行、要不要审批都由服务端按「权限与审批」判断) */
  const readOnly = computed(
    () =>
      clusterPermission(activeRun.value?.scope?.env || scope.value.env) ===
      "read"
  );
  /** 与集群无关的写操作(共享记忆)只看全局权限 */
  const globalWritable = computed(() =>
    ["admin", "cluster_admin", "rw"].includes(bootstrap.value?.permission ?? "")
  );
  /** 企微专用模型（bootstrap 带回，只读；旧版 AI 服务没有） */
  const sharedModel = computed<AISharedModel | null>(
    () => bootstrap.value?.shared_model ?? null
  );
  /** 实际使用的模型：模型设置里选过的优先，没选过默认企微专用模型 */
  const modelMode = computed<AIProviderMode>(() =>
    effectiveProviderMode(
      providerMode.value,
      !!sharedModel.value?.available,
      provider.value
    )
  );
  const configured = computed(() =>
    modelMode.value === "wecom"
      ? !!sharedModel.value?.available
      : !!provider.value.base_url.trim() && !!provider.value.model.trim()
  );
  /** 输入框下方显示的模型名 */
  const modelLabel = computed(() =>
    providerLabel(modelMode.value, sharedModel.value, provider.value)
  );
  /** 模型不可用时的提示 */
  const modelHint = computed(() =>
    modelMode.value === "wecom"
      ? "管理员还没有配置企微专用模型，请在「模型设置」里改用自定义模型。"
      : "请先在「模型设置」里填写模型的 Base URL 和模型名。"
  );
  /** 请求里带的模型参数：企微专用模型只传来源，API Key 由服务端取，不经过浏览器 */
  function requestProvider(): AIProviderRequest {
    return modelMode.value === "wecom"
      ? { source: "wecom" }
      : { ...provider.value };
  }
  const busy = computed(
    () =>
      submitting.value ||
      (!!activeRun.value && !isTerminalRun(activeRun.value.status))
  );
  const selectedCluster = computed(() =>
    bootstrap.value?.clusters.find(cluster => cluster.env === scope.value.env)
  );
  const clusterAvailable = computed(() => !!selectedCluster.value);
  const liveAvailable = computed(
    () =>
      !!selectedCluster.value &&
      (selectedCluster.value.online || selectedCluster.value.configured)
  );
  const pendingTools = computed(() =>
    messages.value
      .flatMap(message => message.tools || [])
      .filter(tool => tool.pending)
  );
  let streamController: AbortController | null = null;
  let streamGeneration = 0;
  let sessionController: AbortController | null = null;
  let sessionGeneration = 0;
  let listGeneration = 0;
  let submissionGeneration = 0;
  let summaryGeneration = 0;
  let shareGeneration = 0;
  // 每次开关分享成功加一：在这之前发出的会话详情请求带回的分享状态已经过时，不再采用
  let shareRevision = 0;
  const sessionCache = new Map<string, { data: AISession; weight: number }>();
  const draftScopes = new Map<string, AIScope>();
  const titleGenerations = new Map<string, number>();
  // Keep an asynchronously generated title visible while an older session
  // list response still contains the server's previous default title.
  const autoTitleOverrides = new Map<string, string>();
  const batchItems = ref<AIBatchItem[]>([]);
  const batchRunning = ref(false);
  const batchPollError = ref("");
  let batchController: AbortController | null = null;
  let owner = "";
  let assistantId = "";
  const approvalReady = ref(false);
  const autoApproving = ref(false);
  const approvalActionIds = new Set<string>();
  const settledActions = new Set<string>();
  let approvalGeneration = 0;
  let runStatusRevision = 0;
  let recoveredEventSeq = 0;
  const automaticPending = computed(() =>
    pendingTools.value.filter(
      tool =>
        tool.action_id &&
        approvalActionIds.has(tool.action_id) &&
        !settledActions.has(`${activeRun.value?.id}:${tool.action_id}`)
    )
  );

  function resetApprovalState() {
    approvalGeneration++;
    runStatusRevision++;
    approvalReady.value = false;
    approvalActionIds.clear();
    recoveredEventSeq = 0;
    autoApproving.value = false;
    deciding.value = "";
    cancelling.value = false;
  }

  // 自动批准不看集群权限:进入待审批的动作已经过服务端的权限检查,批准时服务端还会再复核;
  // 高危命令也一样自动批准(用户勾选了就是确认过)
  watch(
    () => [
      autoApprove.value,
      approvalReady.value,
      autoApproving.value,
      activeRun.value?.id,
      activeRun.value?.status,
      deciding.value,
      cancelling.value,
      automaticPending.value.map(tool => tool.action_id).join(",")
    ],
    () => void approveAutomatically()
  );

  async function approveAutomatically() {
    if (
      !autoApprove.value ||
      !approvalReady.value ||
      !sessionReady.value ||
      autoApproving.value ||
      deciding.value ||
      cancelling.value ||
      activeRun.value?.status !== "waiting_approval" ||
      // 外部 MCP 客户端发起的修改要人在浏览器链接里看过再批准：自动批准记在浏览器里之后，
      // 打开链接就会被直接批准，所以这类一律手动
      activeRun.value.origin === "mcp"
    )
      return;
    const actionId = automaticPending.value[0]?.action_id;
    if (!actionId) return;
    const runId = activeRun.value.id;
    const generation = approvalGeneration;
    const readyRevision = runStatusRevision;
    let submitted = false;
    const canContinue = () =>
      autoApprove.value &&
      sessionReady.value &&
      !cancelling.value &&
      !deciding.value &&
      generation === approvalGeneration &&
      activeRun.value?.id === runId &&
      activeRun.value.status === "waiting_approval" &&
      automaticPending.value.some(tool => tool.action_id === actionId);
    autoApproving.value = true;
    // An approval event arrives before the server has saved its checkpoint.
    // Consume one confirmed waiting status for each graph resume, even when
    // several parallel actions are visible in the tool group.
    approvalReady.value = false;
    try {
      const delays = [150, 300, 600, 1200];
      for (let attempt = 0; canContinue(); attempt++) {
        try {
          await decide(actionId, "approve");
          submitted = true;
          return;
        } catch (reason) {
          if (!canContinue()) return;
          if (
            reason instanceof AIRequestError &&
            reason.status === 409 &&
            ["run_active", "checkpoint_pending"].includes(reason.code || "") &&
            attempt < delays.length
          ) {
            await new Promise<void>(resolve =>
              window.setTimeout(resolve, delays[attempt])
            );
            continue;
          }
          autoApprove.value = false;
          error.value = `自动批准失败，已关闭自动批准，请查看工具操作：${errorText(reason)}`;
          return;
        }
      }
    } finally {
      if (
        !submitted &&
        generation === approvalGeneration &&
        readyRevision === runStatusRevision &&
        activeRun.value?.id === runId &&
        ["waiting_approval", "cancelling"].includes(activeRun.value.status)
      )
        approvalReady.value = true;
      if (generation === approvalGeneration) autoApproving.value = false;
    }
  }

  function resetForUser() {
    batchController?.abort();
    batchController = null;
    batchItems.value = [];
    batchRunning.value = false;
    batchPollError.value = "";
    sessionController?.abort();
    sessionGeneration++;
    listGeneration++;
    submissionGeneration++;
    summaryGeneration++;
    summarizingMemory.value = false;
    sessionCache.clear();
    draftScopes.clear();
    titleGenerations.clear();
    autoTitleOverrides.clear();
    sessionLoading.value = false;
    sessionReady.value = true;
    submitting.value = false;
    deciding.value = "";
    cancelling.value = false;
    autoApproving.value = false;
    streamController?.abort();
    streamGeneration++;
    resetApprovalState();
    // 先解除归属再清零：重置不能冲掉上一个账号记在浏览器里的选择
    autoApproveOwner = "";
    autoApprove.value = false;
    settledActions.clear();
    sessions.value = [];
    messages.value = [];
    sessionId.value = "";
    activeRun.value = null;
    scope.value = emptyScope();
    skillIds.value = [];
    skillIdsInitialized.value = false;
    selectedMemories.value = [];
    mcpServers.value = [];
    provider.value = defaultProvider();
    providerMode.value = null;
    shareGeneration++;
    shareRevision++;
    sharing.value = false;
    shareCode.value = undefined;
    publicShareUrl.value = undefined;
    publicSharedAt.value = undefined;
    publicShareGeneration++;
    publishingPublic.value = false;
    lastSeq.value = 0;
    assistantId = "";
    initialized.value = false;
  }

  function persistProvider(settings: AIProvider, mode: AIProviderMode) {
    if (!owner) throw new Error("尚未获取登录身份，请重试连接服务。");
    localStorage.setItem(
      providerStorageKey(owner),
      JSON.stringify({ ...settings, mode })
    );
    provider.value = settings;
    providerMode.value = mode;
  }

  /** 保存自定义模型并改用它 */
  function saveProvider(value: AIProvider) {
    persistProvider(
      {
        base_url: value.base_url.trim().replace(/\/+$/, ""),
        api_key: value.api_key.trim(),
        model: value.model.trim(),
        max_input_tokens: savedNumber(value.max_input_tokens),
        max_output_tokens: savedNumber(value.max_output_tokens),
        compression_ratio: savedNumber(value.compression_ratio),
        reasoning_effort: savedEffort(value.reasoning_effort)
      },
      "custom"
    );
  }

  /** 改用企微专用模型：浏览器里的自定义配置保留，切回自定义模型时还在 */
  function useSharedModel() {
    persistProvider({ ...provider.value }, "wecom");
  }

  /** 清除浏览器里的自定义配置和模型选择 */
  function forgetProvider() {
    if (owner) localStorage.removeItem(providerStorageKey(owner));
    provider.value = defaultProvider();
    providerMode.value = null;
  }

  async function refreshBootstrap() {
    const data = await aiApi.bootstrap();
    if (!data.username)
      throw new Error("AI 服务未收到登录身份，请检查认证代理配置。");
    if (owner !== data.username) {
      resetForUser();
      owner = data.username;
      // 读这个账号上次的「自动批准执行」，读完再认领归属，读取本身不会写回
      autoApprove.value = savedAutoApprove(owner);
      autoApproveOwner = owner;
      try {
        const saved = JSON.parse(
          localStorage.getItem(providerStorageKey(owner)) || "null"
        );
        if (saved && typeof saved === "object")
          providerMode.value = savedProviderMode(saved.mode);
        if (
          saved &&
          typeof saved.base_url === "string" &&
          typeof saved.model === "string"
        ) {
          provider.value = {
            base_url: saved.base_url,
            model: saved.model,
            api_key: saved.api_key || "",
            max_input_tokens: savedNumber(saved.max_input_tokens),
            max_output_tokens: savedNumber(saved.max_output_tokens),
            compression_ratio: savedNumber(saved.compression_ratio),
            reasoning_effort: savedEffort(saved.reasoning_effort)
          };
        }
      } catch {
        error.value = "浏览器中的模型配置无法读取，请重新配置。";
      }
    }
    bootstrap.value = {
      ...data,
      clusters: data.clusters || [],
      skills: data.skills || []
    };
    publicShareConfigured.value = data.public_share_configured !== false;
    if (!skillIdsInitialized.value) {
      skillIds.value = bootstrap.value.skills.map(
        skill => skill.id || skill.name
      );
      skillIdsInitialized.value = true;
    }
    if (
      !scope.value.env ||
      !data.clusters.some(item => item.env === scope.value.env)
    ) {
      const available = data.clusters.find(
        item => item.online || item.configured
      );
      scope.value = {
        ...emptyScope(),
        env: available?.env || data.clusters[0]?.env || ""
      };
    }
  }

  async function refreshSessions() {
    const generation = ++listGeneration;
    const username = owner;
    const result = await aiApi.sessions();
    if (generation !== listGeneration || username !== owner) return;
    const remote = (result.sessions || []).map(item => {
      const override = autoTitleOverrides.get(item.id);
      if (!override) return item;
      if (item.title === "新会话") return { ...item, title: override };
      if (item.title !== "新会话") autoTitleOverrides.delete(item.id);
      return item;
    });
    sessions.value = [...sessions.value.filter(item => item.draft), ...remote];
    const available = new Set(remote.map(item => item.id));
    for (const id of sessionCache.keys()) {
      if (!available.has(id) && id !== sessionId.value) sessionCache.delete(id);
    }
    for (const id of autoTitleOverrides.keys()) {
      if (!available.has(id) && id !== sessionId.value)
        autoTitleOverrides.delete(id);
    }
  }

  async function refreshMcpServers() {
    const username = owner;
    const result = await aiApi.mcpServers();
    if (username === owner) mcpServers.value = result.servers || [];
  }

  function upsertMcpServer(server: AIMcpServer) {
    const index = mcpServers.value.findIndex(item => item.id === server.id);
    if (index >= 0) mcpServers.value.splice(index, 1, server);
    else mcpServers.value.push(server);
  }

  function dropMcpServer(id: string) {
    mcpServers.value = mcpServers.value.filter(item => item.id !== id);
  }

  async function open(requestedSession?: string) {
    mounted.value = true;
    visible.value = true;
    if (loading.value) return;
    loading.value = true;
    error.value = "";
    try {
      const previousOwner = owner;
      const previousSelection = sessionGeneration;
      await refreshBootstrap();
      const selection =
        previousOwner !== owner ? sessionGeneration : previousSelection;
      if (!bootstrap.value.enabled) return;
      // 只用来在按钮上显示启用的 MCP 个数；旧版 AI 服务没有这个接口
      void refreshMcpServers().catch(() => undefined);
      await refreshSessions();
      if (selection !== sessionGeneration) {
        initialized.value = true;
        return;
      }
      if (requestedSession) {
        if (busy.value && requestedSession !== sessionId.value)
          throw new Error("当前会话正在执行，请先停止后再打开另一个会话。");
        if (!busy.value || requestedSession !== sessionId.value) {
          await selectSession(requestedSession);
        }
      } else if (!initialized.value && sessions.value.length) {
        await selectSession(sessions.value[0].id);
      } else if (sessionId.value && !busy.value) {
        // MCP clients can add pending actions while this dialog is closed.
        await selectSession(sessionId.value);
      }
      initialized.value = true;
    } catch (reason) {
      error.value = errorText(reason);
    } finally {
      loading.value = false;
    }
  }

  function recoverActions(run: AIRun) {
    for (const action of run.pending_actions || []) {
      if (action.action_id) approvalActionIds.add(String(action.action_id));
      upsertTool(
        action,
        "approval",
        `${run.id}:${String(action.action_id || newAIId())}`,
        true
      );
    }
  }

  function normalizedSession(data: AISession): AISession {
    return { ...data, messages: normalizeAIMessages(data.messages) };
  }

  function cacheSession(data: AISession) {
    sessionCache.delete(data.id);
    const history = data.messages || [];
    // Bound both entry count and total history size. A single huge conversation
    // stays visible but is not retained when the user switches away.
    if (history.length > 2000) return;
    const weight = history.reduce(
      (total, message) =>
        total +
        message.content.length +
        JSON.stringify(message.tools || []).length +
        JSON.stringify(message.memories || []).length,
      0
    );
    if (weight > 2000000) return;
    sessionCache.set(data.id, { data, weight });
    let total = [...sessionCache.values()].reduce(
      (sum, entry) => sum + entry.weight,
      0
    );
    while (sessionCache.size > 16 || total > 2000000) {
      const oldest = sessionCache.keys().next().value!;
      total -= sessionCache.get(oldest)!.weight;
      sessionCache.delete(oldest);
    }
  }

  function showHistory(data: AISession) {
    currentSession.value = data;
    messages.value = data.messages || [];
    contextUsage.value = data.usage ?? null;
    const lastScope = [...messages.value]
      .reverse()
      .find(message => message.scope)?.scope;
    if (lastScope) scope.value = JSON.parse(JSON.stringify(lastScope));
  }

  function beginSelection(id: string) {
    if (sessions.value.find(item => item.id === sessionId.value)?.draft)
      draftScopes.set(sessionId.value, JSON.parse(JSON.stringify(scope.value)));
    sessionController?.abort();
    sessionController = null;
    sessionGeneration++;
    summaryGeneration++;
    summarizingMemory.value = false;
    streamController?.abort();
    streamGeneration++;
    resetApprovalState();
    sessionId.value = id;
    selectedMemories.value = [];
    activeRun.value = null;
    currentSession.value = null;
    contextUsage.value = null;
    shareCode.value = undefined;
    publicShareUrl.value = undefined;
    publicSharedAt.value = undefined;
    assistantId = "";
    lastSeq.value = 0;
    streamState.value = "idle";
    streamError.value = "";
    error.value = "";
  }

  async function selectSession(id: string) {
    if (busy.value && id !== sessionId.value) return;
    beginSelection(id);
    const draft = sessions.value.find(item => item.id === id && item.draft);
    if (draft) {
      messages.value = [];
      shareCode.value = null;
      publicShareUrl.value = null;
      publicSharedAt.value = null;
      if (draftScopes.has(id))
        scope.value = JSON.parse(JSON.stringify(draftScopes.get(id)));
      sessionReady.value = true;
      sessionLoading.value = false;
      return;
    }
    const cached = sessionCache.get(id);
    if (cached) {
      sessionCache.delete(id);
      sessionCache.set(id, cached);
      showHistory(cached.data);
      shareCode.value = cached.data.share_code;
      publicShareUrl.value = cached.data.public_share_url ?? null;
      publicSharedAt.value = cached.data.public_shared_at ?? null;
    } else messages.value = [];
    sessionReady.value = false;
    sessionLoading.value = true;
    const generation = sessionGeneration;
    const username = owner;
    const revision = shareRevision;
    const controller = new AbortController();
    sessionController = controller;
    try {
      const response = await aiApi.session(id, controller.signal, false, true);
      if (
        generation !== sessionGeneration ||
        username !== owner ||
        controller.signal.aborted
      )
        return;
      if (response.id !== id)
        throw new Error("会话返回的标识不匹配，请刷新后重试。");
      const data = normalizedSession(response);
      currentSession.value = data;
      // 读取期间开关过分享：以开关的结果为准
      if (revision !== shareRevision && shareCode.value !== undefined)
        data.share_code = shareCode.value;
      cacheSession(data);
      showHistory(data);
      applyShare(id, data.share_code);
      publicShareUrl.value = data.public_share_url ?? null;
      publicSharedAt.value = data.public_shared_at ?? null;
      sessionReady.value = true;
      activeRun.value =
        typeof data.active_run === "string"
          ? { id: data.active_run, status: "running" }
          : data.active_run || null;
      if (activeRun.value && !isTerminalRun(activeRun.value.status)) {
        recoveredEventSeq = activeRun.value.event_seq || 0;
        if (activeRun.value.scope)
          scope.value = JSON.parse(JSON.stringify(activeRun.value.scope));
        const lastMessage = messages.value[messages.value.length - 1];
        if (lastMessage?.role === "assistant") assistantId = lastMessage.id;
        recoverActions(activeRun.value);
        approvalReady.value = activeRun.value.status === "waiting_approval";
        void connectRun(activeRun.value.id);
      }
    } catch (reason) {
      if (
        generation !== sessionGeneration ||
        controller.signal.aborted ||
        username !== owner
      )
        return;
      error.value = errorText(reason);
      throw reason;
    } finally {
      if (generation === sessionGeneration) {
        sessionLoading.value = false;
        sessionController = null;
      }
    }
  }

  async function createSession() {
    if (busy.value) return;
    const existing = sessions.value.find(item => item.draft);
    const created: AISession = existing || {
      id: `draft:${newAIId()}`,
      title: "新会话",
      created_at: new Date().toISOString(),
      draft: true
    };
    if (!existing) sessions.value.unshift(created);
    beginSelection(created.id);
    draftScopes.set(created.id, JSON.parse(JSON.stringify(scope.value)));
    messages.value = [];
    shareCode.value = null;
    publicShareUrl.value = null;
    publicSharedAt.value = null;
    sessionLoading.value = false;
    sessionReady.value = true;
    return created;
  }

  /** 记下会话的分享状态（会话详情或开关分享带回的）：列表上的标记、缓存和当前会话的分享码 */
  function applyShare(
    id: string,
    code: string | null | undefined,
    sharedAt?: string | null
  ) {
    // 旧版 AI 服务不返回分享状态
    if (code === undefined) return;
    const item = sessions.value.find(session => session.id === id);
    if (item) item.shared = !!code;
    const cached = sessionCache.get(id);
    if (cached) {
      cached.data.share_code = code;
      if (sharedAt !== undefined) cached.data.shared_at = sharedAt;
    }
    if (id === sessionId.value) shareCode.value = code;
  }

  /** 记下会话的公网分享状态（会话详情或发布 / 取消带回的） */
  function applyPublicShare(
    id: string,
    url: string | null | undefined,
    sharedAt?: string | null
  ) {
    if (url === undefined) return;
    const item = sessions.value.find(session => session.id === id);
    if (item) item.public_shared = !!url;
    const cached = sessionCache.get(id);
    if (cached) {
      cached.data.public_share_url = url;
      if (sharedAt !== undefined) cached.data.public_shared_at = sharedAt;
    }
    if (id === sessionId.value) {
      publicShareUrl.value = url;
      publicSharedAt.value = sharedAt ?? null;
    }
  }

  /** 分享前再确认一次管理员是否已配置公网分享，避免 bootstrap 里的旧值挡住刚配置好的账号 */
  async function refreshPublicShareConfigured() {
    const result = await aiApi.publicShareStatus();
    publicShareConfigured.value = !!result.configured;
  }

  /** 发布当前会话的公网快照（只有会话本人），返回公网地址 */
  async function publishPublicShare() {
    const id = sessionId.value;
    if (!id || sessions.value.some(item => item.id === id && item.draft))
      throw new Error("会话还没有发送过消息，不能分享。");
    if (!sessionReady.value) throw new Error("正在核验会话状态，请稍后再试。");
    if (!publicShareConfigured.value) await refreshPublicShareConfigured();
    if (!publicShareConfigured.value)
      throw new Error(
        "管理员还没有配置公网分享，暂时不能开启。请管理员在「系统管理 → AI助手 → AI 公网分享」中完成 Cloudflare 配置。"
      );
    if (publishingPublic.value)
      throw new Error("上一次公网分享还在处理，请稍候。");
    const username = owner;
    const current = id;
    const generation = ++publicShareGeneration;
    publishingPublic.value = true;
    try {
      const result = await aiApi.publishPublicShare(current);
      if (
        username !== owner ||
        current !== sessionId.value ||
        generation !== publicShareGeneration
      )
        return result;
      applyPublicShare(
        current,
        result.public_shared ? result.public_url : null,
        result.public_shared_at
      );
      return result;
    } finally {
      if (generation === publicShareGeneration) publishingPublic.value = false;
    }
  }

  /** 取消当前会话的公网分享，删除 Cloudflare 上的快照 */
  async function unpublishPublicShare() {
    const id = sessionId.value;
    if (!id) throw new Error("会话不存在。");
    if (publishingPublic.value)
      throw new Error("上一次公网分享还在处理，请稍候。");
    const username = owner;
    const current = id;
    const generation = ++publicShareGeneration;
    publishingPublic.value = true;
    try {
      const result = await aiApi.unpublishPublicShare(current);
      if (
        username !== owner ||
        current !== sessionId.value ||
        generation !== publicShareGeneration
      )
        return result;
      applyPublicShare(current, null, null);
      return result;
    } finally {
      if (generation === publicShareGeneration) publishingPublic.value = false;
    }
  }

  /** 开启 / 关闭当前会话的分享，返回分享码（关闭时为 null） */
  async function setShare(enabled: boolean) {
    const id = sessionId.value;
    if (!id || sessions.value.some(item => item.id === id && item.draft))
      throw new Error("会话还没有发送过消息，不能分享。");
    if (!sessionReady.value) throw new Error("正在核验会话状态，请稍后再试。");
    if (sharing.value) throw new Error("上一次分享操作还在处理，请稍候。");
    const username = owner;
    const generation = ++shareGeneration;
    sharing.value = true;
    try {
      const result = await aiApi.setShare(id, enabled);
      if (username !== owner || generation !== shareGeneration) return null;
      const code =
        result.shared && result.share_code ? result.share_code : null;
      // 在这之前发出的会话列表 / 详情请求带回的分享状态已经过时
      listGeneration++;
      shareRevision++;
      applyShare(id, code, code ? result.shared_at : null);
      return code;
    } finally {
      if (generation === shareGeneration) sharing.value = false;
    }
  }

  async function renameSession(id: string, title: string) {
    const session = sessions.value.find(item => item.id === id);
    const username = owner;
    titleGenerations.set(id, (titleGenerations.get(id) || 0) + 1);
    autoTitleOverrides.delete(id);
    if (!session?.draft) await aiApi.renameSession(id, title.trim());
    if (username !== owner) return;
    listGeneration++;
    if (session) session.title = title.trim();
    const cached = sessionCache.get(id);
    if (cached) cached.data.title = title.trim();
  }

  /** 接口成功后把会话从本地清掉；删的是当前会话就切到列表里的下一个 */
  async function forgetSession(id: string) {
    listGeneration++;
    sessionCache.delete(id);
    draftScopes.delete(id);
    titleGenerations.delete(id);
    autoTitleOverrides.delete(id);
    sessions.value = sessions.value.filter(item => item.id !== id);
    if (sessionId.value === id) {
      beginSelection("");
      sessionReady.value = true;
      sessionLoading.value = false;
      messages.value = [];
      resetApprovalState();
      activeRun.value = null;
      if (sessions.value.length) await selectSession(sessions.value[0].id);
    }
  }

  async function deleteSession(id: string) {
    if (busy.value) return;
    const username = owner;
    if (!sessions.value.find(item => item.id === id)?.draft)
      await aiApi.deleteSession(id);
    if (username !== owner) return;
    await forgetSession(id);
  }

  /** 管理员在全量视图里彻底删除（包括自己的会话）：真实删除，本地状态同样清掉 */
  async function purgeSession(id: string) {
    if (busy.value) return;
    const username = owner;
    await aiApi.purgeSession(id);
    if (username !== owner) return;
    await forgetSession(id);
  }

  function changeScope(value: AIScope) {
    if (busy.value || !sessionReady.value) return;
    scope.value = JSON.parse(JSON.stringify(value));
  }

  function setSelectedMemories(items: AIMemorySummary[]) {
    if (busy.value || !sessionReady.value)
      throw new Error("当前会话正在执行或核验状态，请稍后引入记忆。");
    const unique = [...new Map(items.map(item => [item.id, item])).values()];
    if (unique.length > 10) throw new Error("每轮最多引入 10 条记忆。");
    selectedMemories.value = unique.map(item => ({
      id: item.id,
      title: item.title,
      version: item.version,
      created_by: item.created_by,
      updated_by: item.updated_by,
      created_at: item.created_at,
      updated_at: item.updated_at
    }));
  }

  function removeSelectedMemory(id: string) {
    if (busy.value || !sessionReady.value) return;
    selectedMemories.value = selectedMemories.value.filter(
      item => item.id !== id
    );
  }

  async function summarizeMemory() {
    if (busy.value || !sessionReady.value || summarizingMemory.value)
      throw new Error("请结束当前轮次并完成会话状态核验后再总结。");
    if (
      !sessionId.value ||
      sessions.value.some(item => item.id === sessionId.value && item.draft)
    )
      throw new Error("当前会话没有可总结的已完成对话。");
    if (!configured.value) throw new Error(modelHint.value);
    const username = owner;
    const id = sessionId.value;
    const generation = sessionGeneration;
    const summary = ++summaryGeneration;
    summarizingMemory.value = true;
    try {
      const draft = await aiApi.summarizeMemory(id, requestProvider());
      if (
        username !== owner ||
        id !== sessionId.value ||
        generation !== sessionGeneration
      )
        throw new Error("会话已切换，请在当前会话重新生成记忆草稿。");
      return draft;
    } finally {
      if (summary === summaryGeneration) summarizingMemory.value = false;
    }
  }

  async function generateSessionTitle(
    id: string,
    message: string,
    username: string,
    generation: number,
    modelProvider: AIProviderRequest
  ) {
    try {
      const result = await aiApi.generateSessionTitle(
        id,
        message,
        modelProvider
      );
      if (
        username !== owner ||
        generation !== (titleGenerations.get(id) || 0) ||
        !result.generated
      )
        return;
      autoTitleOverrides.set(id, result.title);
      const session = sessions.value.find(item => item.id === id);
      if (session && session.title === "新会话") session.title = result.title;
      const cached = sessionCache.get(id);
      if (cached && cached.data.title === "新会话")
        cached.data.title = result.title;
    } catch {
      // Title generation is best effort and must never affect the active run.
    }
  }

  /** 按会话里第一条用户提问用 AI 重新生成标题，覆盖当前名称；all=true 时管理员可以改其他用户的会话 */
  async function regenerateSessionTitle(id: string, all = false) {
    const username = owner;
    // 取消可能还在路上的自动起名，避免它晚到后覆盖这次结果
    titleGenerations.set(id, (titleGenerations.get(id) || 0) + 1);
    const result = await aiApi.regenerateSessionTitle(
      id,
      requestProvider(),
      all
    );
    if (username !== owner || !result.generated) return null;
    autoTitleOverrides.delete(id);
    const session = sessions.value.find(item => item.id === id);
    if (session) session.title = result.title;
    const cached = sessionCache.get(id);
    if (cached) cached.data.title = result.title;
    if (sessionId.value === id && currentSession.value)
      currentSession.value.title = result.title;
    listGeneration++;
    return result.title;
  }

  /** 对话框打开时异步取一条运维 / 开发小技巧；失败不影响界面，由调用方忽略 */
  async function opsTip() {
    return (await aiApi.opsTip(requestProvider())).tip || "";
  }

  function assistantMessage(): AIMessage {
    let message = messages.value.find(item => item.id === assistantId);
    if (!message) {
      assistantId = newAIId();
      message = {
        id: assistantId,
        role: "assistant",
        content: "",
        scope: activeRun.value?.scope || { ...scope.value },
        tools: [],
        created_at: new Date().toISOString()
      };
      messages.value.push(message);
      // Work on Vue's reactive item, not the detached original object.
      message = messages.value[messages.value.length - 1];
    }
    return message;
  }

  function upsertTool(
    data: Record<string, any>,
    type: string,
    fallbackId: string,
    replayed = false
  ) {
    const tools = assistantMessage().tools!;
    const actionId = String(data.action_id || data.approval_id || "");
    const callId = String(data.tool_call_id || data.call_id || data.id || "");
    const name = String(data.name || data.tool_name || data.tool || "工具调用");
    let tool = tools.find(
      item =>
        (actionId && item.action_id === actionId) ||
        (callId && (item.tool_call_id === callId || item.id === callId))
    );
    if (!tool && type !== "tool_start") {
      tool = [...tools]
        .reverse()
        .find(
          item =>
            item.name === name &&
            (!actionId || !item.action_id) &&
            ["running", "pending", "waiting_approval"].includes(item.status)
        );
    }
    if (!tool) {
      tools.push({
        id: actionId || callId || fallbackId,
        name,
        status: "running"
      });
      tool = tools[tools.length - 1];
    }
    const result = data.result ?? data.output;
    const meta = result && typeof result === "object" ? result : {};
    Object.assign(tool, {
      name,
      ...(actionId ? { action_id: actionId } : {}),
      ...(callId ? { tool_call_id: callId } : {}),
      env:
        data.env ||
        data.cluster ||
        data.scope?.env ||
        tool.env ||
        activeRun.value?.scope?.env,
      namespace: data.namespace || data.scope?.namespace || tool.namespace,
      source: data.source || data.connector || meta.source || tool.source,
      observed_at:
        data.observed_at ||
        data.timestamp ||
        meta.observed_at ||
        meta.collected_at ||
        tool.observed_at,
      freshness: data.freshness || meta.freshness || tool.freshness,
      truncated: data.truncated ?? meta.truncated ?? tool.truncated,
      arguments: data.arguments ?? data.args ?? tool.arguments,
      command: data.command ?? tool.command,
      diff: data.diff ?? tool.diff,
      preview: data.preview ?? tool.preview
    });
    if (type === "tool_start") {
      if (actionId) settledActions.add(`${activeRun.value?.id}:${actionId}`);
      tool.pending = false;
      tool.status = "running";
    } else if (type === "approval") {
      if (settledActions.has(`${activeRun.value?.id}:${actionId}`)) return;
      if (replayed && !approvalActionIds.has(actionId)) return;
      if (actionId) approvalActionIds.add(actionId);
      tool.pending = true;
      tool.status = "waiting_approval";
      if (activeRun.value && !replayed)
        activeRun.value.status = "waiting_approval";
    } else if (type === "tool_result") {
      if (actionId) settledActions.add(`${activeRun.value?.id}:${actionId}`);
      tool.pending = false;
      tool.result = result ?? data;
      tool.error =
        typeof (data.error || meta.error) === "string"
          ? data.error || meta.error
          : (data.error || meta.error)?.message;
      tool.status =
        data.status ||
        (meta.error?.code === "outcome_unknown"
          ? "unknown"
          : data.error || meta.error || meta.success === false
            ? "failed"
            : "completed");
    }
  }

  function handleEvent(event: AIEvent) {
    if (event.seq && event.seq <= lastSeq.value) return;
    if (event.seq) lastSeq.value = event.seq;
    const replayed = event.seq > 0 && event.seq <= recoveredEventSeq;
    const data: Record<string, any> =
      typeof event.data === "string"
        ? { content: event.data }
        : event.data || {};
    if (event.type === "token") {
      assistantMessage().content += String(
        data.token ?? data.text ?? data.content ?? ""
      );
    } else if (event.type === "message") {
      if (data.content !== undefined)
        assistantMessage().content = safeAIText(data.content);
    } else if (event.type === "tool_start" || event.type === "tool_result") {
      upsertTool(data, event.type, `${activeRun.value?.id}:${event.seq}`);
    } else if (event.type === "approval") {
      for (const action of data.actions || data.pending_actions || [data]) {
        upsertTool(
          action,
          "approval",
          `${activeRun.value?.id}:${event.seq}`,
          replayed
        );
      }
    } else if (event.type === "status") {
      // Rebuild streamed content after session recovery without reusing the
      // snapshot's old waiting status to resume the graph a second time.
      if (replayed) return;
      runStatusRevision++;
      if (activeRun.value)
        activeRun.value.status = String(
          data.status || data.state || data.content || "running"
        );
      approvalReady.value = activeRun.value?.status === "waiting_approval";
      if (data.error) error.value = String(data.error);
    } else if (event.type === "error") {
      if (replayed) return;
      runStatusRevision++;
      approvalReady.value = false;
      error.value = String(
        data.message || data.error || data.content || "本轮执行失败。"
      );
      if (activeRun.value) activeRun.value.status = "failed";
    } else if (event.type === "done") {
      // 每轮结束带上这一轮的用量：最近一次输入 ÷ 模型窗口就是当前上下文占用
      if (data.usage && typeof data.usage === "object")
        contextUsage.value = data.usage as AIUsage;
      if (replayed) return;
      runStatusRevision++;
      approvalReady.value = false;
      if (activeRun.value)
        activeRun.value.status = String(data.status || "completed");
    }
  }

  async function connectRun(runId: string) {
    streamController?.abort();
    const generation = ++streamGeneration;
    const controller = new AbortController();
    streamController = controller;
    let attempts = 0;
    while (generation === streamGeneration && !controller.signal.aborted) {
      if (
        !activeRun.value ||
        activeRun.value.id !== runId ||
        isTerminalRun(activeRun.value.status)
      )
        break;
      streamState.value = attempts ? "reconnecting" : "connecting";
      try {
        await streamAIEvents(runId, lastSeq.value, controller.signal, event => {
          if (generation !== streamGeneration) return;
          streamState.value = "connected";
          streamError.value = "";
          attempts = 0;
          handleEvent(event);
          if (activeRun.value && isTerminalRun(activeRun.value.status))
            controller.abort();
        });
      } catch (reason) {
        if (controller.signal.aborted || generation !== streamGeneration) break;
        if (
          reason instanceof AIRequestError &&
          [401, 403, 404, 410].includes(reason.status)
        ) {
          streamError.value = `${errorText(reason)}；请刷新会话状态。`;
          streamState.value = "disconnected";
          break;
        }
        streamError.value =
          "流连接已断开，正在恢复进度。已提交的操作不会重复发送。";
      }
      if (activeRun.value && isTerminalRun(activeRun.value.status)) break;
      attempts++;
      await new Promise<void>(resolve => {
        const timer = window.setTimeout(
          resolve,
          Math.min(1000 * 2 ** Math.min(attempts, 4), 20000)
        );
        controller.signal.addEventListener(
          "abort",
          () => {
            window.clearTimeout(timer);
            resolve();
          },
          { once: true }
        );
      });
    }
    if (generation !== streamGeneration) return;
    if (activeRun.value && isTerminalRun(activeRun.value.status)) {
      streamState.value = "idle";
      for (const tool of pendingTools.value) {
        tool.pending = false;
        tool.status =
          activeRun.value.status === "completed"
            ? "completed"
            : activeRun.value.status;
      }
      try {
        const currentSession = sessionId.value;
        const username = owner;
        const revision = shareRevision;
        const data = await aiApi.session(
          currentSession,
          undefined,
          false,
          true
        );
        if (
          generation !== streamGeneration ||
          username !== owner ||
          currentSession !== sessionId.value
        )
          return;
        if (revision === shareRevision)
          applyShare(currentSession, data.share_code, data.shared_at);
        if (
          data.messages?.length &&
          data.messages[data.messages.length - 1].role === "assistant"
        ) {
          const normalized = normalizedSession(data);
          messages.value = normalized.messages || [];
          cacheSession(normalized);
        }
        await refreshSessions();
      } catch {
        if (generation !== streamGeneration) return;
        streamError.value =
          "执行已结束，但历史同步失败；当前结果保留，可稍后刷新。";
      }
    }
  }

  /**
   * 系统管理员批量执行：每个集群新建一个会话、发同一句提示词，各自跑各自的 run。
   * 不占用当前会话的 activeRun，所以批量跑的时候还能继续看当前会话。
   * 返回每个集群的会话 / run，页面轮询状态并提供「查看」入口。
   */
  /** 排队槽位从提交开始占用，到任务完成、失败或取消时释放。 */
  async function startBatch(
    envs: string[],
    message: string,
    concurrency = AI_BATCH_DEFAULT_CONCURRENCY
  ) {
    if (!bootstrap.value?.is_admin)
      throw new Error("只有系统管理员可以批量执行。");
    if (!bootstrap.value.multi_cluster_runs)
      throw new Error("请先更新 AI 服务以启用批量执行。");
    if (batchRunning.value) throw new Error("已有一批独立会话正在执行。");
    if (!configured.value) throw new Error(modelHint.value);
    const prompt = message.trim();
    if (!prompt) return [];
    if (
      !Number.isInteger(concurrency) ||
      concurrency < 1 ||
      concurrency > AI_BATCH_MAX_CONCURRENCY
    )
      throw new Error(`并发数须为 1 至 ${AI_BATCH_MAX_CONCURRENCY} 的整数。`);
    const targets = [...new Set(envs)];
    if (
      !targets.length ||
      targets.some(
        env => !bootstrap.value?.clusters.some(cluster => cluster.env === env)
      )
    )
      throw new Error("请选择已登记的 K8S 集群。");

    const controller = new AbortController();
    batchController = controller;
    const { signal } = controller;
    const provider = requestProvider();
    const skills = [...skillIds.value];
    const memories = selectedMemories.value.map(item => item.id);
    selectedMemories.value = [];
    batchItems.value = targets.map(env => ({
      env,
      sessionId: "",
      runId: "",
      status: "queued"
    }));
    const items = batchItems.value;
    batchRunning.value = true;
    batchPollError.value = "";

    async function launch(item: AIBatchItem) {
      item.status = "starting";
      try {
        const session = await aiApi.createSession(
          newAIId(),
          `批量 · ${item.env}：${prompt.slice(0, 24)}`
        );
        if (signal.aborted) return;
        item.sessionId = session.id;
        const run = await aiApi.run(
          session.id,
          {
            message: prompt,
            scope: { ...emptyScope(), env: item.env },
            provider,
            skill_ids: skills,
            memory_ids: memories
          },
          newAIId()
        );
        item.runId = run.run_id;
        item.status = run.status;
      } catch (reason) {
        item.status = "failed";
        item.error = errorText(reason);
      }
    }

    try {
      while (
        !signal.aborted &&
        items.some(item => !isTerminalRun(item.status))
      ) {
        const active = items.filter(
          item => item.runId && !isTerminalRun(item.status)
        );
        const next = items
          .filter(item => item.status === "queued")
          .slice(0, concurrency - active.length);
        if (next.length) {
          await Promise.all(next.map(launch));
          if (signal.aborted) break;
          void refreshSessions().catch(() => undefined);
        }
        const pending = items.filter(
          item => item.runId && !isTerminalRun(item.status)
        );
        if (!pending.length) continue;
        try {
          const { runs } = await aiApi.runStatuses(
            pending.map(item => item.runId),
            signal
          );
          if (signal.aborted) break;
          batchPollError.value = "";
          const byId = new Map(runs.map(run => [run.run_id, run]));
          for (const item of pending) {
            const status = byId.get(item.runId);
            item.status = status?.status ?? "failed";
            item.error = status
              ? status.error || undefined
              : "任务已不存在或无权查看。";
            item.snippet = status?.snippet || undefined;
          }
        } catch {
          if (signal.aborted) break;
          // 状态请求失败不释放槽位，避免把还在运行的任务当成失败并启动更多任务。
          batchPollError.value = "暂时无法刷新状态，将自动重试。";
        }
        const remaining = pending.filter(
          item => !isTerminalRun(item.status)
        ).length;
        if (
          remaining &&
          (remaining === concurrency ||
            !items.some(item => item.status === "queued"))
        ) {
          await new Promise<void>(resolve => {
            function finish() {
              clearTimeout(timer);
              signal.removeEventListener("abort", finish);
              resolve();
            }
            const timer = setTimeout(finish, 3000);
            signal.addEventListener("abort", finish, { once: true });
          });
        }
      }
      return items;
    } finally {
      if (batchController === controller) {
        batchController = null;
        batchRunning.value = false;
      }
    }
  }

  /**
   * replaceLast：重新生成 / 编辑后重发，服务端替换最后一轮；
   * scope / memoryIds 不传时用当前选择（重新生成时沿用原来那一轮的）
   */
  async function send(
    message: string,
    options: {
      replaceLast?: boolean;
      scope?: AIScope;
      memoryIds?: string[];
    } = {}
  ) {
    if (busy.value || !message.trim()) return;
    if (!sessionReady.value)
      throw new Error("正在核验会话状态，请稍后发送；可以继续输入或切换会话。");
    if (!configured.value) throw new Error(modelHint.value);
    const target = options.scope ?? scope.value;
    const targets = target.envs ?? [target.env];
    if (target.envs) {
      if (!bootstrap.value?.is_admin)
        throw new Error("只有系统管理员可以批量执行。");
      if (!bootstrap.value.multi_cluster_runs)
        throw new Error("请先更新 AI 服务以启用批量执行。");
    }
    if (
      !target.env ||
      targets.some(
        env => !bootstrap.value?.clusters.some(cluster => cluster.env === env)
      )
    )
      throw new Error("请选择已登记的 K8S 集群。");
    error.value = "";
    streamError.value = "";
    const firstUserMessage = !messages.value.some(
      messageItem => messageItem.role === "user"
    );
    const memoryIds =
      options.memoryIds ?? selectedMemories.value.map(item => item.id);
    if (!sessionId.value) {
      // Automatic first-send drafts keep the pending references. Explicit new
      // chats and session switches still clear them in beginSelection.
      const pendingMemories = selectedMemories.value;
      void createSession();
      selectedMemories.value = pendingMemories;
    }
    submitting.value = true;
    const submission = ++submissionGeneration;
    const snapshot: AIScope = JSON.parse(JSON.stringify(target));
    const username = owner;
    try {
      const draft = sessions.value.find(
        item => item.id === sessionId.value && item.draft
      );
      if (draft) {
        const created = await aiApi.createSession(
          draft.id.slice(6),
          draft.title
        );
        if (username !== owner) return;
        listGeneration++;
        const index = sessions.value.findIndex(item => item.id === draft.id);
        if (index >= 0) sessions.value.splice(index, 1, created);
        else sessions.value.unshift(created);
        draftScopes.delete(draft.id);
        sessionId.value = created.id;
        shareCode.value = null;
      }
      const currentSession = sessionId.value;
      // 本轮从发送到生成标题用同一个模型
      const modelProvider = requestProvider();
      sessionCache.delete(currentSession);
      const run = await aiApi.run(
        currentSession,
        {
          message: message.trim(),
          scope: snapshot,
          provider: modelProvider,
          skill_ids: [...skillIds.value],
          memory_ids: memoryIds,
          ...(options.replaceLast ? { replace_last: true } : {})
        },
        newAIId()
      );
      if (
        username !== owner ||
        currentSession !== sessionId.value ||
        submission !== submissionGeneration
      )
        return;
      if (!options.memoryIds) selectedMemories.value = [];
      if (options.replaceLast) {
        // 服务端已把最后一轮标成被替换：界面上同样去掉，从那一轮的用户消息起
        const index = messages.value.map(item => item.role).lastIndexOf("user");
        if (index >= 0) messages.value.splice(index);
      }
      const userMessage = run.message || {
        id: newAIId(),
        role: "user",
        content: message.trim(),
        scope: snapshot,
        created_at: new Date().toISOString()
      };
      messages.value.push(
        normalizedSession({
          id: currentSession,
          title: "",
          messages: [userMessage]
        }).messages![0]
      );
      resetApprovalState();
      activeRun.value = { id: run.run_id, status: run.status, scope: snapshot };
      assistantId = "";
      lastSeq.value = 0;
      assistantMessage();
      void connectRun(run.run_id);
      void refreshSessions().catch(() => undefined);
      if (firstUserMessage) {
        // This request is intentionally detached from the conversation stream.
        // A slow or failed title model call cannot delay or fail the run.
        void generateSessionTitle(
          currentSession,
          message.trim(),
          username,
          titleGenerations.get(currentSession) || 0,
          modelProvider
        );
      }
    } catch (reason) {
      if (username !== owner) return;
      error.value = errorText(reason);
      throw reason;
    } finally {
      if (submission === submissionGeneration) submitting.value = false;
    }
  }

  /** 重新生成最后一轮：沿用那一轮的问题、集群范围和引用的记忆 */
  async function regenerate() {
    const last = [...messages.value]
      .reverse()
      .find(item => item.role === "user");
    if (!last) return;
    await send(last.content, {
      replaceLast: true,
      scope: last.scope?.env ? last.scope : scope.value,
      memoryIds: (last.memories || []).map(item => item.id).filter(Boolean)
    });
  }

  /**
   * 页面上的「问 AI」：打开对话框，新开一个会话并选好资源范围，问题放进输入框，
   * 由用户确认后再发送（不自动消耗模型调用）
   */
  async function ask(request: { scope: Partial<AIScope>; prompt: string }) {
    await open();
    if (!bootstrap.value?.enabled) return;
    if (!busy.value) {
      await createSession();
      const env = request.scope.env;
      if (env && bootstrap.value.clusters.some(cluster => cluster.env === env))
        changeScope({ ...emptyScope(), ...request.scope });
    }
    pendingInput.value = request.prompt;
  }

  async function decide(actionId: string, decision: "approve" | "reject") {
    if (!sessionReady.value)
      throw new Error("正在核验会话状态，暂不能批准或拒绝缓存中的操作。");
    if (!activeRun.value || deciding.value) return;
    // 不在这里看集群权限:服务端批准时按动作涉及的操作复核(审批期间被降权会被拒绝),
    // 用户自己接入的 MCP 和集群权限无关
    const runId = activeRun.value.id;
    const generation = approvalGeneration;
    const revision = runStatusRevision;
    const wasReady = approvalReady.value;
    approvalReady.value = false;
    deciding.value = actionId;
    error.value = "";
    try {
      await aiApi.decision(runId, actionId, decision, requestProvider());
      if (generation !== approvalGeneration || activeRun.value?.id !== runId)
        return;
      settledActions.add(`${runId}:${actionId}`);
      const tool = pendingTools.value.find(item => item.action_id === actionId);
      if (tool) {
        tool.pending = false;
        tool.status = decision === "approve" ? "running" : "rejected";
      }
      if (
        revision === runStatusRevision &&
        !isTerminalRun(activeRun.value.status)
      )
        activeRun.value.status = "running";
      if (streamState.value === "disconnected")
        void connectRun(activeRun.value.id);
    } catch (reason) {
      if (generation === approvalGeneration) {
        error.value = errorText(reason);
        if (
          revision === runStatusRevision &&
          activeRun.value?.id === runId &&
          activeRun.value.status === "waiting_approval"
        )
          approvalReady.value = wasReady;
      }
      throw reason;
    } finally {
      if (generation === approvalGeneration) deciding.value = "";
    }
  }

  async function cancel() {
    if (
      !activeRun.value ||
      cancelling.value ||
      isTerminalRun(activeRun.value.status)
    )
      return;
    cancelling.value = true;
    const generation = approvalGeneration;
    const runId = activeRun.value.id;
    const previous = activeRun.value.status;
    activeRun.value.status = "cancelling";
    try {
      const result = await aiApi.cancel(runId);
      if (generation !== approvalGeneration || activeRun.value?.id !== runId)
        return;
      activeRun.value.status = result.status || "cancelled";
      if (isTerminalRun(activeRun.value.status)) {
        for (const tool of pendingTools.value) {
          tool.pending = false;
          tool.status = "cancelled";
        }
        // Keep the subscription until cancellation/results are drained, then
        // the server's terminal event triggers the history synchronization.
      }
    } catch (reason) {
      if (generation !== approvalGeneration || activeRun.value?.id !== runId)
        return;
      activeRun.value.status = previous;
      error.value = errorText(reason);
      throw reason;
    } finally {
      if (generation === approvalGeneration) cancelling.value = false;
    }
  }

  return {
    visible,
    mounted,
    loading,
    initialized,
    bootstrap,
    provider,
    providerMode,
    sharedModel,
    modelMode,
    modelLabel,
    modelHint,
    sessions,
    sessionId,
    sessionLoading,
    sessionReady,
    messages,
    scope,
    skillIds,
    selectedMemories,
    summarizingMemory,
    activeRun,
    currentSession,
    contextUsage,
    submitting,
    deciding,
    cancelling,
    error,
    streamError,
    streamState,
    lastSeq,
    readOnly,
    globalWritable,
    clusterPermission,
    autoApprove,
    configured,
    busy,
    selectedCluster,
    clusterAvailable,
    liveAvailable,
    pendingTools,
    mcpServers,
    enabledMcpCount,
    open,
    refreshBootstrap,
    refreshSessions,
    refreshMcpServers,
    upsertMcpServer,
    dropMcpServer,
    saveProvider,
    useSharedModel,
    forgetProvider,
    selectSession,
    createSession,
    renameSession,
    regenerateSessionTitle,
    opsTip,
    deleteSession,
    purgeSession,
    shareCode,
    sharing,
    setShare,
    publicShareUrl,
    publicSharedAt,
    publicShareConfigured,
    refreshPublicShareConfigured,
    publishingPublic,
    publishPublicShare,
    unpublishPublicShare,
    changeScope,
    setSelectedMemories,
    removeSelectedMemory,
    summarizeMemory,
    send,
    startBatch,
    batchItems,
    batchRunning,
    batchPollError,
    regenerate,
    ask,
    pendingInput,
    decide,
    cancel
  };
});

export function useAIStoreHook() {
  return useAIStore(store);
}
