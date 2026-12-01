/**
 * Agent 管理页「组件」列的纯函数：组件简称、状态颜色、异常计数。
 * 不 import 运行时模块（单测见 tests/agent-install.test.cjs）。
 */
import type {
  AgentComponentRow,
  AgentComponentStatus,
  AgentComponentSummary
} from "@/api/workbench";

/** 清理只针对安装器自己装的、在 kubedoor 命名空间里的采集组件 */
export const CLEANUP_NAMESPACE = "kubedoor";
export const CLEANUP_COMPONENTS = ["vmagent", "kube-state-metrics"];

export const COMPONENT_LABELS: Record<string, string> = {
  "kubedoor-agent": "agent",
  vmagent: "vmagent",
  "kube-state-metrics": "ksm",
  "node-exporter": "node-exporter"
};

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
