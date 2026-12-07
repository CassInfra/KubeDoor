/**
 * Monaco 编辑器按需加载。
 *
 * 页面和组件里只用 `import type * as Monaco from "monaco-editor"` 引类型,真正创建编辑器前再
 * `const monaco = await loadMonaco()`,不要静态 `import * as monaco from "monaco-editor"`
 * (那样会让所在页面第一次打开时先下载并执行整个编辑器)。
 *
 * 只加载用得到的部分:编辑器核心和查找、折叠等编辑功能(edcore.main),加上 YAML 语法高亮。
 * 完整的 monaco-editor 还会带上 80 多种语言和 TS / CSS / HTML / JSON 语言服务,项目都用不到:
 * JSON 用下面的 registerJsonLanguage 着色,CoreDNS 的 Corefile / hosts 也是自己注册的语言;
 * 其他没注册的语言按纯文本显示。
 * 另外给编辑器配了自带的 worker:对比视图的差异计算、链接识别、按词补全放到后台线程,
 * 不配的话 Monaco 会退回主线程执行(大 YAML 对比时会卡页面)。
 */
import type * as Monaco from "monaco-editor";

export type MonacoApi = typeof Monaco;

let pending: Promise<MonacoApi> | null = null;

/** 加载 Monaco;多次调用共用同一次下载,失败后下次调用会重新下载 */
export function loadMonaco(): Promise<MonacoApi> {
  if (!pending) {
    pending = Promise.all([
      import("monaco-editor/esm/vs/editor/edcore.main"),
      import("monaco-editor/esm/vs/editor/editor.worker?worker"),
      import("monaco-editor/esm/vs/basic-languages/yaml/yaml.contribution")
    ])
      .then(([api, worker]) => {
        window.MonacoEnvironment = {
          getWorker: () => new worker.default()
        };
        return api as unknown as MonacoApi;
      })
      .catch(error => {
        pending = null;
        throw error;
      });
  }
  return pending;
}

/**
 * 只负责着色的 JSON 语言(JsonView、事件告警规则编辑框、CoreDNS 里的 .json 文件共用)。
 * 不用 Monaco 自带的 json:它的折叠、校验、悬浮提示要单独的 json worker,loadMonaco 没有加载。
 * 折叠用编辑器的按缩进折叠:JSON.stringify 缩进过的文本按缩进折叠就是按层级折叠
 */
export const JSON_LANGUAGE = "kubedoor-json";

/** 注册 JSON 着色;多次调用只注册一次 */
export function registerJsonLanguage(monaco: MonacoApi) {
  if (monaco.languages.getLanguages().some(item => item.id === JSON_LANGUAGE)) {
    return;
  }
  monaco.languages.register({ id: JSON_LANGUAGE });
  // 输入时自动补全成对的括号和引号(只读的 JsonView 不受影响)
  monaco.languages.setLanguageConfiguration(JSON_LANGUAGE, {
    brackets: [
      ["{", "}"],
      ["[", "]"]
    ],
    autoClosingPairs: [
      { open: "{", close: "}" },
      { open: "[", close: "]" },
      { open: '"', close: '"', notIn: ["string"] }
    ],
    surroundingPairs: [
      { open: "{", close: "}" },
      { open: "[", close: "]" },
      { open: '"', close: '"' }
    ]
  });
  // token 都带 .json 后缀,直接用上 vs-dark 里 JSON 的配色:键浅蓝、字符串橙色、数字浅绿;
  // true / false / null 用 constant(蓝色),和字符串区分开
  monaco.languages.setMonarchTokensProvider(JSON_LANGUAGE, {
    tokenPostfix: ".json",
    brackets: [
      { open: "{", close: "}", token: "delimiter.bracket" },
      { open: "[", close: "]", token: "delimiter.array" }
    ],
    tokenizer: {
      root: [
        [/\s+/, "white"],
        [/"(?:[^"\\]|\\.)*"(?=\s*:)/, "string.key"],
        [/"(?:[^"\\]|\\.)*"/, "string.value"],
        [/-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/, "number"],
        [/\b(?:true|false|null)\b/, "constant"],
        [/[{}[\]]/, "@brackets"],
        [/[,:]/, "delimiter"]
      ]
    }
  });
}
