import { http } from "@/utils/http";

/** 👎 的原因,和后端 kubedoor_ai_feedback.reason 的枚举一致 */
export type AIFeedbackReason =
  | "wrong_answer"
  | "wrong_tool"
  | "too_slow"
  | "not_useful"
  | "missing_tool"
  | "other";

/** 当前用户在一条助手消息上的反馈;1 是 👍、-1 是 👎,原因和备注都可以没有 */
export interface AIFeedback {
  rating: 1 | -1;
  reason?: AIFeedbackReason | null;
  comment?: string | null;
}

/** 提交反馈的请求体 */
export type AIFeedbackInput = Pick<AIFeedback, "rating"> &
  Pick<AIFeedback, "reason" | "comment">;

/** 故障类型标签,和后端 kubedoor_ai_session_tags.tag 的约定一致 */
export type AITagValue =
  | "dns"
  | "network"
  | "database"
  | "cache"
  | "istio"
  | "ingress"
  | "pod"
  | "jvm"
  | "config"
  | "certificate"
  | "performance"
  | "deployment"
  | "log"
  | "tracing"
  | "other";

/** user:用户选的;model:模型建议;rule:规则建议(后两类只是建议,用户采用后才算数) */
export type AITagSource = "user" | "model" | "rule";

export interface AITag {
  tag: string;
  source: AITagSource;
  confidence?: number | null;
}

export const FEEDBACK_REASONS: ReadonlyArray<{
  value: AIFeedbackReason;
  label: string;
}> = [
  { value: "wrong_answer", label: "答案不对" },
  { value: "wrong_tool", label: "工具用错" },
  { value: "too_slow", label: "太慢" },
  { value: "not_useful", label: "没用" },
  { value: "missing_tool", label: "缺工具" },
  { value: "other", label: "其他" }
];

export const SESSION_TAGS: ReadonlyArray<{ value: AITagValue; label: string }> =
  [
    { value: "dns", label: "域名解析" },
    { value: "network", label: "网络连通性" },
    { value: "database", label: "数据库" },
    { value: "cache", label: "缓存" },
    { value: "istio", label: "Istio 路由" },
    { value: "ingress", label: "Ingress" },
    { value: "pod", label: "Pod/工作负载" },
    { value: "jvm", label: "JVM" },
    { value: "config", label: "配置" },
    { value: "certificate", label: "证书/TLS" },
    { value: "performance", label: "性能" },
    { value: "deployment", label: "发布/调度" },
    { value: "log", label: "日志" },
    { value: "tracing", label: "链路" },
    { value: "other", label: "其他" }
  ];

/** 后端要求备注要么没有、要么 1~2000 字 */
export const FEEDBACK_COMMENT_MAX = 2000;

export const feedbackReasonLabel = (value: string) =>
  FEEDBACK_REASONS.find(item => item.value === value)?.label ?? value;

export const sessionTagLabel = (value: string) =>
  SESSION_TAGS.find(item => item.value === value)?.label ?? value;

/** 后端可能返回 ["dns"] 或 [{tag, source}],统一成对象;不认识的项丢掉 */
export function normalizeAITags(value: unknown): AITag[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap(item => {
    if (typeof item === "string" && item)
      return [{ tag: item, source: "user" as const, confidence: null }];
    if (!item || typeof item !== "object") return [];
    const record = item as Record<string, unknown>;
    if (typeof record.tag !== "string" || !record.tag) return [];
    const source =
      record.source === "model" || record.source === "rule"
        ? record.source
        : "user";
    return [
      {
        tag: record.tag,
        source,
        confidence:
          typeof record.confidence === "number" ? record.confidence : null
      }
    ];
  });
}

export interface AIFeedbackResponse {
  success: boolean;
  /** 保存后的反馈；后端直接返回反馈那一行，由 setMessageFeedback 统一放到这里 */
  feedback: AIFeedback | null;
}

