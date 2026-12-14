/**
 * Agent 管理页「组件」列的纯函数：组件简称、状态颜色、异常计数；「清理重复组件」弹框的显示文字。
 * 不 import 运行时模块（单测见 tests/agent-install.test.cjs）。
 */
import type {
  AgentComponentRow,
  AgentComponentStatus,
  AgentComponentSummary
} from "@/api/workbench";
import type {
  DedupeAction,
  DedupeItem,
  DedupeResult,
  DedupeState
} from "@/api/agent-install";

/** 清理只针对安装器自己装的、在 kubedoor 命名空间里的采集组件 */
export const CLEANUP_NAMESPACE = "kubedoor";
export const CLEANUP_COMPONENTS = ["vmagent", "kube-state-metrics"];

export const COMPONENT_LABELS: Record<string, string> = {
  "kubedoor-agent": "agent",
  vmagent: "vmagent",
  "kube-state-metrics": "ksm",
  "node-exporter": "node-exporter",
  prometheus: "prometheus"
};

/** 非 kubedoor 命名空间里要清理的采集组件；Prometheus 服务端并按 vmagent 那一行显示 */
export const FOREIGN_COMPONENTS = [
  "vmagent",
  "kube-state-metrics",
  "node-exporter",
  "prometheus"
];

export function componentLabel(name: string): string {
  return COMPONENT_LABELS[name] || name;
}

export function componentChipTone(
  status: AgentComponentStatus | string
): string {
  if (status === "success") return "success";
  if (status === "warning") return "warning";
  if (status === "error") return "error";
  if (status === "skipped") return "skipped";
  return "unknown";
}

export function hasComponentIssue(summary?: AgentComponentSummary): boolean {
  return (
    !!summary && (summary.status === "warning" || summary.status === "error")
  );
}

export function componentIssueCount(
  data: Record<string, AgentComponentSummary>
): number {
  return Object.values(data).filter(hasComponentIssue).length;
}

export function componentChips(summary?: AgentComponentSummary) {
  // 检查失败时后端可能只返回 summary、不带 components；这里兜底，避免单元格渲染报错
  if (!summary || !Array.isArray(summary.components)) return [];
  return summary.components.map(row => ({
    name: row.name,
    label: componentLabel(row.name),
    status: row.status,
    workloads: row.workloads
  }));
}

/** 这一行能不能清理：只有 vmagent / kube-state-metrics，而且 kubedoor 命名空间里确实有它 */
export function cleanableComponent(row: AgentComponentRow): boolean {
  return (
    CLEANUP_COMPONENTS.includes(row.name) &&
    row.namespaces.includes(CLEANUP_NAMESPACE)
  );
}

/** 清理按钮的说明：kubedoor 里的一套之外，别的命名空间还有没有 */
export function cleanupHint(row: AgentComponentRow): string {
  const others = row.namespaces.filter(ns => ns !== CLEANUP_NAMESPACE);
  return others.length
    ? `kubedoor 里有 1 套，${others.join("、")} 里还有；只清理 kubedoor 里的`
    : "kubedoor 里只有这一套，清理后这个集群不再由 KubeDoor 采集指标";
}

// ---------------------------------------------------------------- 清理重复组件

export type DedupeTagType = "success" | "warning" | "danger" | "info";

/** 组件检查结果里装了多套的组件（含只提示不处理的 kubedoor-agent、和 Prometheus 重复的 vmagent） */
export function duplicateComponents(
  summary?: AgentComponentSummary
): AgentComponentRow[] {
  if (!summary || !Array.isArray(summary.components)) return [];
  return summary.components.filter(row => row.duplicate);
}

export function hasDuplicateComponents(
  summary?: AgentComponentSummary
): boolean {
  return duplicateComponents(summary).length > 0;
}

/** 重复摘要，例如「vmagent ×2、ksm ×2」 */
export function duplicateSummary(summary?: AgentComponentSummary): string {
  return duplicateComponents(summary)
    .map(row => `${componentLabel(row.name)} ×${row.workloads}`)
    .join("、");
}

/** 这个集群在非 kubedoor 命名空间里有哪些采集组件（按命名空间去重、排序） */
export function foreignNamespaces(
  summary?: AgentComponentSummary
): string[] {
  if (!summary || !Array.isArray(summary.components)) return [];
  const namespaces = new Set<string>();
  for (const row of summary.components) {
    if (!FOREIGN_COMPONENTS.includes(row.name)) continue;
    for (const namespace of row.namespaces) {
      if (namespace !== CLEANUP_NAMESPACE) namespaces.add(namespace);
    }
  }
  return [...namespaces].sort();
}

export function hasForeignComponents(
  summary?: AgentComponentSummary
): boolean {
  return foreignNamespaces(summary).length > 0;
}

