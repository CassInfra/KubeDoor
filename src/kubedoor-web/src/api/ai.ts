import { createSseParser, type SseFrame } from "@/utils/ai";
import type { AIFeedback, AITag } from "./aiQuality";
import type {
  LogBindingCondition,
  LogColumnNote,
  LogCorrelationKey,
  LogDurationUnit,
  LogLevelKey,
  LogScanGroup,
  LogScanResult,
  LogSemanticField,
  LogSourceCorrelation,
  LogSourceKind,
  LogSuggestedBinding
} from "./system";

/** DeepSeek 思考强度；null 表示用模型默认（high），请求里不带参数 */
export type AIReasoningEffort = "off" | "low" | "high" | "max";

export interface AIProvider {
  base_url: string;
  api_key: string;
  model: string;
  /** 上下文窗口（token）；null 表示由服务端按模型推断 */
  max_input_tokens?: number | null;
  /** 最大输出（token）；null 表示由服务端按模型推断 */
  max_output_tokens?: number | null;
  /** 压缩阈值（0.2–0.8，上下文达到窗口的这个比例时自动摘要）；null 表示默认 0.5 */
  compression_ratio?: number | null;
  reasoning_effort?: AIReasoningEffort | null;
}

export interface AIProviderSummary {
  base_url: string;
  model: string;
  /** 上下文窗口（token）；null 表示由服务端按模型推断 */
  max_input_tokens?: number | null;
  /** 最大输出（token）；null 表示由服务端按模型推断 */
  max_output_tokens?: number | null;
  /** 压缩阈值（0.2–0.8，上下文达到窗口的这个比例时自动摘要）；null 表示默认 0.5 */
  compression_ratio?: number | null;
  reasoning_effort?: AIReasoningEffort | null;
}

/** 网页 AI 助手用哪个模型：wecom 统一全局模型（管理员配置，所有账号共用），custom 自己填写的 */
export type AIProviderMode = "wecom" | "custom";

/** 请求里的模型参数：自定义模型的完整配置，或者用统一全局模型（API Key 只在服务端） */
export type AIProviderRequest = AIProvider | { source: "wecom" };

/** 统一全局模型（bootstrap 返回，只读展示；不含 API Key） */
export interface AISharedModel {
  /** Base URL 和模型名都配好了，网页可以直接用 */
  available: boolean;
  base_url: string;
  model: string;
  max_input_tokens: number | null;
  max_output_tokens: number | null;
  compression_ratio: number | null;
  reasoning_effort: AIReasoningEffort | null;
  /** API Key 是否已配置（只有是否，不返回 Key 本身） */
  api_key_set: boolean;
}

export type IMPlatform = "wecom" | "feishu";
export type IMGroupPolicy = "disabled" | "mention" | "allowlist";
export type FeishuDomainPreset = "feishu" | "lark" | "custom";

export interface SharedModelConfig {
  available: boolean;
  configured: boolean;
  base_url: string;
  model: string;
  max_input_tokens: number | null;
  max_output_tokens: number | null;
  compression_ratio: number | null;
  reasoning_effort: AIReasoningEffort | null;
  api_key_set: boolean;
  updated_by?: string;
  updated_at?: string;
}

export interface SharedModelInput {
  base_url: string;
  api_key?: string;
  model: string;
  max_input_tokens: number | null;
  max_output_tokens: number | null;
  compression_ratio: number | null;
  reasoning_effort: AIReasoningEffort | null;
}

/** 腾讯云凭证（管理员配置；接口只返回是否已保存，不返回 SecretId / SecretKey） */
export interface TencentCloudConfig {
  enabled: boolean;
  configured: boolean;
  secret_id_set: boolean;
  secret_key_set: boolean;
  /** 默认地域，tccli 命令不带 --region 时使用 */
  region: string;
  updated_by?: string | null;
  updated_at?: string | null;
}

/** 保存腾讯云凭证：留空表示保持已保存的值；开启时两项都必须有 */
export interface TencentCloudInput {
  enabled: boolean;
  secret_id?: string;
  secret_key?: string;
  region?: string;
}

export interface TencentCloudTestResult {
  success: boolean;
  message: string;
  account_id?: string;
  user_id?: string;
  arn?: string;
}

export interface IMBotCredentials {
  bot_id?: string;
  app_id?: string;
  domain_preset?: FeishuDomainPreset;
  custom_domain?: string;
}

export interface IMBotModelOverrideInput extends AIProviderSummary {
  api_key?: string;
}

export interface IMBot {
  id: string;
  platform: IMPlatform;
  name: string;
  enabled: boolean;
  configured: boolean;
  connected: boolean;
  authenticated: boolean;
  reconnecting: boolean;
  error?: string | null;
  credentials: IMBotCredentials;
  secret_set: boolean;
  session_idle_minutes: number;
  group_policy: IMGroupPolicy;
  allowed_chat_ids: string[];
  model_override?: (AIProviderSummary & { api_key_set?: boolean }) | null;
  unbound_username?: string | null;
  unbound_default_env?: string | null;
  updated_by?: string;
  updated_at?: string;
}

export interface IMBotInput {
  platform: IMPlatform;
  name: string;
  enabled: boolean;
  credentials: IMBotCredentials & {
    bot_secret?: string;
    app_secret?: string;
  };
  session_idle_minutes: number;
  group_policy: IMGroupPolicy;
  allowed_chat_ids: string[];
  model_override?: IMBotModelOverrideInput | null;
  unbound_username?: string | null;
  unbound_default_env?: string | null;
}

export interface IMUser {
  bot_id: string;
  bot_name?: string;
  platform: IMPlatform;
  external_user_id: string;
  username: string | null;
  default_env: string | null;
  current_env: string | null;
  remark: string | null;
  self_name: string | null;
  bound_by: string | null;
  bound_at: string | null;
  first_seen_at: string;
  last_seen_at: string;
  pending_approvals: number;
}

export interface IMBindingState {
  enabled: boolean;
  connected: boolean;
  platforms: IMPlatform[];
  bots: {
    id: string;
    name: string;
    platform: IMPlatform;
    enabled: boolean;
    connected: boolean;
  }[];
  members: {
    bot_id: string;
    bot_name?: string;
    platform: IMPlatform;
    external_user_id: string;
    self_name: string | null;
    bound_by: string | null;
    bound_at: string | null;
    last_seen_at: string;
  }[];
  code_minutes: number;
}

export interface AIResource {
  namespace?: string;
  name: string;
}

export interface AIScope {
  env: string;
  /** 单一会话模式的集群范围，首项对应 env */
  envs?: string[];
  namespace: string | null;
  deployment: AIResource | null;
  pod: AIResource | null;
}

export interface AICluster {
  env: string;
  online: boolean;
  configured: boolean;
  /** 当前用户对该集群的有效权限:admin 管理员 / rw 读写 / read 只读(看不到的集群不会返回) */
  permission?: "admin" | "rw" | "read";
  context?: string;
  test_status?: string;
}