export interface AITagsResponse {
  success: boolean;
  tags: AITag[];
}

const prefix = "/api/ai";
const itemPath = (id: string) => encodeURIComponent(id);
/** 组件自己用 ElMessage 报错,静默请求避免 http 层再弹一次全局提示 */
const quiet = { silent: true };

/** 后端用 HTTP 200 + success:false 表示业务失败时也当成失败 */
function assertOk<
  T extends { success?: boolean; error?: string; message?: string }
>(response: T): T {
  if (response?.success === false)
    throw new Error(
      response.error || response.message || "操作失败，请稍后重试"
    );
  return response;
}

/** 备注去掉首尾空白,空的不传;原因没选也不传 */
function feedbackBody(input: AIFeedbackInput) {
  const comment = input.comment?.trim();
  return {
    rating: input.rating,
    ...(input.reason ? { reason: input.reason } : {}),
    ...(comment ? { comment } : {})
  };
}

/**
 * 提交反馈后服务端返回的反馈：后端直接返回反馈那一行（带 rating），旧约定包在 feedback 里的也认；取不到时 null。
 * 以前只读 feedback，真实后端下按钮不高亮、再点会重复提交而不是取消
 */
export function savedFeedback(response: unknown): AIFeedback | null {
  if (!response || typeof response !== "object") return null;
  const wrapped = (response as { feedback?: AIFeedback | null }).feedback;
  if (wrapped && typeof wrapped === "object") return wrapped;
  const rating = (response as { rating?: unknown }).rating;
  return rating === 1 || rating === -1 ? (response as AIFeedback) : null;
}

/** 提交或修改一条消息的反馈(同一用户同一条消息只会有一条,后端 upsert) */
export async function setMessageFeedback(
  messageId: string,
  input: AIFeedbackInput
): Promise<AIFeedbackResponse> {
  const response = await http.request<
    Partial<AIFeedbackResponse> & { error?: string; message?: string }
  >(
    "post",
    `${prefix}/messages/${itemPath(messageId)}/feedback`,
    { data: feedbackBody(input) },
    quiet
  );
  assertOk(response);
  return { success: true, feedback: savedFeedback(response) };
}

/** 取消反馈 */
export async function clearMessageFeedback(messageId: string) {
  const response = await http.request<{ success: boolean }>(
    "delete",
    `${prefix}/messages/${itemPath(messageId)}/feedback`,
    undefined,
    quiet
  );
  assertOk(response);
  return response;
}

/** 替换会话的用户标签;去重、去掉空值。model/rule 建议由后端保留 */
export async function setSessionTags(sessionId: string, tags: string[]) {
  const response = await http.request<AITagsResponse>(
    "put",
    `${prefix}/sessions/${itemPath(sessionId)}/tags`,
    { data: { tags: [...new Set(tags.filter(Boolean))] } },
    quiet
  );
  assertOk(response);
  return response;
}

/** 从 http 层抛出的错误里取一句用户能看懂的话 */
export function aiQualityErrorText(error: unknown): string {
  const err = error as {
    response?: { status?: number; data?: unknown };
    message?: unknown;
  } | null;
  const data = err?.response?.data;
  if (data && typeof data === "object") {
    const record = data as Record<string, unknown>;
    const text = record.message ?? record.error ?? record.detail ?? record.msg;
    if (typeof text === "string" && text.trim()) return text;
    // FastAPI 的参数校验错误:detail 是 [{loc, msg}]
    if (Array.isArray(text) && text.length && typeof text[0]?.msg === "string")
      return text[0].msg;
  }
  if (typeof data === "string") {
    const text = data.trim();
    // 反向代理返回的 HTML 页面不给用户看
    if (text && !text.startsWith("<") && text.length <= 200) return text;
  }
  const status = err?.response?.status;
  if (status) return `请求失败（HTTP ${status}）`;
  if (typeof err?.message === "string" && err.message) return err.message;
  return "操作失败，请稍后重试";
}