/** 非 kubedoor 组件摘要，例如「vmagent（monitoring）、ksm（ops）」 */
export function foreignSummary(summary?: AgentComponentSummary): string {
  if (!summary || !Array.isArray(summary.components)) return "";
  return summary.components
    .filter(row => FOREIGN_COMPONENTS.includes(row.name))
    .map(row => {
      const namespaces = row.namespaces.filter(
        namespace => namespace !== CLEANUP_NAMESPACE
      );
      return namespaces.length
        ? `${componentLabel(row.name)}（${namespaces.join("、")}）`
        : "";
    })
    .filter(Boolean)
    .join("、");
}

/** 「清理非 kubedoor 组件」里这个集群为什么跳过（不发请求）；空串表示有要清理的组件，要检查 */
export function foreignSkipReason(
  summary?: AgentComponentSummary
): string {
  if (!summary) return "还没有组件检查结果，跳过（可先点「检查组件」）";
  if (summary.status === "skipped") return "Agent 离线，跳过";
  if (!Array.isArray(summary.components) || !summary.components.length)
    return `组件检查没有结果（${summary.summary || "检查失败"}），跳过`;
  return hasForeignComponents(summary)
    ? ""
    : "没有非 kubedoor 命名空间的采集组件，跳过";
}

/** 「清理重复组件」里这个集群为什么跳过（不发请求）；空串表示有重复组件，要检查 */
export function dedupeSkipReason(summary?: AgentComponentSummary): string {
  if (!summary) return "还没有组件检查结果，跳过（可先点「检查组件」）";
  if (summary.status === "skipped") return "Agent 离线，跳过";
  if (!Array.isArray(summary.components) || !summary.components.length)
    return `组件检查没有结果（${summary.summary || "检查失败"}），跳过`;
  return hasDuplicateComponents(summary) ? "" : "没有重复组件，跳过";
}

export const DEDUPE_STATE_TEXT: Record<DedupeState, string> = {
  planned: "待删除",
  deleted: "已删除",
  failed: "失败",
  skipped: "跳过"
};

export function dedupeStateType(state: DedupeState | string): DedupeTagType {
  if (state === "deleted") return "success";
  if (state === "failed") return "danger";
  if (state === "planned") return "warning";
  return "info";
}

export const DEDUPE_ACTION_TEXT: Record<DedupeAction["state"], string> = {
  planned: "将执行",
  done: "已完成",
  failed: "失败"
};

export function dedupeActionType(
  state: DedupeAction["state"] | string
): DedupeTagType {
  if (state === "done") return "success";
  if (state === "failed") return "danger";
  return "info";
}

/** 检查结果里待删除的资源（执行时把它们的 uid 作为 confirm 提交） */
export function dedupePlanned(result?: DedupeResult | null): DedupeItem[] {
  return (result?.items || []).filter(item => item.state === "planned");
}

/**
 * 「说明」列：属于哪套工作负载、ConfigMap 先备份（执行后是备份名）；
 * Helm 的 release 名单独显示成标签，工作负载那一行再提醒会被装回来
 */
export function dedupeItemNotes(item: DedupeItem): string[] {
  const notes: string[] = [];
  const isWorkload =
    !item.workload || item.workload === `${item.kind}/${item.name}`;
  if (!isWorkload) notes.push(`属于 ${item.workload}`);
  if (item.helm && isWorkload) notes.push("下次 helm upgrade 会装回来");
  if (item.backup_name) notes.push(`已备份为 ${item.backup_name}`);
  else if (item.backup) notes.push("删除前先备份");
  return notes;
}

/** 这批资源涉及的 Helm release（去重、排序） */
export function dedupeHelmReleases(items?: DedupeItem[]): string[] {
  return [
    ...new Set((items || []).map(item => item.helm || "").filter(Boolean))
  ].sort();
}

/** 一个集群的检查 / 执行结果写成标签：检查后是要删几项，执行后是删了几项、失败几项 */
export function dedupeOutcome(result: DedupeResult): {
  type: DedupeTagType;
  text: string;
} {
  const items = result.items || [];
  if (result.dry_run) {
    const planned = dedupePlanned(result).length;
    return planned
      ? { type: "warning", text: `将删除 ${planned} 项` }
      : { type: "info", text: "没有要删除的资源" };
  }
  const count = (state: DedupeState) =>
    items.filter(item => item.state === state).length;
  const deleted = count("deleted");
  const failed = count("failed");
  const skipped = count("skipped");
  const actionFailed = (result.actions || []).filter(
    action => action.state === "failed"
  ).length;
  const parts: string[] = [];
  if (deleted) parts.push(`已删除 ${deleted} 项`);
  if (failed) parts.push(`失败 ${failed} 项`);
  if (skipped) parts.push(`跳过 ${skipped} 项`);
  if (actionFailed) parts.push(`${actionFailed} 个后续操作失败`);
  return {
    type: failed || actionFailed ? "danger" : deleted ? "success" : "info",
    text: parts.join("，") || "没有删除任何资源"
  };
}

/** 执行时确认过、但检查之后集群有变化没有处理的 */
export function dedupeStaleText(result?: DedupeResult | null): string {
  const count = result?.stale?.length || 0;
  return count ? `${count} 项检查之后集群有变化，没有处理` : "";
}
