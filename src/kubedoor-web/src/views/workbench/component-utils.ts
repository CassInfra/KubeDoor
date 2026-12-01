/**
 * Agent 管理页「组件」列的纯函数：组件简称、状态颜色、异常计数。
 * 不 import 运行时模块（单测见 tests/agent-install.test.cjs）。
 */
import type {
  AgentComponentStatus,
  AgentComponentSummary
} from "@/api/workbench";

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
