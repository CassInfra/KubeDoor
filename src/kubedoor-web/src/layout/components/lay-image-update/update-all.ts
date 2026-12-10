import type { ImageUpdatesPayload } from "@/api/image-updates";

export type UpdateAllTask =
  | { kind: "agents"; envs: string[]; local: boolean }
  | { kind: "component"; component: string; master: boolean };

/**
 * 一键更新的执行顺序：
 * 1. 业务集群的 agent（不影响 master 调用本集群 agent）
 * 2. 除 master 外的控制端组件
 * 3. 本集群 agent（它重启后 master 才能继续调用它）
 * 4. master（最后更新，重启后 API 会短暂不可用）
 */
export function buildUpdateAllTasks(
  payload: ImageUpdatesPayload
): UpdateAllTask[] {
  const rows = payload.rows ?? [];
  const localEnv = (payload.local_env || "").trim();
  const agentRow = rows.find(row => row.key === "kubedoor-agent");
  const agentEnvs = (agentRow?.agent_summary?.clusters ?? [])
    .filter(cluster => cluster.status === "update_available" && cluster.online)
    .map(cluster => cluster.env);
  const tasks: UpdateAllTask[] = [];

  const isLocal = (env: string) => !!localEnv && env === localEnv;
  const remoteEnvs = agentEnvs.filter(env => !isLocal(env));
  if (remoteEnvs.length) {
    tasks.push({ kind: "agents", envs: remoteEnvs, local: false });
  }

  for (const row of rows) {
    if (row.key === "kubedoor-agent" || row.key === "master") continue;
    if (row.can_update) {
      tasks.push({
        kind: "component",
        component: row.component,
        master: false
      });
    }
  }

  const localEnvs = agentEnvs.filter(isLocal);
  if (localEnvs.length) {
    tasks.push({ kind: "agents", envs: localEnvs, local: true });
  }

  const master = rows.find(row => row.key === "master" && row.can_update);
  if (master) {
    tasks.push({
      kind: "component",
      component: master.component,
      master: true
    });
  }

  return tasks;
}