export interface AISkill {
  id?: string;
  name: string;
  description?: string;
}

export interface AIBootstrap {
  enabled: boolean;
  username: string;
  /** 全局角色:admin / cluster_admin / rw / read / none */
  permission: string;
  /** 是否系统管理员 */
  is_admin?: boolean;
  /** 后端已支持单轮多集群范围及独立会话状态查询 */
  multi_cluster_runs?: boolean;
  clusters: AICluster[];
  skills: AISkill[];
  /** 统一全局模型；旧版 AI 服务没有这个字段 */
  shared_model?: AISharedModel | null;
  /** 管理员是否已配置公网分享；旧版 AI 服务没有这个字段 */
  public_share_configured?: boolean;
}

export interface AITool {
  id: string;
  action_id?: string;
  tool_call_id?: string;
  name: string;
  status: string;
  env?: string;
  namespace?: string;
  source?: string;
  observed_at?: string;
  freshness?: string;
  truncated?: boolean;
  arguments?: unknown;
  command?: unknown;
  diff?: unknown;
  preview?: unknown;
  result?: unknown;
  error?: string;
  pending?: boolean;
}

/** 模型思考（DeepSeek reasoning_content）；call_ids 为空表示最终回答前的那段 */
export interface AIReasoningBlock {
  text: string;
  call_ids: string[];
}

export interface AIMessage {
  id: string;
  role: string;
  content: string;
  scope?: AIScope;
  tools?: AITool[];
  created_at?: string;
  memories?: AIMemoryAttachment[];
  /** 模型思考，按输出顺序和工具调用对齐；旧消息和没有思考的模型是空数组 */
  reasoning?: AIReasoningBlock[];
  /** 分享页：查看人对这条消息的集群没有只读权限，工具调用的参数和结果没有返回 */
  tools_hidden?: boolean;
  /** 会话本人对这条助手消息的 👍/👎（meta=1 时返回；分享页不返回） */
  feedback?: AIFeedback | null;
  /** 所属任务；旧版 AI 服务和分享页可能没有 */
  run_id?: string | null;
  /** steer = 执行中补充的消息（role=user）；其它消息为空 */
  kind?: string | null;
  steer_state?: AISteerState | null;
  /** 补充的发送时间；送达后 created_at 是送达时间（AI 在这个位置看到它） */
  queued_at?: string | null;
  /** 本轮回复耗时（毫秒）：服务端在任务结束时记录，只带在该轮最后一段回答上 */
  elapsed_ms?: number;
}

/** 会话来源：chat 网页对话（含批量执行的独立会话），mcp 外部 MCP 客户端调用（每次调用一个会话） */
export type AISessionOrigin = "chat" | "mcp";

/** 执行中补充：queued 排队中，delivered 已交给 AI，dropped 未送达（停止、失败、服务重启） */
export type AISteerState = "queued" | "delivered" | "dropped";

/** 输入框上方排队区里的一条补充（前端状态）：sending 正在提交，queued 等 AI 读取，dropped 任务结束时还没送达 */
export interface AISteerItem {
  id: string;
  content: string;
  state: "sending" | "queued" | "dropped";
  queued_at?: string | null;
}

/** GET /sessions/active：本人网页会话里进行中的任务 */
export interface AIActiveRun {
  session_id: string;
  run_id: string;
  status: string;
  /** chat 网页对话；mcp 外部 MCP 发起（不通知、不自动批准） */
  origin?: string;
  title?: string;
  updated_at?: string;
}

/** POST /runs/{rid}/steer-now：服务端停止本轮（排队的补充保留），用它们开始的新一轮 */
export interface AISteerNowResult {
  run_id: string;
  status: string;
  /** 新一轮的提问：排队的补充按发送顺序用空行连接，id 是第一条补充的 id */
  message?: AIMessage;
}

/** GET /runs/{rid}：任务状态和待批准的操作（后台自动批准用） */
export interface AIRunDetail {
  id: string;
  session_id: string;
  status: string;
  origin?: string;
  scope?: AIScope;
  event_seq?: number;
  pending_actions?: Record<string, unknown>[];
}

/** 后台会话的提醒（store 产生，对话框取走后用 ElNotification 显示） */
export interface AINotice {
  id: string;
  sessionId: string;
  message: string;
  type: "success" | "warning" | "info" | "error";
}

export interface AIMemoryAttachment {
  id: string;
  title: string;
  content: string;
  version: number;
}

export interface AIMemorySummary {
  id: string;
  title: string;
  version: number;
  created_by: string;
  updated_by: string;
  created_at: string;
  updated_at: string;
}

export interface AIMemory extends AIMemorySummary {
  content: string;
}

export interface AIMemoryDraft {
  title: string;
  content: string;
}

/** 一轮的模型用量（kubedoor_ai_runs.usage，done 事件里也会带上） */
export interface AIUsage {
  model_calls?: number;
  input_tokens?: number;
  output_tokens?: number;
  cache_read_tokens?: number;
  reasoning_tokens?: number;
  /** 主 Agent 最近一次请求的输入，即当前上下文大小 */
  last_input_tokens?: number;
  max_input_tokens?: number;
}

export interface AISession {
  id: string;
  title: string;
  created_at?: string;
  updated_at?: string;
  messages?: AIMessage[];
  active_run?: AIRun | string | null;
  /** 最近一轮的用量，用来显示上下文占用 */
  usage?: AIUsage | null;
  draft?: boolean;
  /** 搜索结果里命中的那段消息 */
  snippet?: string;
  /** 会话列表：是否正在分享 */
  shared?: boolean;
  /** 会话详情：分享码（分享链接里的随机码），null 表示没有分享 */
  share_code?: string | null;
  shared_at?: string | null;
  /** 会话列表：是否有公网分享快照 */
  public_shared?: boolean;
  /** 会话详情：公网分享地址（Cloudflare Workers），null 表示没有发布 */
  public_share_url?: string | null;
  public_shared_at?: string | null;
  /** 会话归属的用户名（管理员「系统管理员视图」时返回） */
  username?: string;
  /** 软删除时间：非空表示用户已从自己的列表删除，分享已失效，管理员仍可看到 */
  deleted_at?: string | null;
  deleted_by?: string | null;
  /** 会话详情：管理员查看他人或已删除的会话时为 true，只能查看 */
  read_only?: boolean;
  /** 故障类型标签（user 确认的 + rule/model 建议） */
  tags?: AITag[];
  tag_suggestions?: AITag[];
  /** 最近一轮的提示词版本 hash（prompt_hash + 快照） */
  prompt_hash?: string | null;
  /** 会话来源；旧版 AI 服务没有时按 chat */
  origin?: AISessionOrigin;
  /** 列表：会话里进行中任务的状态（running / waiting_approval）和 id，没有时为空 */
  active_status?: string | null;
  active_run_id?: string | null;
  /** 会话详情：最近一个任务（MCP 旧记录没有返回时用来说明原因） */
  last_run?: {
    id: string;
    status: string;
    error?: string | null;
    origin?: string;
  } | null;
}

