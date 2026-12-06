/**
 * Monaco 编辑器按需加载。
 *
 * 完整的 monaco-editor 约 3.6MB,只在打开 YAML / JSON 编辑器时才需要。页面和组件里
 * 只用 `import type * as Monaco from "monaco-editor"` 引类型,真正创建编辑器前再
 * `const monaco = await loadMonaco()`,不要静态 `import * as monaco from "monaco-editor"`
 * (那样会让所在页面第一次打开时先下载并执行整个编辑器)。
 */
import type * as Monaco from "monaco-editor";

export type MonacoApi = typeof Monaco;

let pending: Promise<MonacoApi> | null = null;

/** 加载 Monaco;多次调用共用同一次下载,失败后下次调用会重新下载 */
export function loadMonaco(): Promise<MonacoApi> {
  if (!pending) {
    pending = import("monaco-editor").catch(error => {
      pending = null;
      throw error;
    });
  }
  return pending;
}
