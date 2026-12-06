/**
 * 页面代码预加载。路由里的页面组件是 `() => import(...)`:提前调用一次就开始下载并执行,
 * 之后真正导航时 vue-router 复用同一个模块,不会重复下载。
 */
import type { RouteRecordNormalized } from "vue-router";
import router from "./index";

/** 和 vue-router 的判断一致:函数且不是组件(没有 displayName / props / __vccOpts)才是懒加载函数 */
function isLazyLoader(component: unknown): component is () => unknown {
  return (
    typeof component === "function" &&
    !("displayName" in component) &&
    !("props" in component) &&
    !("__vccOpts" in component)
  );
}

function loadComponents(records: RouteRecordNormalized[]) {
  for (const record of records) {
    for (const component of Object.values(record.components ?? {})) {
      if (!isLazyLoader(component)) continue;
      try {
        const result = component() as Promise<unknown> | undefined;
        // 预加载失败(网络抖动)不影响什么,真正导航时会重新加载
        result?.catch?.(() => undefined);
      } catch {
        // 忽略
      }
    }
  }
}

/** 预加载某个地址对应的布局和页面代码 */
export function prefetchRouteComponents(path: string) {
  try {
    loadComponents(router.resolve(path).matched);
  } catch {
    // 地址解析不了就不预加载
  }
}

/** 常用菜单页面:布局挂载后、浏览器空闲时预取,第一次点这些菜单不用再等下载 */
const COMMON_PAGES = [
  "/monit/index",
  "/monit/pod",
  "/monit/overview",
  "/monit/service",
  "/monit/statefulset",
  "/monit/daemonset",
  "/alarm/detail",
  "/alarm/events"
];

export function prefetchCommonPages() {
  const run = () => COMMON_PAGES.forEach(prefetchRouteComponents);
  // 等首屏的请求和渲染先完成;省流量模式下不预取
  const saveData = (
    navigator as Navigator & { connection?: { saveData?: boolean } }
  ).connection?.saveData;
  if (saveData) return;
  setTimeout(() => {
    if (typeof window.requestIdleCallback === "function") {
      window.requestIdleCallback(run, { timeout: 5000 });
    } else {
      run();
    }
  }, 1500);
}