/** 复盘包可以包含的附加内容 */
export type AISessionExportInclude =
  | "tools"
  | "prompt"
  | "skills"
  | "catalog"
  | "reasoning";
export const AISessionExportIncludes: AISessionExportInclude[] = [
  "tools",
  "prompt",
  "skills",
  "catalog",
  "reasoning"
];
/** 单个工具结果最多保留的字符数，超出按头尾截断 */
export const DEFAULT_MAX_TOOL_RESULT = 65536;

/** 复盘包导出选项 */
export interface AISessionExportOptions {
  format?: "md" | "json";
  /** all 整个会话；recent 只取最近 rounds 轮 */
  range?: "all" | "recent";
  rounds?: number;
  include?: AISessionExportInclude[];
  maxToolResult?: number;
}

/** 导出结果：filename 是服务端建议的文件名，旧接口只返回 Markdown 文本时没有 */
export interface AISessionExport {
  filename?: string;
  content: string;
}

/** 开关分享的结果 */
export interface AIShareState {
  id: string;
  shared: boolean;
  share_code: string | null;
  shared_at: string | null;
}

/** 分享页看到的会话：匿名，不含会话 id 和账号 */
export interface AIShareView {
  title: string;
  shared_at: string;
  updated_at: string;
  /** 进行中的一轮；回答要等这一轮结束才写进消息 */
  active_run: { status: string } | null;
  messages: AIMessage[];
}

/** 公网分享（Cloudflare Workers）的管理配置；API Token 只返回是否已设置 */
export interface AIPublicShareConfig {
  configured: boolean;
  account_id: string;
  worker_name: string;
  kv_namespace_id: string;
  public_base_url: string;
  api_token_set: boolean;
  updated_by: string | null;
  updated_at: string | null;
  /** 保存并部署后检查公网地址的结果；能打开为 null，否则是提醒文字 */
  warning?: string | null;
}

/** 管理页保存 / 测试时提交的 Cloudflare 配置；API Token 留空表示沿用已保存的 */
export interface AIPublicShareConfigInput {
  account_id: string;
  api_token?: string;
  worker_name: string;
  kv_namespace_id: string;
  public_base_url: string;
}

/** 发布 / 取消公网分享的结果；public_url 是 Cloudflare Worker 上的快照地址 */
export interface AIPublicShareState {
  id: string;
  public_shared: boolean;
  public_share_code: string | null;
  public_shared_at: string | null;
  public_url: string | null;
  message_count?: number;
}

export interface AIRun {
  id: string;
  status: string;
  event_seq?: number;
  scope?: AIScope;
  pending_actions?: Record<string, unknown>[];
  /** chat 网页对话；mcp 外部 MCP 客户端发起（在浏览器链接里等待批准） */
  origin?: string;
  /** 会话详情恢复用：排队中（还没交给 AI）的补充 */
  queued?: AIMessage[];
  /** 从这个事件序号之后重放：之前的输出已经落成消息（执行中补充分段） */
  resume_seq?: number;
}

export type AIBatchMode = "shared" | "independent";

/** 独立会话模式下每个集群的排队和运行状态 */
export interface AIBatchItem {
  env: string;
  /** 这个集群对应的会话；创建失败时为空 */
  sessionId: string;
  runId: string;
  status: string;
  error?: string;
  /** 最近一条助手回答的前几十个字，批量面板里快速看结果 */
  snippet?: string;
}

export interface AIEvent {
  seq: number;
  type: string;
  data: Record<string, any> | string;
}

export interface AIConnection {
  env: string;
  configured?: boolean;
  context?: string;
  server?: string;
  test_status?: string;
  tested_at?: string;
  updated_at?: string;
  version?: number;
  error?: string;
  /** upload：管理员手动上传；agent-install：网页安装 Agent 时用 Agent 服务账号自动配置 */
  origin?: "upload" | "agent-install";
}

export interface WeComConfig {
  enabled: boolean;
  configured: boolean;
  connected: boolean;
  authenticated: boolean;
  reconnecting: boolean;
  error?: string | null;
  bot_id?: string;
  base_url?: string;
  model?: string;
  max_input_tokens?: number | null;
  max_output_tokens?: number | null;
  compression_ratio?: number | null;
  reasoning_effort?: AIReasoningEffort | null;
  /** 对话空闲多少分钟后，新消息自动进入新对话；0 表示关闭 */
  session_idle_minutes?: number;
  /** Bot Secret / 模型 API Key 是否保存过（不返回值本身；不叫 has_* 是因为 *_secret、*_api_key 会被服务端打码） */
  bot_secret_set: boolean;
  api_key_set: boolean;
  updated_by?: string;
  updated_at?: string;
}

export interface WeComUser {
  wecom_userid: string;
  username: string | null;
  default_env: string | null;
  current_env: string | null;
  /** 管理员写的备注(比如姓名) */
  remark: string | null;
  /** 成员在企微里发「我是 张三」自报的名字,只用于辨认 */
  self_name: string | null;
  /** 绑定人:管理员绑定是管理员账号,成员用绑定码自助绑定是他本人的账号 */
  bound_by: string | null;
  bound_at: string | null;
  first_seen_at: string;
  last_seen_at: string;
  pending_approvals: number;
}

/** 当前花折账号绑定的企微成员(右上角用户菜单「绑定企业微信」) */
export interface WeComBinding {
  /** 管理员是否启用了企微机器人 */
  enabled: boolean;
  connected: boolean;
  members: {
    wecom_userid: string;
    self_name: string | null;
    bound_by: string | null;
    bound_at: string | null;
    last_seen_at: string;
  }[];
  /** 绑定码有效分钟数 */
  code_minutes: number;
}

/** 未绑定成员的默认权限账号和默认集群 */
export interface WeComUnbound {
  unbound_username: string | null;
  unbound_default_env: string | null;
}

export type AIMcpTransport = "streamable_http" | "sse";
/** 调用审批：readonly 声明只读的工具自动执行、其余需批准；never 全部自动执行；always 每次都需批准 */
export type AIMcpApproval = "readonly" | "never" | "always";

export interface AIMcpTool {
  name: string;
  title?: string | null;
  description?: string;
  /** MCP 服务声明了只读（readOnlyHint） */
  read_only: boolean;
}

export interface AIMcpServerInfo {
  name?: string;
  title?: string;
  version?: string;
  instructions?: string;
  protocol_version?: string;
}

