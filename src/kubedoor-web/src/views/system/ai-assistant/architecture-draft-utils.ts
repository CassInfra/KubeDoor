// 网络架构说明页「AI 优化」摘要、「AI 生成明细」的纯函数：状态行文字、用时、通道说明、
// 正文增量截断、按钮不能点的原因、长度检查、报错文字。
// 单测 tests/architecture-draft.test.cjs 用 esbuild 单文件编译加载：这里不能 import 任何模块（类型也在本文件里定义）。

// ---------------------------------------------------------------------------
// 常量（长度上限同 master cluster_architecture 的校验，改了要两边一起改）
// ---------------------------------------------------------------------------
export const SUMMARY_MAX_LENGTH = 300;
export const ARCHITECTURE_MAX_LENGTH = 20000;
export const NAME_MAX_LENGTH = 50;

/** 上次选的分析方式记在 localStorage 的这个 key */
export const DRAFT_MODE_STORAGE_KEY = "kubedoor:architecture-draft-mode";
/** 完成后的说明（done.notes）多于这么多条时折叠 */
export const NOTES_FOLDED = 3;

/** 分析方式：quick 快速分析，deep 深度分析（同 api 的 ArchitectureDraftMode） */
export type DraftMode = "quick" | "deep";
/** 页面上一次生成的状态：running 进行中、done 完成、error 失败、stopped 已停止 */
export type DraftPhase = "running" | "done" | "error" | "stopped";
/** done.sources：两种通道各读了几次 */
export interface DraftSources {
  agent?: number;
  direct?: number;
}

// ---------------------------------------------------------------------------
// 显示用的格式
// ---------------------------------------------------------------------------
/** localStorage 里记的分析方式：不认识的值（没记过、被改过）按快速分析 */
export function storedMode(value: unknown): DraftMode {
  return value === "deep" ? "deep" : "quick";
}

export function modeLabel(mode: string): string {
  return mode === "deep" ? "深度分析" : "快速分析";
}

