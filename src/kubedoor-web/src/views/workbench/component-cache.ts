// Agent 管理页「组件」列的检查结果缓存(模块级,页面销毁后还在):
// 切菜单回来先显示上次的结果,一个集群检查最长要 20 秒,不必每次进页面都全部重查
import type { AgentComponentSummary } from "@/api/workbench";

/** 检查结果多久之内算新的,进页面时不重新检查 */
export const COMPONENT_CACHE_TTL = 60 * 1000;

const cache = new Map<string, { at: number; data: AgentComponentSummary }>();

/** 记下检查结果;检查时间按集群各自算 */
export function rememberComponents(
  data: Record<string, AgentComponentSummary>,
  at = Date.now()
) {
  for (const [env, summary] of Object.entries(data)) {
    cache.set(env, { at, data: summary });
  }
}

/** 这些集群里有上次检查结果的(不管过没过期) */
export function cachedComponents(
  envs: string[]
): Record<string, AgentComponentSummary> {
  const result: Record<string, AgentComponentSummary> = {};
  for (const env of envs) {
    const entry = cache.get(env);
    if (entry) result[env] = entry.data;
  }
  return result;
}

/** 这些集群里要重新检查的:没检查过,或者检查结果已经超过 COMPONENT_CACHE_TTL */
export function staleComponentEnvs(envs: string[], now = Date.now()) {
  return envs.filter(env => {
    const entry = cache.get(env);
    return !entry || now - entry.at >= COMPONENT_CACHE_TTL;
  });
}