/** 当前账号自己接入的外部 MCP（AI 助手的「MCP 管理」）；请求头只回显名称 */
export interface AIMcpServer {
  id: string;
  name: string;
  transport: AIMcpTransport;
  url: string;
  headers: { name: string }[];
  enabled: boolean;
  approval: AIMcpApproval;
  tools: AIMcpTool[];
  server_info?: AIMcpServerInfo | null;
  tools_at?: string | null;
  checked_at?: string | null;
  last_error?: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface AIMcpServerInput {
  name: string;
  transport: AIMcpTransport;
  url: string;
  /** 编辑时值留空表示沿用已保存的同名请求头 */
  headers: { name: string; value: string }[];
  approval: AIMcpApproval;
  enabled: boolean;
}

export interface AIMcpTestResult {
  success: boolean;
  error?: string | null;
  tools: AIMcpTool[];
  server_info?: AIMcpServerInfo | null;
}

/** 历史日志「AI 生成说明」的请求：扫描结果（只放勾选的组）、KubeDoor 集群、已有配置的名字、管理员补充说明 */
export interface LogDescribeRequest {
  scan: {
    groups: LogScanGroup[];
    connection: LogScanResult["connection"];
    /** 扫描超时只返回了一部分 */
    partial?: boolean;
    notes?: string[];
    /** 扫描按规则给的绑定建议（只有勾选的组） */
    suggested_bindings?: LogSuggestedBinding[];
  };
  clusters: { env: string; aliases: string[] }[];
  existing: {
    sources: { id: string; name: string }[];
    correlation_keys: { key: string; label: string }[];
    architecture: string;
  };
  /** 管理员补充说明（≤ 4000） */
  hint: string;
}

/** 草稿里的日志源：group 是扫描结果里组的 ref */
export interface LogDraftSource {
  group: string;
  id: string;
  name: string;
  kind: LogSourceKind;
  description: string;
  time_field: string;
  fields: Partial<Record<LogSemanticField, string>>;
  duration_unit?: LogDurationUnit;
  level_values?: Partial<Record<LogLevelKey, string[]>>;
  cluster_field?: string;
  default_target?: string;
  columns?: LogColumnNote[];
  correlations?: LogSourceCorrelation[];
}

export interface LogDraftBinding {
  env: string;
  /** 草稿里的日志源 id，或者已有日志源的 id */
  source: string;
  target: string;
  conditions: LogBindingCondition[];
  note: string;
}

export interface LogDraft {
  sources: LogDraftSource[];
  correlation_keys: LogCorrelationKey[];
  bindings: LogDraftBinding[];
  cluster_notes: { env: string; note: string }[];
  architecture: string;
}

export interface LogDescribeResult {
  draft: LogDraft;
  /** 被丢掉的项等说明 */
  notes: string[];
  model: string;
}

/** 网络架构说明「AI 优化」摘要的请求（摘要和正文至少一个不为空） */
export interface ArchitectureSummaryRequest {
  /** 可多行，≤ 300 */
  summary: string;
  /** 正文，≤ 20000 */
  architecture: string;
  /** 说明名称，≤ 50 */
  name: string;
  envs: string[];
}

export interface ArchitectureSummaryResult {
  /** 优化后的摘要（≤ 300，可多行，纯文本） */
  summary: string;
  model: string;
}

/** 「AI 生成明细」的分析方式：quick 快速分析（固定清单只读采集 + 一次流式生成），deep 深度分析（AI 自己调只读工具调查，再流式撰写） */
export type ArchitectureDraftMode = "quick" | "deep";

export interface ArchitectureDraftRequest {
  /** 分析的集群：这套说明适用集群里的第一个 */
  env: string;
  mode: ArchitectureDraftMode;
  /** ≤ 300，作为分析重点 */
  summary: string;
  /** 原有正文（≤ 20000），作为参考发给模型 */
  architecture: string;
  /** ≤ 50 */
  name: string;
}

/** 读集群的通道：agent 经 Agent，direct 用该集群保存的 AI Kubeconfig 直连 */
export type ArchitectureDraftSource = "agent" | "direct";

export interface ArchitectureDraftDone {
  chars: number;
  /** 正文超过 20000 字，服务端已截断 */
  truncated: boolean;
  /** 需要管理员知道的说明（压缩了什么、哪些资源没读到等），可能为空 */
  notes: string[];
  elapsed_ms: number;
  model: string;
  env: string;
  mode: ArchitectureDraftMode;
  /** 两种通道各读了几次 */
  sources: { agent: number; direct: number };
  tool_calls: number;
}

/** 生成明细的 SSE 事件（服务端每帧 `event: <type>` + `data: <JSON>`） */
export type ArchitectureDraftEvent =
  | {
      type: "start";
      /** source 是首选通道 */
      data: {
        env: string;
        mode: ArchitectureDraftMode;
        source: ArchitectureDraftSource;
        model: string;
      };
    }
  | {
      type: "status";
      /** text 是一行中文状态，直接显示；quick：collect → write，deep：collect → investigate → write */
      data: { phase: "collect" | "investigate" | "write"; text: string };
    }
  /** 正文增量，按顺序追加 */
  | { type: "delta"; data: { text: string } }
  | { type: "done"; data: ArchitectureDraftDone }
  /** 出错，流随后结束；已发出的 delta 保留 */
  | { type: "error"; data: { code: string; message: string } };

export class AIRequestError extends Error {
  constructor(
    message: string,
    public status: number,
    public code?: string
  ) {
    super(message);
    this.name = "AIRequestError";
  }
}

const prefix = "/api/ai";
const itemPath = (id: string) => encodeURIComponent(id);

async function assertResponse(response: Response): Promise<void> {
  if (response.ok) return;
  // nginx 用 master 校验登录会话,会话失效时这里收到 401:通知全局回登录页(见 utils/http)
  if (response.status === 401) {
    window.dispatchEvent?.(new CustomEvent("kubedoor:unauthorized"));
  }
  let detail = "";
  let code: string | undefined;
  try {
    const body = await response.json();
    const value = body.detail ?? body.error ?? body.message;
    if (typeof value?.code === "string") code = value.code;
    detail =
      typeof value === "string"
        ? value
        : typeof value?.message === "string"
          ? value.message
          : JSON.stringify(value ?? "");
  } catch {
    // Reverse proxies may return HTML. Never insert it into the chat.
  }
  throw new AIRequestError(
    detail || `请求失败（HTTP ${response.status}）`,
    response.status,
    code
  );
}

async function request<T>(
  path: string,
  method = "GET",
  body?: unknown,
  idempotencyKey?: string,
  signal?: AbortSignal,
  timeout = 60000
): Promise<T> {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (signal?.aborted) controller.abort();
  else signal?.addEventListener("abort", abort, { once: true });
  const timer = window.setTimeout(() => controller.abort(), timeout);
  try {
    const headers: Record<string, string> = { Accept: "application/json" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;
    const response = await fetch(`${prefix}${path}`, {
      method,
      headers,
      credentials: "same-origin",
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal
    });
    await assertResponse(response);
    if (response.status === 204) return {} as T;
    return (await response.json()) as T;
  } catch (error) {
    if (error instanceof Error && error.name === "AbortError") {
      if (signal?.aborted) throw error;
      throw new Error("请求超时，请刷新状态后重试；已提交的操作可能仍在运行。");
    }
    throw error;
  } finally {
    window.clearTimeout(timer);
    signal?.removeEventListener("abort", abort);
  }
}

/** 不按 JSON 解析的请求：复盘包这类大文本（服务端直接返回 text/markdown）。带上响应头，文件名在 Content-Disposition 里 */
async function requestText(
  path: string,
  timeout = 180000
): Promise<{ text: string; response: Response }> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeout);
  try {
    const response = await fetch(`${prefix}${path}`, {
      headers: {
        Accept: "text/markdown, text/plain;q=0.9, application/json;q=0.8"
      },
      credentials: "same-origin",
      signal: controller.signal
    });
    await assertResponse(response);
    return { text: await response.text(), response };
  } catch (error) {
    if (error instanceof Error && error.name === "AbortError")
      throw new Error("导出超时，请缩小范围（减少轮数或去掉工具输出）后重试。");
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}

/**
 * Content-Disposition 里的文件名：filename="..." 或 RFC 5987 的 filename*=UTF-8''...。
 * 头里放不了中文时服务端可能给出空或不合法的名字，这时返回 undefined 让前端按标题生成
 */
function fileNameFromDisposition(header: string | null): string | undefined {
  if (!header) return undefined;
  const encoded = /filename\*=([^;]+)/i.exec(header);
  if (encoded) {
    try {
      // filename* 是显式 UTF-8 编码的，中文文件名也合法
      // 格式是 charset'lang'value，去掉前两段
      const decoded = decodeURIComponent(
        encoded[1].replace(/^[\w-]*'[^']*'/, "")
      );
      if (decoded && !/[\u0000-\u001f]/.test(decoded)) return decoded;
    } catch {
      // 编码不对：按没有文件名处理
    }
  }
  const plain = /filename="?([^";]+)"?/i.exec(header);
  const name = plain?.[1]?.trim();
  return name && /^[\x20-\x7e]+$/.test(name) ? name : undefined;
}

