import { http } from "@/utils/http";

/** GET /api/admin/vmagent-jobs 里每个集群的一行 */
export interface VmagentJobsCluster {
  env: string;
  /** 这个集群的独立任务（YAML 数组）；没有配置时是空串 */
  yaml: string;
  has_config: boolean;
  online: boolean;
  /** 按最近一次安装记录判断：install / reuse / unknown（脚本安装的没有记录） */
  vmagent: "install" | "reuse" | "unknown";
  common_synced: boolean;
  cluster_synced: boolean;
  builtin_synced: boolean;
  pushed_at: string | null;
  pushed_by: string | null;
  builtin_pushed_at: string | null;
  builtin_pushed_by: string | null;
}

export interface VmagentJobsState {
  /** 公共任务（所有集群一样） */
  common: string;
  /** 安装清单里的内置任务（只读，用于查看和下发恢复） */
  builtin: string;
  clusters: VmagentJobsCluster[];
  updated_by: string | null;
  updated_at: string | null;
}

export type PushStatus = "success" | "skipped" | "error";

export interface VmagentJobsPushResult {
  env: string;
  status: PushStatus;
  message: string;
}

export interface VmagentJobsPushResponse {
  results: VmagentJobsPushResult[];
  ok: number;
  skipped: number;
  failed: number;
}

type Result<T> = { success: boolean; data: T; message?: string };

/** 读取公共任务、每个集群的独立任务和下发状态 */
export const getVmagentJobs = () =>
  http.request<Result<VmagentJobsState>>(
    "get",
    "/api/admin/vmagent-jobs",
    {},
    { silent: true }
  );

/** 保存公共任务；保存只写控制端，不会自动下发 */
export const saveCommonVmagentJobs = (yaml: string) =>
  http.request<Result<VmagentJobsState>>(
    "put",
    "/api/admin/vmagent-jobs/common",
    {
      data: { yaml }
    }
  );

/** 保存某个集群的独立任务 */
export const saveClusterVmagentJobs = (env: string, yaml: string) =>
  http.request<Result<VmagentJobsState>>(
    "put",
    `/api/admin/vmagent-jobs/clusters/${encodeURIComponent(env)}`,
    { data: { yaml } }
  );

/** 删除某个集群的独立任务 */
export const deleteClusterVmagentJobs = (env: string) =>
  http.request<Result<VmagentJobsState>>(
    "delete",
    `/api/admin/vmagent-jobs/clusters/${encodeURIComponent(env)}`
  );

/**
 * 下发：scope=common 时 envs 不传表示所有集群；scope=cluster 时 env 必填。
 * 下发公共任务到某个集群时会把该集群的独立任务一起写进去。
 */
export const pushVmagentJobs = (data: {
  scope: "builtin" | "common" | "cluster";
  envs?: string[];
  env?: string;
}) =>
  http.request<Result<VmagentJobsPushResponse>>(
    "post",
    "/api/admin/vmagent-jobs/push",
    { data },
    { timeout: 300000 }
  );
