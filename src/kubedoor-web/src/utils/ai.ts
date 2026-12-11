import type {
  AIActiveRun,
  AIMessage,
  AIProviderMode,
  AIScope,
  AISharedModel,
  AISteerItem,
  AITool
} from "@/api/ai";

export interface SseFrame {
  event?: string;
  id?: string;
  data: string;
}

/** Incremental SSE parsing, including UTF-8 chunks, CRLF and multiline data. */
export function createSseParser(onFrame: (frame: SseFrame) => void) {
  let buffer = "";
  let first = true;
  let data: string[] = [];
  let event = "";
  let id = "";
  const flush = () => {
    if (data.length)
      onFrame({ event: event || undefined, id, data: data.join("\n") });
    data = [];
    event = "";
  };
  const line = (value: string) => {
    if (first) {
      value = value.replace(/^\uFEFF/, "");
      first = false;
    }
    if (!value) return flush();
    if (value.startsWith(":")) return;
    const colon = value.indexOf(":");
    const field = colon < 0 ? value : value.slice(0, colon);
    const content = colon < 0 ? "" : value.slice(colon + 1).replace(/^ /, "");
    if (field === "data") data.push(content);
    if (field === "event") event = content;
    if (field === "id" && !content.includes("\0")) id = content;
  };
  const drain = (final: boolean) => {
    while (buffer) {
      const match = /\r\n|\r|\n/.exec(buffer);
      if (!match) break;
      if (!final && match[0] === "\r" && match.index === buffer.length - 1)
        break;
      line(buffer.slice(0, match.index));
      buffer = buffer.slice(match.index + match[0].length);
    }
    if (final && buffer) {
      line(buffer);
      buffer = "";
    }
  };
  return {
    push(chunk: string) {
      buffer += chunk;
      drain(false);
    },
    finish() {
      drain(true);
      flush();
    }
  };
}

export function newAIId() {
  // The console may run over HTTP, where randomUUID is unavailable.
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, item =>
    item.toString(16).padStart(2, "0")
  ).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export const AI_BATCH_DEFAULT_CONCURRENCY = 3;
export const AI_BATCH_MAX_CONCURRENCY = 10;

export const isTerminalRun = (status: string) =>
  [
    "completed",
    "complete",
    "done",
    "failed",
    "error",
    "cancelled",
    "canceled",
    "rejected"
  ].includes(status);

export const resourceKey = (
  resource: { namespace?: string; name: string } | null
) =>
  resource ? JSON.stringify([resource.namespace || "", resource.name]) : "";

export function parseResourceKey(
  value: string
): { namespace?: string; name: string } | null {
  if (!value) return null;
  try {
    const [namespace, name] = JSON.parse(value);
    if (typeof namespace !== "string" || typeof name !== "string" || !name)
      return null;
    return { namespace, name };
  } catch {
    return null;
  }
}

/** Render untrusted model/tool data as text, never HTML; redact credential fields. */
export function safeAIText(value: unknown): string {
  if (value == null) return "";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(
      value,
      (key, item) =>
        /^(api[_-]?key|authorization|token|password|client[_-]?key[_-]?data)$/i.test(
          key
        )
          ? "[已隐藏]"
          : item,
      2
    );
  } catch {
    return String(value);
  }
}

export const providerStorageKey = (username: string) =>
  `kubedoor-ai:provider:${encodeURIComponent(username)}`;

/** 「自动批准执行」按账号记在浏览器里；和模型配置（含 API Key）分开存 */
export const autoApproveStorageKey = (username: string) =>
  `kubedoor-ai:auto-approve:${encodeURIComponent(username)}`;

/** 浏览器里保存的模型选择（只有在模型设置里点「保存」才会写）；没保存过或值不对返回 null */
export function savedProviderMode(value: unknown): AIProviderMode | null {
  return value === "wecom" || value === "custom" ? value : null;
}

const customReady = (custom?: { base_url?: string; model?: string } | null) =>
  !!custom?.base_url?.trim() && !!custom?.model?.trim();