/**
 * 服务端返回 {filename, content} 的 JSON 包装，或者直接返回 Markdown / JSON 正文（文件名在响应头里）；
 * 两种都兼容，拿不到文件名就交给前端按会话标题生成。导出的 JSON 文档顶层没有 content
 * 字符串，不会被误当成包装解包
 */
function parseSessionExport(
  text: string,
  disposition?: string | null
): AISessionExport {
  const headerName = fileNameFromDisposition(disposition || null);
  const trimmed = text.trim();
  if (trimmed.startsWith("{")) {
    try {
      const parsed = JSON.parse(trimmed);
      if (
        parsed &&
        typeof parsed === "object" &&
        typeof parsed.content === "string"
      )
        return exportResult(
          parsed.content,
          (typeof parsed.filename === "string" && parsed.filename) || headerName
        );
    } catch {
      // 不是 JSON（比如正文本身以 { 开头）：按纯文本处理
    }
  }
  return exportResult(text, headerName);
}

/** 没有文件名时不带这个字段，调用方按会话标题生成 */
function exportResult(content: string, filename?: string): AISessionExport {
  return filename ? { content, filename } : { content };
}

export const aiApi = {
  bootstrap: () => request<AIBootstrap>("/bootstrap"),
  resources: (
    kind: "namespaces" | "deployments" | "pods",
    scope: AIScope,
    signal?: AbortSignal
  ) => {
    const params = new URLSearchParams({ env: scope.env, kind });
    if (kind !== "namespaces" && scope.namespace)
      params.set("namespace", scope.namespace);
    if (kind === "pods" && scope.deployment) {
      params.set("deployment", scope.deployment.name);
      if (scope.deployment.namespace) {
        params.set("deployment_namespace", scope.deployment.namespace);
      }
    }
    return request<{ items: AIResource[] }>(
      `/resources?${params}`,
      "GET",
      undefined,
      undefined,
      signal
    );
  },
  /**
   * 会话列表；query 非空时按标题和消息内容搜索。
   * all=true（仅管理员）返回所有用户的网页会话，含已软删除的，每条带 username / deleted_at。
   * origin 由服务端过滤：chat 只要对话（默认），mcp 只要外部 MCP 调用记录
   */
  sessions: (query = "", all = false, origin: AISessionOrigin = "chat") => {
    const params = new URLSearchParams();
    if (query) params.set("q", query);
    if (all) params.set("all", "1");
    params.set("origin", origin);
    return request<{ sessions: AISession[] }>(`/sessions?${params}`);
  },
  /** 本人网页会话里进行中的任务：后台会话的徽标、提醒和自动批准用 */
  activeRuns: (signal?: AbortSignal) =>
    request<{ runs: AIActiveRun[] }>(
      "/sessions/active",
      "GET",
      undefined,
      undefined,
      signal,
      15000
    ),
  /** 任务状态和待批准的操作（只限本人） */
  runDetail: (id: string) => request<AIRunDetail>(`/runs/${itemPath(id)}`),
  /** 执行中补充：id 由前端生成，同一个 id 重试不会重复收下 */
  steer: (runId: string, id: string, message: string) =>
    request<{ message: AIMessage }>(
      `/runs/${itemPath(runId)}/messages`,
      "POST",
      { id, message }
    ),
  /** 撤回还没交给 AI 的补充 */
  withdrawSteer: (runId: string, id: string) =>
    request<{ id: string; withdrawn: boolean }>(
      `/runs/${itemPath(runId)}/messages/${itemPath(id)}`,
      "DELETE"
    ),
  /** 立即发送：打断当前这一轮，马上用排队的补充开始新一轮；模型参数和批准一样由前端给 */
  steerNow: (runId: string, provider: AIProviderRequest) =>
    request<AISteerNowResult>(`/runs/${itemPath(runId)}/steer-now`, "POST", {
      provider
    }),
  createSession: (key: string, title = "新会话") =>
    request<AISession>("/sessions", "POST", { title }, key),
  /** 会话详情；all=true 时管理员可以打开他人和已删除的会话（服务端返回 read_only） */
  session: (id: string, signal?: AbortSignal, all = false, meta = false) => {
    const params = new URLSearchParams();
    if (all) params.set("all", "1");
    if (meta) params.set("meta", "1");
    const suffix = params.toString();
    return request<AISession>(
      `/sessions/${itemPath(id)}${suffix ? `?${suffix}` : ""}`,
      "GET",
      undefined,
      undefined,
      signal
    );
  },
  /** 多会话复盘包（ZIP）：一次最多 50 个；管理员可导出他人/已删除会话 */
  exportSessions: async (ids: string[]) => {
    const response = await fetch("/api/ai/sessions/export", {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_ids: ids, format: "zip" })
    });
    if (!response.ok) throw new Error(`导出失败（HTTP ${response.status}）`);
    const blob = await response.blob();
    const disposition = response.headers.get("Content-Disposition") || "";
    const match = disposition.match(/filename\*?=(?:UTF-8''|")?([^";]+)/i);
    const filename = match
      ? decodeURIComponent(match[1].replace(/"/g, ""))
      : `kubedoor-ai-sessions-${new Date().toISOString().slice(0, 10)}.zip`;
    return { blob, filename };
  },
  renameSession: (id: string, title: string) =>
    request<AISession>(`/sessions/${itemPath(id)}`, "PATCH", { title }),
  /** 软删除（本人）：只从自己的列表隐藏并让分享失效，数据库保留，管理员仍可看到 */
  deleteSession: (id: string) => request(`/sessions/${itemPath(id)}`, "DELETE"),
  /** 彻底删除（管理员）：会话、消息、工具调用记录、运行记录都从数据库删除，不可恢复 */
  purgeSession: (id: string) =>
    request(`/sessions/${itemPath(id)}/purge`, "DELETE"),
  /**
   * 复盘包（Markdown 或 JSON）。服务端返回 {filename, content} 的 JSON 包装或直接返回正文都兼容；
   * all=true 时管理员可以导出他人和已删除的会话
   */
  exportSession: async (
    id: string,
    options: AISessionExportOptions = {},
    all = false
  ): Promise<AISessionExport> => {
    const params = new URLSearchParams();
    params.set("format", options.format || "md");
    params.set("range", options.range || "all");
    if (options.range === "recent" && options.rounds)
      params.set("rounds", String(Math.max(1, Math.round(options.rounds))));
    if (options.include?.length)
      params.set("include", options.include.join(","));
    params.set(
      "max_tool_result",
      String(options.maxToolResult ?? DEFAULT_MAX_TOOL_RESULT)
    );
    if (all) params.set("all", "1");
    const { text, response } = await requestText(
      `/sessions/${itemPath(id)}/export?${params}`
    );
    return parseSessionExport(
      text,
      response.headers.get("content-disposition")
    );
  },
  /** 开启 / 关闭会话分享（只有会话本人）；已分享时再开启返回原来的分享码 */
  setShare: (id: string, enabled: boolean) =>
    request<AIShareState>(`/sessions/${itemPath(id)}/share`, "PUT", {
      enabled
    }),
  /** 分享页：任何登录用户凭分享码查看（只读、匿名） */
  sharedSession: (code: string, signal?: AbortSignal) =>
    request<AIShareView>(
      `/shares/${itemPath(code)}`,
      "GET",
      undefined,
      undefined,
      signal
    ),
  /** 发布 / 取消公网分享（Cloudflare Workers 上的脱敏静态快照，只有会话本人） */
  publishPublicShare: (id: string) =>
    request<AIPublicShareState>(
      `/sessions/${itemPath(id)}/public-share`,
      "POST"
    ),
  unpublishPublicShare: (id: string) =>
    request<AIPublicShareState>(
      `/sessions/${itemPath(id)}/public-share`,
      "DELETE"
    ),
  /** 所有登录用户：管理员是否已配置公网分享（只返回 configured，不暴露配置） */
  publicShareStatus: () =>
    request<{ configured: boolean }>("/public-share-status"),
  /** 管理员：Cloudflare 公网分享配置（保存时会自动创建 / 绑定 KV 并部署 Worker） */
  publicShareConfig: () => request<AIPublicShareConfig>("/public-share-config"),
  savePublicShareConfig: (config: AIPublicShareConfigInput) =>
    request<AIPublicShareConfig>("/public-share-config", "PUT", config),
  testPublicShareConfig: (config: AIPublicShareConfigInput) =>
    request<{
      success: boolean;
      account_id: string;
      worker_name: string;
      kv_namespace_id: string;
    }>("/public-share-config/test", "POST", config),
  run: (
    id: string,
    body: {
      message: string;
      scope: AIScope;
      provider: AIProviderRequest;
      skill_ids?: string[];
      memory_ids?: string[];
      /** 重新生成 / 编辑后重发：替换最后一轮 */
      replace_last?: boolean;
    },
    key: string
  ) =>
    request<{ run_id: string; status: string; message?: AIMessage }>(
      `/sessions/${itemPath(id)}/runs`,
      "POST",
      body,
      key
    ),
  runStatuses: (runIds: string[], signal?: AbortSignal) =>
    request<{
      runs: {
        run_id: string;
        status: string;
        error?: string | null;
        snippet?: string | null;
      }[];
    }>("/runs/status", "POST", { run_ids: runIds }, undefined, signal),
  listMemories: (
    params: { search?: string; page?: number; page_size?: number } = {},
    signal?: AbortSignal
  ) => {
    const query = new URLSearchParams({
      search: params.search || "",
      page: String(params.page || 1),
      page_size: String(params.page_size || 20)
    });
    return request<{
      memories: AIMemorySummary[];
      total: number;
      page: number;
      page_size: number;
    }>(`/memories?${query}`, "GET", undefined, undefined, signal);
  },
  memory: (id: string, signal?: AbortSignal) =>
    request<AIMemory>(
      `/memories/${itemPath(id)}`,
      "GET",
      undefined,
      undefined,
      signal
    ),
  createMemory: (draft: AIMemoryDraft) =>
    request<AIMemory>("/memories", "POST", draft),
  updateMemory: (id: string, draft: AIMemoryDraft & { version: number }) =>
    request<AIMemory>(`/memories/${itemPath(id)}`, "PATCH", draft),
  deleteMemory: (id: string, version: number) =>
    request<{ success: boolean }>(
      `/memories/${itemPath(id)}?version=${encodeURIComponent(version)}`,
      "DELETE"
    ),
  summarizeMemory: (
    id: string,
    provider: AIProviderRequest,
    signal?: AbortSignal
  ) =>
    request<AIMemoryDraft>(
      `/sessions/${itemPath(id)}/memory-summary`,
      "POST",
      { provider },
      undefined,
      signal,
      120000
    ),
  generateSessionTitle: (
    id: string,
    message: string,
    provider: AIProviderRequest
  ) =>
    request<{ id: string; title: string; generated: boolean }>(
      `/sessions/${itemPath(id)}/title`,
      "POST",
      { message, provider },
      undefined,
      undefined,
      25000
    ),
  /** 按会话第一条用户提问重新生成标题，覆盖当前名称；all=true 时管理员可以改其他用户的会话 */
  regenerateSessionTitle: (
    id: string,
    provider: AIProviderRequest,
    all = false
  ) => {
    const params = new URLSearchParams();
    if (all) params.set("all", "1");
    const suffix = params.toString();
    return request<{ id: string; title: string; generated: boolean }>(
      `/sessions/${itemPath(id)}/title/regenerate${suffix ? `?${suffix}` : ""}`,
      "POST",
      { provider },
      undefined,
      undefined,
      25000
    );
  },
  /** 对话框打开时异步生成一条运维 / 开发小技巧（30 字以内） */
  opsTip: (provider: AIProviderRequest) =>
    request<{ tip: string }>(
      "/tips",
      "POST",
      { provider },
      undefined,
      undefined,
      15000
    ),
  decision: (
    id: string,
    actionId: string,
    decision: "approve" | "reject",
    provider: AIProviderRequest
  ) =>
    request<{ status?: string }>(`/runs/${itemPath(id)}/decisions`, "POST", {
      action_id: actionId,
      decision,
      provider
    }),
  cancel: (id: string) =>
    request<{ status?: string }>(`/runs/${itemPath(id)}/cancel`, "POST", {}),
  testProvider: (provider: AIProviderRequest) =>
    request<Record<string, any>>("/provider/test", "POST", { provider }),
  /** 以下是当前账号自己接入的外部 MCP；保存、测试、刷新时服务端会连一次 MCP 拿工具列表 */
  mcpServers: () => request<{ servers: AIMcpServer[] }>("/mcp-servers"),
  createMcpServer: (data: AIMcpServerInput) =>
    request<AIMcpServer>("/mcp-servers", "POST", data),
  updateMcpServer: (id: string, data: AIMcpServerInput) =>
    request<AIMcpServer>(`/mcp-servers/${itemPath(id)}`, "PUT", data),
  /** 列表上的启用开关和调用审批：不改连接配置，不重新连接 */
  patchMcpServer: (
    id: string,
    data: { enabled?: boolean; approval?: AIMcpApproval }
  ) => request<AIMcpServer>(`/mcp-servers/${itemPath(id)}`, "PATCH", data),
  deleteMcpServer: (id: string) =>
    request<{ success: boolean }>(`/mcp-servers/${itemPath(id)}`, "DELETE"),
  refreshMcpServer: (id: string) =>
    request<AIMcpServer>(`/mcp-servers/${itemPath(id)}/refresh`, "POST", {}),
  /** 只测试不保存；id 用于沿用已保存的请求头 */
  testMcpServer: (data: AIMcpServerInput & { id?: string }) =>
    request<AIMcpTestResult>("/mcp-servers/test", "POST", data),
  wecomConfig: () => request<WeComConfig>("/wecom"),
  saveWecomConfig: (data: {
    enabled: boolean;
    bot_id: string;
    bot_secret?: string;
    base_url: string;
    api_key?: string;
    model: string;
    max_input_tokens: number | null;
    max_output_tokens: number | null;
    compression_ratio: number | null;
    reasoning_effort: AIReasoningEffort | null;
    session_idle_minutes: number;
  }) => request<WeComConfig>("/wecom", "PUT", data),
  testWecomProvider: (provider: AIProvider) =>
    request<Record<string, any>>("/wecom/test", "POST", { provider }),
  wecomUsers: () =>
    request<{ users: WeComUser[] } & WeComUnbound>("/wecom/users"),
  saveWecomUser: (data: {
    wecom_userid: string;
    username: string;
    default_env?: string | null;
  }) => request<{ success: boolean }>("/wecom/users", "POST", data),
  /** 未绑定成员按 username 的权限使用机器人(null = 必须先绑定);defaultEnv 为 null 时要先切换集群才能提问 */
  saveWecomUnbound: (username: string | null, defaultEnv: string | null) =>
    request<WeComUnbound>("/wecom/unbound", "PUT", {
      username,
      default_env: defaultEnv
    }),
  deleteWecomUser: (userid: string) =>
    request<{ success: boolean }>(`/wecom/users/${itemPath(userid)}`, "DELETE"),
  /** 清理企微成员:下次发消息时按新成员接入(停掉进行中的任务,对话不能再继续) */
  purgeWecomUser: (userid: string) =>
    request<{ success: boolean; sessions: number; stopped: number }>(
      `/wecom/users/${itemPath(userid)}/purge`,
      "POST",
      {}
    ),
  saveWecomRemark: (userid: string, remark: string | null) =>
    request<{ remark: string | null }>(
      `/wecom/users/${itemPath(userid)}/remark`,
      "PUT",
      { remark }
    ),
  /** 以下三个任何登录用户都能用:管理自己账号绑定的企微成员 */
  wecomBinding: () => request<WeComBinding>("/wecom/binding"),
  createWecomBindCode: () =>
    request<{ code: string; expires_at: string; minutes?: number }>(
      "/wecom/binding/code",
      "POST",
      {}
    ),
  unbindWecom: (userid: string) =>
    request<{ success: boolean }>(
      `/wecom/binding/${itemPath(userid)}`,
      "DELETE"
    ),
  /** 公共默认模型（独立于 IM 机器人，供 Web AI 助手、日志说明生成与 IM 机器人默认继承） */
  sharedModelConfig: () => request<SharedModelConfig>("/shared-model"),
  saveSharedModel: (data: SharedModelInput) =>
    request<SharedModelConfig>("/shared-model", "PUT", data),
  testSharedModel: (
    provider: AIProvider | (AIProviderSummary & { api_key?: string })
  ) => request<Record<string, any>>("/shared-model/test", "POST", { provider }),
  /** 腾讯云凭证：开启后 AI 助手才能使用「腾讯云数据库排障」Skill */
  tencentCloudConfig: () => request<TencentCloudConfig>("/tencentcloud"),
  saveTencentCloud: (data: TencentCloudInput) =>
    request<TencentCloudConfig>("/tencentcloud", "PUT", data),
  testTencentCloud: (data: TencentCloudInput) =>
    request<TencentCloudTestResult>("/tencentcloud/test", "POST", data),
  /** 多平台 IM 机器人管理（企业微信 / 飞书等） */
  imBots: () => request<{ bots: IMBot[] }>("/im/bots"),
  createIMBot: (data: IMBotInput) => request<IMBot>("/im/bots", "POST", data),
  updateIMBot: (botId: string, data: IMBotInput) =>
    request<IMBot>(`/im/bots/${itemPath(botId)}`, "PUT", data),
  deleteIMBot: (botId: string) =>
    request<{ success: boolean }>(`/im/bots/${itemPath(botId)}`, "DELETE"),
  saveIMBotUnbound: (
    botId: string,
    username: string | null,
    defaultEnv: string | null
  ) =>
    request<{
      unbound_username: string | null;
      unbound_default_env: string | null;
    }>(`/im/bots/${itemPath(botId)}/unbound`, "PUT", {
      username,
      default_env: defaultEnv
    }),
  imUsers: (botId?: string) =>
    request<{ users: IMUser[] }>(
      botId ? `/im/users?bot_id=${encodeURIComponent(botId)}` : "/im/users"
    ),
  saveIMUser: (data: {
    bot_id: string;
    external_user_id: string;
    username: string;
    default_env?: string | null;
  }) => request<{ success: boolean }>("/im/users", "POST", data),
  deleteIMUser: (botId: string, userid: string) =>
    request<{ success: boolean }>(
      `/im/users/${itemPath(botId)}/${itemPath(userid)}`,
      "DELETE"
    ),
  purgeIMUser: (botId: string, userid: string) =>
    request<{ success: boolean; sessions: number; stopped: number }>(
      `/im/users/${itemPath(botId)}/${itemPath(userid)}/purge`,
      "POST",
      {}
    ),
  saveIMUserRemark: (botId: string, userid: string, remark: string | null) =>
    request<{ remark: string | null }>(
      `/im/users/${itemPath(botId)}/${itemPath(userid)}/remark`,
      "PUT",
      { remark }
    ),
  /** 自助绑定：任何登录用户管理自己账号绑定的 IM 成员 */
  imBinding: () => request<IMBindingState>("/im/binding"),
  createIMBindCode: () =>
    request<{ code: string; expires_at: string; minutes?: number }>(
      "/im/binding/code",
      "POST",
      {}
    ),
  unbindSelfIM: (botId: string, userid: string) =>
    request<{ success: boolean }>(
      `/im/binding/${itemPath(botId)}/${itemPath(userid)}`,
      "DELETE"
    ),
  connections: () => request<{ connections: AIConnection[] }>("/connections"),
  parseConnection: (content: string) =>
    request<{
      contexts: { name: string; namespace?: string; server?: string }[];
      current_context?: string;
    }>("/connections/parse", "POST", { content }),
  testConnection: (env: string, content?: string, context?: string) =>
    request<Record<string, any>>(
      `/connections/${itemPath(env)}/test`,
      "POST",
      content ? { content, context } : {}
    ),
  saveConnection: (env: string, content: string, context: string) =>
    request<AIConnection>(`/connections/${itemPath(env)}`, "PUT", {
      content,
      context
    }),
  deleteConnection: (env: string) =>
    request(`/connections/${itemPath(env)}`, "DELETE")
};

