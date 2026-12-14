import yaml from "js-yaml";
import type { PushStatus } from "@/api/vmagent-jobs";

/**
 * 前端只做 YAML 语法和最外层结构的检查，完整的 job_name 校验由 master 做。
 * 返回空串表示通过；否则返回给页面显示的原因。
 */
export function yamlJobsError(text: string): string {
  if (!text || !text.trim()) return "";
  let data: unknown;
  try {
    data = yaml.load(text);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return `YAML 语法错误：${message}`;
  }
  if (data === null || data === undefined) return "";
  if (Array.isArray(data)) return "";
  if (typeof data === "object" && data !== null && "scrape_configs" in data) {
    const list = (data as { scrape_configs?: unknown }).scrape_configs;
    if (Array.isArray(list) || list === undefined || list === null) return "";
    return "scrape_configs 必须是数组";
  }
  return "只支持 YAML 数组，或带 scrape_configs 的对象";
}

export const PUSH_STATUS_LABEL: Record<PushStatus, string> = {
  success: "成功",
  skipped: "已跳过",
  error: "失败"
};

export const PUSH_STATUS_TYPE: Record<
  PushStatus,
  "success" | "warning" | "danger"
> = {
  success: "success",
  skipped: "warning",
  error: "danger"
};

export function vmagentLabel(value: "install" | "reuse" | "unknown"): string {
  if (value === "install") return "已安装";
  if (value === "reuse") return "不安装";
  return "未知";
}

export function vmagentTagType(
  value: "install" | "reuse" | "unknown"
): "success" | "info" | "warning" {
  if (value === "install") return "success";
  if (value === "reuse") return "info";
  return "warning";
}

export function syncLabel(synced: boolean): string {
  return synced ? "已同步" : "待下发";
}

export function syncTagType(synced: boolean): "success" | "warning" {
  return synced ? "success" : "warning";
}

/** 独立任务的状态：没配置且已同步显示「未配置」；没配置但待下发（例如删除后还没下发）显示「待下发」 */
export function clusterConfigLabel(cluster: {
  has_config: boolean;
  cluster_synced: boolean;
}): string {
  if (!cluster.has_config && cluster.cluster_synced) return "未配置";
  return syncLabel(cluster.cluster_synced);
}

export function clusterConfigTagType(cluster: {
  has_config: boolean;
  cluster_synced: boolean;
}): "success" | "warning" | "info" {
  if (!cluster.has_config && cluster.cluster_synced) return "info";
  return syncTagType(cluster.cluster_synced);
}

/** 内置任务：从没下发过显示「未下发」；下发过再按摘要判断是否已同步 */
export function builtinLabel(cluster: {
  builtin_synced: boolean;
  builtin_pushed_at: string | null;
}): string {
  if (!cluster.builtin_pushed_at) return "未下发";
  return syncLabel(cluster.builtin_synced);
}

export function builtinTagType(cluster: {
  builtin_synced: boolean;
  builtin_pushed_at: string | null;
}): "success" | "warning" | "info" {
  if (!cluster.builtin_pushed_at) return "info";
  return syncTagType(cluster.builtin_synced);
}