/**
 * 网页 AI 助手实际用哪个模型：模型设置里保存过的选择优先；没选过时统一全局模型可用就用它，
 * 不可用而浏览器里有自定义配置（Base URL 和模型名都填了）就用自定义，都没有时仍是统一全局模型
 * （发送前提示管理员还没有配置）。
 */
export function effectiveProviderMode(
  saved: unknown,
  sharedAvailable: boolean,
  custom?: { base_url?: string; model?: string } | null
): AIProviderMode {
  const choice = savedProviderMode(saved);
  if (choice) return choice;
  if (sharedAvailable) return "wecom";
  return customReady(custom) ? "custom" : "wecom";
}

/** 输入框下方显示的模型名 */
export function providerLabel(
  mode: AIProviderMode,
  shared?: Pick<AISharedModel, "available" | "model"> | null,
  custom?: { base_url?: string; model?: string } | null
) {
  if (mode === "wecom")
    return shared?.available
      ? `统一全局模型 · ${shared.model}`
      : "统一全局模型（管理员尚未配置）";
  return customReady(custom) ? custom!.model!.trim() : "尚未配置模型";
}

/** 会话分享链接：控制台是 hash 路由，分享页是 #/ai-share/<分享码> */
export function shareLink(origin: string, pathname: string, code: string) {
  return `${origin}${pathname || "/"}#/ai-share/${encodeURIComponent(code)}`;
}

/**
 * 复盘包文件名：kubedoor-ai-<标题>-<日期>.md。
 * 标题里的路径分隔符、Windows 不允许的字符和控制字符换成 -，防止下载时被当成目录；空标题回退为 session
 */