/** 非负整数加千分位：3210 → 3,210 */
export function formatCount(value: number): string {
  const count = Number.isFinite(value) ? Math.max(0, Math.floor(value)) : 0;
  return String(count).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/** 用时：不到 1 分钟「12 秒」，不到 1 小时「2 分 5 秒」，再长「1 小时 3 分」 */
export function formatElapsed(ms: number): string {
  const total = Number.isFinite(ms) && ms > 0 ? Math.floor(ms / 1000) : 0;
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  if (hours) return `${hours} 小时 ${minutes} 分`;
  if (minutes) return `${minutes} 分 ${seconds} 秒`;
  return `${seconds} 秒`;
}

/** start.source 的通道说明 */
export function sourceLabel(source: unknown): string {
  if (source === "agent") return "经 Agent";
  if (source === "direct") return "经 AI Kubeconfig";
  return "";
}

function times(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0
    ? Math.floor(value)
    : 0;
}

/**
 * 通道说明：有 done.sources 时按实际用的（两种都用过时「Agent n 次 + AI Kubeconfig m 次」，
 * 只用了一种时同开始时的写法）；进行中、失败、停止时没有 sources，按 start.source
 */
export function channelText(
  source: unknown,
  sources?: DraftSources | null
): string {
  const agent = times(sources?.agent);
  const direct = times(sources?.direct);
  if (agent && direct)
    return `Agent ${formatCount(agent)} 次 + AI Kubeconfig ${formatCount(direct)} 次`;
  if (agent) return sourceLabel("agent");
  if (direct) return sourceLabel("direct");
  return sourceLabel(source);
}

// ---------------------------------------------------------------------------
// 正文增量
// ---------------------------------------------------------------------------
/**
 * 按 delta 追加正文，超过上限截断（按 String.length 计，同输入框的字数统计和保存前的校验；
 * 不切开 emoji 这类代理对）。truncated 表示这次有内容被丢掉
 */
export function appendDelta(
  current: string,
  delta: unknown,
  max: number = ARCHITECTURE_MAX_LENGTH
): { text: string; truncated: boolean } {
  const next = current + (typeof delta === "string" ? delta : "");
  if (next.length <= max) return { text: next, truncated: false };
  let cut = Math.max(0, max);
  const last = next.charCodeAt(cut - 1);
  if (cut > 0 && last >= 0xd800 && last <= 0xdbff) cut -= 1;
  return { text: next.slice(0, cut), truncated: true };
}

// ---------------------------------------------------------------------------
// 状态行
// ---------------------------------------------------------------------------
export interface DraftStatusInput {
  phase: DraftPhase;
  /** 服务端最近一条 status 事件的文字 */
  status?: string;
  /** 前端计时的已用时间 */
  elapsedMs: number;
  /** 输入框里已经生成的字数 */
  chars: number;
  /** 失败原因 */
  error?: string;
}

/** 状态行的文字（图标、分析方式、通道由页面另外显示） */
export function draftStatusText(input: DraftStatusInput): string {
  const elapsed = formatElapsed(input.elapsedMs);
  const chars = formatCount(input.chars);
  if (input.phase === "running")
    return `${input.status?.trim() || "正在连接…"} · 已用时 ${elapsed}`;
  if (input.phase === "done")
    return `已生成 ${chars} 字，用时 ${elapsed}，请检查后保存`;
  if (input.phase === "stopped")
    return input.chars > 0
      ? `已停止（已生成 ${chars} 字）`
      : "已停止，还没有生成内容";
  // 原因末尾的句号去掉，后面还要接括号
  const reason = (input.error?.trim() || "未知错误").replace(/[。.]+$/, "");
  return input.chars > 0
    ? `生成失败：${reason}（已生成 ${chars} 字）`
    : `生成失败：${reason}`;
}

/** done.notes 的显示：去掉空的，多于 NOTES_FOLDED 条时没展开只给前几条，hidden 是折叠了几条 */
export function visibleNotes(
  notes: unknown,
  expanded: boolean
): { items: string[]; hidden: number } {
  const list = Array.isArray(notes)
    ? notes
        .filter((item): item is string => typeof item === "string")
        .map(item => item.trim())
        .filter(Boolean)
    : [];
  if (expanded || list.length <= NOTES_FOLDED)
    return { items: list, hidden: 0 };
  return {
    items: list.slice(0, NOTES_FOLDED),
    hidden: list.length - NOTES_FOLDED
  };
}

// ---------------------------------------------------------------------------
// 按钮不能点的原因（tooltip）；空字符串 = 可以点
// ---------------------------------------------------------------------------
/** 「AI 生成明细」：同一页面同时只允许一个生成任务 */
export function draftBlockedReason(input: {
  envs: string[];
  saving: boolean;
  /** 正在生成的说明 ID，没有时为空 */
  runningGroupId: string;
  groupId: string;
}): string {
  if (!input.envs.length) return "先选择适用集群";
  if (input.runningGroupId && input.runningGroupId !== input.groupId)
    return "其他说明正在生成明细，完成或停止后再试";
  if (input.saving) return "正在保存，稍后再试";
  return "";
}

/** 摘要的「AI 优化」 */
export function optimizeBlockedReason(input: {
  summary: string;
  architecture: string;
  /** 这套说明正在生成明细 */
  generating: boolean;
}): string {
  if (input.generating) return "正在生成明细，完成或停止后再优化";
  if (!input.summary.trim() && !input.architecture.trim())
    return "先写摘要或正文";
  return "";
}

/** 发给 AI 之前的长度检查（超过上限服务端会拒绝）：插入示例、从历史日志复制不受输入框 maxlength 限制 */
export function lengthProblem(input: {
  summary: string;
  architecture: string;
  name?: string;
}): string {
  if (input.summary.length > SUMMARY_MAX_LENGTH)
    return `摘要超过 ${SUMMARY_MAX_LENGTH} 字，先精简再试`;
  if (input.architecture.length > ARCHITECTURE_MAX_LENGTH)
    return `正文超过 ${formatCount(ARCHITECTURE_MAX_LENGTH)} 字，先精简再试`;
  if ((input.name ?? "").length > NAME_MAX_LENGTH)
    return `名称超过 ${NAME_MAX_LENGTH} 个字符，先改短再试`;
  return "";
}

// ---------------------------------------------------------------------------
// 报错
// ---------------------------------------------------------------------------
/** 服务端没给 message 时按 code 说明 */
const ERROR_TEXT: Record<string, string> = {
  invalid_request: "请求参数不对",
  permission_denied: "只有系统管理员可以使用",
  cluster_not_found: "集群没有登记，到 Agent 管理里确认",
  shared_model_unavailable:
    "公共默认模型还没有配置好：到「机器人与模型 → 公共默认模型」配置后再试",
  cluster_unreachable:
    "读不到集群：Agent 不在线或版本不支持 AI 工具，也没有配置 AI Kubeconfig",
  too_many_requests:
    "已有生成任务在进行（同一账号同时 1 个、全站最多 3 个），稍后再试",
  generate_failed: "调用模型失败：稍后再试，或检查公共默认模型的配置",
  generate_timeout: "生成超时：稍后再试，或改用快速分析",
  optimize_failed: "调用模型失败：稍后再试，或检查公共默认模型的配置",
  optimize_timeout: "模型 60 秒内没有返回，稍后再试"
};

/** 浏览器 fetch 的网络错误（TypeError，各浏览器的英文写法） */
const NETWORK_ERROR = /failed to fetch|networkerror|network error|load failed/i;

/**
 * 失败原因：优先用服务端的 message（AIRequestError、error 事件的 data 都有）；
 * 没有时按 code 说明；浏览器的网络错误换成中文
 */
export function aiErrorText(reason: unknown, fallback: string): string {
  const error = (reason ?? {}) as {
    name?: unknown;
    code?: unknown;
    message?: unknown;
    status?: unknown;
  };
  const text = typeof error.message === "string" ? error.message.trim() : "";
  if (error.name === "TypeError" && NETWORK_ERROR.test(text))
    return "连接中断，检查网络后重试";
  if (text) return text;
  if (
    typeof error.code === "string" &&
    Object.prototype.hasOwnProperty.call(ERROR_TEXT, error.code)
  )
    return ERROR_TEXT[error.code];
  if (typeof error.status === "number" && error.status)
    return `请求失败（HTTP ${error.status}）`;
  return fallback;
}