/**
 * 历史日志「AI 生成说明」（仅系统管理员）：用统一全局模型按扫描结果生成配置草稿，不保存。
 * 服务端最长等模型 180 秒，浏览器多等 20 秒；请求体由页面控制在 1.5MB 以内（nginx 限制 2MB）。
 */
export const describeLogSources = (body: LogDescribeRequest) =>
  request<LogDescribeResult>(
    "/log-sources/describe",
    "POST",
    body,
    undefined,
    undefined,
    200000
  );

/**
 * 网络架构说明「AI 优化」摘要（仅系统管理员）：用公共默认模型改写摘要，不保存。
 * 服务端最长等模型 60 秒，浏览器等 90 秒
 */
export const optimizeArchitectureSummary = (
  body: ArchitectureSummaryRequest,
  signal?: AbortSignal
) =>
  request<ArchitectureSummaryResult>(
    "/cluster-architecture/summary",
    "POST",
    body,
    undefined,
    signal,
    90000
  );

/** 生成明细的流超过这么久没有任何数据（服务端每 10 秒发一行心跳）就按连接中断处理 */
const DRAFT_IDLE_TIMEOUT = 60000;
const DRAFT_EVENT_TYPES = new Set([
  "start",
  "status",
  "delta",
  "done",
  "error"
]);

