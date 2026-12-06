import { http } from "@/utils/http";
import type { PureHttpRequestConfig } from "@/utils/http/types";

export type UpdateStatus = "update_available" | "up_to_date" | "unknown";
export type RunningStatus =
  | "running"
  | "error"
  | "not_running"
  | "not_installed"
  | "offline"
  | "unknown";

export interface ImageDigest {
  tag: string;
  digest: string;
  full?: string;
  started_at?: string;
}

export interface AgentClusterUpdate {
  env: string;
  online: boolean;
  status: UpdateStatus;
  current: ImageDigest;
  latest: ImageDigest;
  message: string;
}

export interface ImageUpdateRow {
  key: string;
  component: string;
  label: string;
  group: "control-plane" | "agent";
  always: boolean;
  installed: boolean;
  running_status: RunningStatus;
  running_text: string;
  current: ImageDigest & { text?: string };
  latest: ImageDigest;
  status: UpdateStatus;
  message: string;
  can_update: boolean;
  workload?: { kind: string; namespace: string; name: string };
  agent_summary?: {
    total: number;
    update_available: number;
    up_to_date: number;
    offline: number;
    unknown: number;
    clusters: AgentClusterUpdate[];
  };
}

export interface ImageUpdatesPayload {
  checked_at: string;
  checking: boolean;
  next_check_at: string;
  local_env: string;
  summary: { update_available: number; up_to_date: number; unknown: number };
  icon_red: boolean;
  rows: ImageUpdateRow[];
}

interface Result<T> {
  success: boolean;
  data: T;
  message?: string;
  error?: string;
}

export interface AgentApplyResult {
  env: string;
  success: boolean;
  error?: string;
  message?: string;
}

export const getImageUpdates = (config?: PureHttpRequestConfig) =>
  http.request<Result<ImageUpdatesPayload>>(
    "get",
    "/api/admin/image-updates",
    {},
    config
  );

export const checkImageUpdates = () =>
  http.request<Result<ImageUpdatesPayload>>(
    "post",
    "/api/admin/image-updates/check",
    { timeout: 120000 },
    { silent: true }
  );

export const applyImageUpdate = (component: string) =>
  http.request<Result<Record<string, unknown>>>(
    "post",
    "/api/admin/image-updates/apply",
    { data: { component }, timeout: 120000 },
    { silent: true }
  );

export const applyAgentImageUpdates = (envs: string[]) =>
  http.request<Result<AgentApplyResult[]>>(
    "post",
    "/api/admin/image-updates/apply-agents",
    { data: { envs }, timeout: 300000 },
    { silent: true }
  );