export function exportFileName(title: string, date = new Date()): string {
  const safe = (title || "")
    .replace(/[\\/:*?"<>|\u0000-\u001f]+/g, "-")
    .replace(/\s+/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-|-$/g, "")
    .slice(0, 60);
  const pad = (value: number) => String(value).padStart(2, "0");
  const stamp =
    `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}` +
    `-${pad(date.getHours())}${pad(date.getMinutes())}`;
  return `kubedoor-ai-${safe || "session"}-${stamp}.md`;
}

/** 浏览器端下载文本文件：Blob + 临时链接，用完即释放 */
export function downloadTextFile(
  filename: string,
  content: string,
  mime = "text/markdown;charset=utf-8"
): void {
  const url = URL.createObjectURL(new Blob([content], { type: mime }));
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
  // Safari 要等点击事件处理完才会读链接，稍后再释放
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * 从复盘包里取出第 0 节「给编码 Agent 的任务说明」：从 "## 0." 标题开始到下一个二级标题之前。
 * 服务端把任务说明放在 ```text 代码块里，这里去掉围栏只留正文，粘给编码 Agent 时更干净。
 * 服务端没带第 0 节时返回空串，由调用方用内置文案兜底
 */
export function extractAnalysisPrompt(markdown: string): string {
  const lines = (markdown || "").split(/\r?\n/);
  const start = lines.findIndex(line => /^##\s+0[.\s、:：]/.test(line));
  if (start < 0) return "";
  const end = lines.findIndex(
    (line, index) => index > start && /^##\s/.test(line)
  );
  const section = lines
    .slice(start, end < 0 ? undefined : end)
    .join("\n")
    .trim();
  const fenced = /^##[^\n]*\n+```[\w-]*\s*\n([\s\S]*?)\n```$/.exec(section);
  return fenced ? `${section.split("\n")[0]}\n\n${fenced[1].trim()}` : section;
}

/** 对话里的角色：分享页上提问的一方叫「提问人」（不显示是谁） */
export function aiRoleLabel(role: string, shared = false) {
  if (role === "user") return { icon: "🧑", name: shared ? "提问人" : "你" };
  if (role === "system") return { icon: "⚙️", name: "系统" };
  return { icon: "🤖", name: "花折 AI" };
}

/** 分享页末尾的进行中提示：这一轮的回答要等它结束才写进消息 */
export function shareRunNotice(status?: string | null) {
  if (!status) return "";
  return status === "waiting_approval" ? "等待审批中…" : "回答生成中…";
}

/** Context share at which the UI suggests a new session (same as the WeCom hint). */
export const CONTEXT_HINT_RATIO = 0.25;

/** Latest prompt size of the main agent divided by the model window, or null. */
export function contextShare(
  usage?: { last_input_tokens?: number; max_input_tokens?: number } | null
) {
  const used = usage?.last_input_tokens;
  const window = usage?.max_input_tokens;
  return typeof used === "number" &&
    typeof window === "number" &&
    used > 0 &&
    window > 0
    ? used / window
    : null;
}

/**
 * Context window defaults by model name, same rules as the AI service
 * (models.resolve_model_limits): deepseek* 1024K / 384K, gpt* 1024K / 128K,
 * anything else is prefilled with 1024K / 128K. `verify` marks names whose
 * real window may be smaller (other models and older gpt-3/gpt-4 releases).
 */
export function inferModelLimits(model: string) {
  const id = model.trim().toLowerCase().split("/").pop() || "";
  const deepseek = id.startsWith("deepseek");
  const recentGpt = id.startsWith("gpt") && !/^gpt-[34]/.test(id);
  return {
    max_input_tokens: 1024 * 1024,
    max_output_tokens: (deepseek ? 384 : 128) * 1024,
    compression_ratio: 0.5,
    verify: !deepseek && !recentGpt
  };
}

export interface AIModelLimits {
  max_input_tokens: number | null;
  max_output_tokens: number | null;
  compression_ratio: number | null;
}

const LIMIT_KEYS = [
  "max_input_tokens",
  "max_output_tokens",
  "compression_ratio"
] as const;

const validNumber = (value: unknown) =>
  typeof value === "number" && Number.isFinite(value) ? value : null;

/** Saved values win; empty values (older settings) are prefilled by name. */
export function modelLimitsFor(
  model: string,
  saved?: Partial<Record<keyof AIModelLimits, unknown>> | null
): AIModelLimits {
  const inferred = inferModelLimits(model);
  const result = {} as AIModelLimits;
  for (const key of LIMIT_KEYS)
    result[key] = validNumber(saved?.[key]) ?? inferred[key];
  return result;
}

/**
 * A renamed model re-prefills the values that still equal the previous
 * model's defaults; values the user changed by hand are kept.
 */
export function followModelLimits(
  values: AIModelLimits,
  previous: string,
  model: string
): AIModelLimits {
  const before = inferModelLimits(previous);
  const after = inferModelLimits(model);
  const result = { ...values };
  for (const key of LIMIT_KEYS)
    if (result[key] === null || result[key] === before[key])
      result[key] = after[key];
  return result;
}

/** Normalizes live events and persisted action-ledger records consistently. */
export function normalizeAITool(value: Record<string, any>, env = "") {
  const result = value.result ?? value.output;
  const meta = result && typeof result === "object" ? result : {};
  const preview = value.preview || {};
  const state =
    value.status ||
    value.state ||
    (meta.success === false ? "failed" : "completed");
  const statuses: Record<string, string> = {
    pending: "waiting_approval",
    approved: "running",
    ready: "running",
    dispatching: "running",
    succeeded: "completed",
    unknown: "unknown"
  };
  return {
    ...value,
    id: String(value.id || value.action_id || value.tool_call_id || newAIId()),
    name: String(value.name || value.operation || value.tool || "工具调用"),
    status: statuses[state] || state,
    pending: value.pending ?? state === "pending",
    env: value.env || preview.env || value.scope?.env || env,
    source: value.source || meta.source,
    observed_at: value.observed_at || meta.observed_at || meta.collected_at,
    freshness: value.freshness || meta.freshness,
    truncated: value.truncated ?? meta.truncated,
    arguments: value.arguments ?? value.args,
    command: value.command ?? preview.command,
    diff: value.diff ?? preview.diff,
    preview: value.preview,
    result,
    error:
      typeof meta.error === "string"
        ? meta.error
        : meta.error?.message || value.error
  };
}

/**
 * 服务端保存的历史消息（会话详情、分享页）：正文只当文本显示，工具按入库的动作记录规范化，
 * 引入的记忆只留展示用的字段
 */
export function normalizeAIMessages(
  messages: AIMessage[] | null | undefined
): AIMessage[] {
  return (messages || []).map(message => ({
    ...message,
    content:
      typeof message.content === "string"
        ? message.content
        : safeAIText(message.content),
    tools: (message.tools || []).map(
      tool =>
        normalizeAITool(
          tool as unknown as Record<string, any>,
          message.scope?.env
        ) as AITool
    ),
    memories: (message.memories || []).map(memory => ({
      id: memory.id,
      title: safeAIText(memory.title),
      content: safeAIText(memory.content),
      version: memory.version
    }))
  }));
}

export function formatAIStatus(status: string) {
  const labels: Record<string, string> = {
    queued: "排队中",
    running: "执行中",
    cancelling: "正在停止",
    waiting_approval: "等待批准",
    awaiting_approval: "等待批准",
    interrupted: "等待批准",
    pending: "等待批准",
    completed: "已完成",
    complete: "已完成",
    done: "已完成",
    success: "成功",
    failed: "失败",
    error: "失败",
    cancelled: "已停止",
    canceled: "已停止",
    rejected: "已拒绝",
    unknown: "执行结果不确定"
  };
  return labels[status] || status;
}

/** 回复耗时：一分钟内保留一位小数，更长时显示分秒，避免日志里出现很长的秒数 */
export function formatAIElapsed(value: number) {
  if (!Number.isFinite(value) || value < 0) return "";
  const roundedSeconds = Math.round(value / 100) / 10;
  if (roundedSeconds < 60) {
    return roundedSeconds < 0.1
      ? "< 0.1 秒"
      : `${roundedSeconds.toFixed(1)} 秒`;
  }
  const totalSeconds = Math.max(1, Math.round(value / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours) return `${hours} 小时 ${String(minutes).padStart(2, "0")} 分`;
  return `${minutes} 分 ${String(seconds).padStart(2, "0")} 秒`;
}

const isRecord = (value: unknown): value is Record<string, any> =>
  !!value && typeof value === "object" && !Array.isArray(value);
const textList = (value: unknown) =>
  Array.isArray(value)
    ? value.filter((item): item is string => typeof item === "string")
    : [];

export interface AIControlStep {
  name: string;
  target: string;
  request: unknown;
  diff?: string;
}

export interface AIControlChange {
  scope: string;
  label: string;
  current: string;
  target: string;
}

export interface AIControlPlan {
  state: string;
  controlled: boolean;
  blocked: boolean;
  message: string;
  steps: AIControlStep[];
  changes: AIControlChange[];
  effects: string[];
  warnings: string[];
}

/**
 * The plan the gateway builds from the KubeDoor resource-control (admission
 * webhook) state of a Deployment; null for previews without one.
 */
export function controlPlan(preview: unknown): AIControlPlan | null {
  const plan = isRecord(preview) ? preview.plan : null;
  if (!isRecord(plan) || !Array.isArray(plan.steps)) return null;
  const control = isRecord(plan.control) ? plan.control : {};
  return {
    state: String(control.state ?? ""),
    controlled: control.controlled === true,
    blocked: control.blocked === true,
    message: String(control.message ?? ""),
    steps: plan.steps.filter(isRecord).map(step => {
      const direct = step.kind === "k8s";
      return {
        name: String(step.name ?? ""),
        target: direct
          ? `直接修改 Deployment（经 ${step.source === "direct" ? "kubeconfig" : "Agent"}）`
          : `${step.method ?? ""} ${step.path ?? ""}`.trim(),
        request: direct
          ? step.arguments
          : { query: step.query, body: step.body },
        diff: typeof step.diff === "string" && step.diff ? step.diff : undefined
      };
    }),
    changes: (Array.isArray(plan.changes) ? plan.changes : [])
      .filter(isRecord)
      .map(change => ({
        scope: String(change.scope ?? ""),
        label: String(change.label ?? change.field ?? ""),
        current: String(change.current ?? ""),
        target: String(change.target ?? "")
      })),
    effects: textList(plan.effects),
    warnings: textList(plan.warnings)
  };
}

export function controlBadge(
  plan: Pick<AIControlPlan, "controlled" | "blocked">
) {
  if (plan.blocked)
    return { label: "未登记管控，修改会被拒绝", type: "danger" as const };
  return plan.controlled
    ? { label: "受花折资源管控", type: "warning" as const }
    : { label: "不受花折资源管控", type: "info" as const };
}

export interface AIVerification {
  checked: boolean;
  matched: boolean | null;
  message: string;
}

/** Read-back the gateway attaches after changing a Deployment. */
export function verificationOf(result: unknown): AIVerification | null {
  const value = isRecord(result) ? result.verification : null;
  if (!isRecord(value) || typeof value.message !== "string") return null;
  return {
    checked: value.checked === true,
    matched: typeof value.matched === "boolean" ? value.matched : null,
    message: value.message
  };
}

/** 页面上「问 AI」：预选的资源范围和放进输入框的问题（用户确认后再发送） */
export interface AIAskRequest {
  scope: Partial<AIScope>;
  prompt: string;
}

const facts = (pairs: Array<[string, unknown]>) =>
  pairs
    .filter(
      ([, value]) => value !== undefined && value !== null && value !== ""
    )
    .map(([label, value]) => `${label}：${value}`)
    .join("\n");

// 和服务端 normalize_scope 的 Deployment / Pod 名称校验保持一致（DNS-1123 子域名）
const RESOURCE_NAME = /^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$/;
const resource = (namespace: string | null, name: unknown) =>
  namespace && typeof name === "string" && RESOURCE_NAME.test(name)
    ? { namespace, name }
    : null;

/**
 * Pod 所属的 Deployment。Agent 返回的 controlled_by 只有控制器类型（如 ReplicaSet），
 * Deployment 的 Pod 名固定是 <Deployment>-<ReplicaSet哈希>-<后缀>，可据此反推；
 * StatefulSet / DaemonSet / Job 等没有对应的 Deployment，返回空。
 */
export function deploymentOfPod(
  pod: string,
  controlledBy?: string | null
): string {
  if (!pod || !controlledBy) return "";
  const [kind, explicit] = controlledBy.split("/");
  const type = kind.toLowerCase();
  if (type === "deployment" && explicit) return explicit;
  if (type !== "replicaset") return "";
  const segments = pod.split("-");
  return segments.length >= 3 ? segments.slice(0, -2).join("-") : "";
}

// 资源选择是逐级的：不知道所属 Deployment 时 Pod 选不上（选项加载不了），只选到命名空间，Pod 名写进问题里

/** 告警详情的一行：选到告警所在的命名空间，带上告警原文 */
export function alertQuestion(row: Record<string, any>): AIAskRequest {
  const namespace = row.namespace || null;
  return {
    scope: { env: row.env, namespace },
    prompt:
      "帮我分析这条告警的原因，并给出处理建议：\n" +
      facts([
        ["告警", row.alert_name],
        ["级别", row.severity],
        ["状态", row.alert_status],
        ["Pod", row.pod],
        ["开始时间", row.start_time],
        ["触发次数", row.count_firing],
        ["描述", row.description]
      ])
  };
}

/** K8S 事件的一行（数组）：Deployment 的事件选中它，其他资源选到命名空间 */
export function eventQuestion(env: string, row: unknown[]): AIAskRequest {
  const [
    ,
    level,
    count,
    kind,
    ,
    namespace,
    name,
    reason,
    message,
    first,
    last
  ] = row as any[];
  const ns = namespace || null;
  return {
    scope: {
      env,
      namespace: ns,
      deployment: kind === "Deployment" ? resource(ns, name) : null
    },
    prompt:
      "帮我分析这条 K8S 事件，找出原因并给出处理建议：\n" +
      facts([
        [
          "资源",
          [kind, ns && name ? `${ns}/${name}` : name].filter(Boolean).join(" ")
        ],
        ["级别", level],
        ["原因", reason],
        ["次数", count],
        ["首次时间", first],
        ["最后时间", last],
        ["消息", message]
      ])
  };
}

export function podQuestion(
  env: string,
  namespace: string,
  pod: string,
  deployment?: string
): AIAskRequest {
  const owner = resource(namespace, deployment);
  return {
    scope: {
      env,
      namespace,
      deployment: owner,
      pod: owner ? resource(namespace, pod) : null
    },
    prompt: `排查 Pod ${namespace}/${pod}：看看状态、重启原因、日志、事件和资源使用有没有异常，找出原因并给出处理建议。`
  };
}

export function deploymentQuestion(
  env: string,
  namespace: string,
  deployment: string
): AIAskRequest {
  return {
    scope: { env, namespace, deployment: resource(namespace, deployment) },
    prompt: `检查 Deployment ${namespace}/${deployment}：副本是否都正常、资源使用和最近的事件有没有异常，有问题给出处理建议。`
  };
}

// —— 多会话并行、执行中补充、MCP 调用记录 ——

/** 会话列表徽标：进行中的任务只分执行中和待批准，结束的返回 null */
export type AIActivity = "running" | "waiting_approval";

export function aiActivity(status?: string | null): AIActivity | null {
  if (!status || isTerminalRun(status)) return null;
  return ["waiting_approval", "awaiting_approval", "interrupted"].includes(
    status
  )
    ? "waiting_approval"
    : "running";
}

export const aiActivityLabel = (activity: AIActivity) =>
  activity === "waiting_approval" ? "待批准" : "执行中";

/** 执行中补充的消息（role=user、kind=steer） */
export const isSteerMessage = (message: Pick<AIMessage, "role" | "kind">) =>
  message.role === "user" && message.kind === "steer";

/** 最后一条提问（不算执行中补充）的位置，没有时 -1 */
export function lastQuestionIndex(messages: AIMessage[]) {
  for (let index = messages.length - 1; index >= 0; index--) {
    const message = messages[index];
    if (message.role === "user" && !isSteerMessage(message)) return index;
  }
  return -1;
}

/** 最后一轮里有已经交给 AI 的补充：重新生成 / 编辑会把它们丢掉 */
export function turnHasFollowups(messages: AIMessage[]) {
  const start = lastQuestionIndex(messages);
  return (
    start >= 0 &&
    messages
      .slice(start + 1)
      .some(
        message =>
          isSteerMessage(message) && message.steer_state === "delivered"
      )
  );
}

/** 最后一轮能不能重新生成 / 编辑：最后一条是助手回答，这一轮没有已送达的补充（服务端还会再检查） */
export function canReplaceLastTurn(messages: AIMessage[]) {
  return (
    lastQuestionIndex(messages) >= 0 &&
    messages[messages.length - 1]?.role === "assistant" &&
    !turnHasFollowups(messages)
  );
}

/** 排队区里一条补充的状态说明；runStatus 是当前任务的状态 */
export function steerStatusText(
  state: AISteerItem["state"],
  runStatus?: string | null
) {
  if (state === "sending") return "发送中…";
  if (state === "dropped") return "未送达";
  return aiActivity(runStatus) === "waiting_approval"
    ? "批准或拒绝后交给 AI"
    : "等待 AI 读取";
}

/** 撤回、未送达的补充放回输入框：放在已经输入的内容前面，空行分隔 */
export function prependInput(current: string, text: string) {
  const head = text.trim();
  if (!head) return current;
  return current.trim() ? `${head}\n\n${current}` : head;
}

/**
 * 输入框按下回车做什么：Enter 发送（任务进行中是补充），Shift + Enter 换行，输入法组字时不处理；
 * Ctrl + Enter（Mac 上 Cmd + Enter）在当前任务可补充时是「立即发送」，其它时候和 Enter 一样
 */
export function composerKey(
  event: Pick<
    KeyboardEvent,
    "key" | "shiftKey" | "ctrlKey" | "metaKey" | "isComposing"
  >,
  steering: boolean
): "send" | "steer-now" | null {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing) return null;
  return steering && (event.ctrlKey || event.metaKey) ? "steer-now" : "send";
}

/**
 * 立即发送（Ctrl + Enter）先做什么：输入框有草稿时先把它作为补充入队（同 Enter），服务端收下后再立即发送；
 * 没有草稿、排队区有等 AI 读取的补充时直接立即发送；都没有时不做
 */
export function steerNowStep(
  draft: string,
  queued: Pick<AISteerItem, "state">[]
): "enqueue" | "send" | null {
  if (draft.trim()) return "enqueue";
  return queued.some(item => item.state === "queued") ? "send" : null;
}

/** 外部 MCP 调用记录里的请求消息：{"operation","source","arguments"} */
export interface AIMcpRequest {
  operation: string;
  source: string;
  arguments: unknown;
}

export function parseMcpRequest(content: string): AIMcpRequest | null {
  const text = (content || "").trim();
  if (!text.startsWith("{")) return null;
  try {
    const value = JSON.parse(text);
    if (
      !isRecord(value) ||
      typeof value.operation !== "string" ||
      !value.operation
    )
      return null;
    return {
      operation: value.operation,
      source: typeof value.source === "string" ? value.source : "",
      arguments: value.arguments ?? {}
    };
  } catch {
    return null;
  }
}

/** 旧版 MCP 调用记录把整段返回 JSON 放在正文：能解析成对象或数组时返回缩进后的文本，否则 null */
export function formatJsonContent(content: string): string | null {
  const text = (content || "").trim();
  if (!text.startsWith("{") && !text.startsWith("[")) return null;
  try {
    const value = JSON.parse(text);
    return value && typeof value === "object"
      ? JSON.stringify(value, null, 2)
      : null;
  } catch {
    return null;
  }
}

/**
 * 两次轮询进行中任务的对比。上次有、这次没有的任务：同一会话这次有别的任务时，是服务端在轮末用剩下的补充
 * 开了新的一轮（不算结束，接着跟踪新任务），否则是已结束。这次待批准、上次不是待批准的是新进入待批准
 */
export function diffActiveRuns(previous: AIActiveRun[], next: AIActiveRun[]) {
  const current = new Set(next.map(run => run.run_id));
  const sessions = new Set(next.map(run => run.session_id));
  const before = new Map(previous.map(run => [run.run_id, run.status]));
  return {
    finished: previous.filter(
      run => !current.has(run.run_id) && !sessions.has(run.session_id)
    ),
    waiting: next.filter(
      run =>
        aiActivity(run.status) === "waiting_approval" &&
        aiActivity(before.get(run.run_id)) !== "waiting_approval"
    )
  };
}

const sessionName = (title?: string) => `会话『${title || "新会话"}』`;

/** 后台会话结束的提醒；status 取不到时说「已结束」 */
export function finishedNoticeText(title?: string, status?: string | null) {
  const name = sessionName(title);
  if (status === "completed" || status === "complete" || status === "done")
    return `${name}已完成`;
  if (status === "failed" || status === "error") return `${name}执行失败`;
  if (status === "cancelled" || status === "canceled") return `${name}已停止`;
  return `${name}已结束`;
}

/** 后台会话进入待批准的提醒 */
export const waitingNoticeText = (title?: string) =>
  `${sessionName(title)}有操作等待批准`;

/** 后台会话的操作被自动批准的提醒 */
export const autoApprovedNoticeText = (title?: string, operation?: string) =>
  `${sessionName(title)}已自动批准：${operation || "待批准的操作"}`;

/** MCP 调用记录没有返回时的说明：升级前的版本出错、被停止时不写结果 */
export function mcpMissingReplyText(
  lastRun?: { status?: string | null; error?: string | null } | null
) {
  const status = lastRun?.status
    ? formatAIStatus(lastRun.status)
    : "没有执行记录";
  const reason = lastRun?.error ? `，原因：${lastRun.error}` : "";
  return `没有返回记录：${status}${reason}（升级前的版本出错时不保存结果）`;
}