/**
 * 网络架构说明「AI 生成明细」（仅系统管理员）：服务端只读读取集群，用公共默认模型流式生成正文，不保存。
 * 开始流之前的错误（400 / 403 / 404 / 409）抛 AIRequestError；之后每帧 `event: <type>` + `data: <JSON>`
 * 交给 onEvent，不认识的 type、不是 JSON 对象的 data 忽略；读到流结束为止。
 * signal 中止后服务端停止读集群和生成；超过 1 分钟没有任何数据（含心跳）时中止并抛错
 */
export async function streamArchitectureDraft(
  body: ArchitectureDraftRequest,
  signal: AbortSignal,
  onEvent: (event: ArchitectureDraftEvent) => void
): Promise<void> {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (signal.aborted) controller.abort();
  else signal.addEventListener("abort", abort, { once: true });
  let idle = false;
  let timer = 0;
  const arm = () => {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => {
      idle = true;
      controller.abort();
    }, DRAFT_IDLE_TIMEOUT);
  };
  arm();
  try {
    const response = await fetch(`${prefix}/cluster-architecture/draft`, {
      method: "POST",
      headers: {
        Accept: "text/event-stream",
        "Content-Type": "application/json"
      },
      credentials: "same-origin",
      body: JSON.stringify(body),
      signal: controller.signal
    });
    await assertResponse(response);
    if (!response.body)
      throw new Error("浏览器不支持流式响应，请使用现代浏览器。");
    const parser = createSseParser((frame: SseFrame) => {
      // 中止后（含调用方在回调里中止）同一块数据里剩下的帧不再交出
      if (controller.signal.aborted) return;
      const type = frame.event;
      if (!type || !DRAFT_EVENT_TYPES.has(type) || !frame.data) return;
      let data: unknown;
      try {
        data = JSON.parse(frame.data);
      } catch {
        return;
      }
      if (!data || typeof data !== "object" || Array.isArray(data)) return;
      onEvent({ type, data } as ArchitectureDraftEvent);
    });
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    try {
      while (!controller.signal.aborted) {
        const { done, value } = await reader.read();
        if (done) break;
        arm();
        parser.push(decoder.decode(value, { stream: true }));
      }
      parser.push(decoder.decode());
      parser.finish();
    } finally {
      await reader.cancel().catch(() => undefined);
      reader.releaseLock();
    }
  } catch (error) {
    if (idle && !signal.aborted)
      throw new Error("连接中断：超过 1 分钟没有收到服务端的数据");
    throw error;
  } finally {
    window.clearTimeout(timer);
    signal.removeEventListener("abort", abort);
  }
}

export async function streamAIEvents(
  runId: string,
  after: number,
  signal: AbortSignal,
  onEvent: (event: AIEvent) => void
): Promise<void> {
  const response = await fetch(
    `${prefix}/runs/${itemPath(runId)}/events?after=${after}`,
    {
      headers: {
        Accept: "text/event-stream",
        "Last-Event-ID": String(after)
      },
      credentials: "same-origin",
      signal
    }
  );
  await assertResponse(response);
  if (!response.body)
    throw new Error("浏览器不支持流式响应，请使用现代浏览器。");
  const parser = createSseParser((frame: SseFrame) => {
    if (!frame.data || frame.data === "[DONE]") return;
    const parsed = JSON.parse(frame.data);
    const event = {
      seq: Number(parsed.seq ?? frame.id ?? 0),
      type: parsed.type ?? frame.event ?? "message",
      data: parsed.data ?? parsed
    } as AIEvent;
    onEvent(event);
  });
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  try {
    while (!signal.aborted) {
      const { done, value } = await reader.read();
      if (done) break;
      parser.push(decoder.decode(value, { stream: true }));
    }
    parser.push(decoder.decode());
    parser.finish();
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
