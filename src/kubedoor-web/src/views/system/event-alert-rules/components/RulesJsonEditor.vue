<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from "vue";
import type * as Monaco from "monaco-editor";
import { type MonacoApi, loadMonaco } from "@/utils/monaco";
import type { MarkerRange } from "../rules-utils";

defineOptions({ name: "EventRulesJsonEditor" });

/**
 * 事件告警规则的 JSON 编辑框:黑底、按 JSON 着色、按缩进折叠,Ctrl+S 保存。
 * 语法错误和不符合规则的地方由页面算好位置(markers)传进来,用 setModelMarkers 标在出错的行上
 */
const props = withDefaults(
  defineProps<{
    modelValue: string;
    /** 语法错误(红色) */
    errors?: MarkerRange[];
    /** 不符合规则的地方(黄色) */
    warnings?: MarkerRange[];
    readonly?: boolean;
    height?: string;
  }>(),
  { errors: () => [], warnings: () => [], readonly: false, height: "62vh" }
);
const emit = defineEmits<{
  (e: "update:modelValue", value: string): void;
  (e: "save"): void;
}>();

// 主题、语言和 src/components/JsonView.vue 同名同内容(谁先定义都一样)。Monaco 的主题是全局的:
// 创建时切到黑底,销毁时换回其他编辑器(对比、YAML 编辑)用的 vs-dark
const THEME = "kubedoor-black";
// 不用 Monaco 自带的 json:它的折叠、校验、悬浮提示都要 web worker,项目里没配 MonacoEnvironment
const LANGUAGE = "kubedoor-json";

/** Monaco 按需加载后定义主题、注册语言 */
function defineThemeAndLanguage(monaco: MonacoApi) {
  monaco.editor.defineTheme(THEME, {
    base: "vs-dark",
    inherit: true,
    rules: [],
    colors: {
      "editor.background": "#000000",
      "editorGutter.background": "#000000"
    }
  });
  if (monaco.languages.getLanguages().some(item => item.id === LANGUAGE)) {
    return;
  }
  monaco.languages.register({ id: LANGUAGE });
  monaco.languages.setLanguageConfiguration(LANGUAGE, {
    brackets: [
      ["{", "}"],
      ["[", "]"]
    ]
  });
  monaco.languages.setMonarchTokensProvider(LANGUAGE, {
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

const OWNER = "event-alert-rules";
// 输入时自动补全成对的括号和引号(只读的 JsonView 用不到,这里补上;全局只设一次)
let editingConfigured = false;
function configureEditing(monaco: MonacoApi) {
  if (editingConfigured) return;
  editingConfigured = true;
  monaco.languages.setLanguageConfiguration(LANGUAGE, {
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
}

const container = ref<HTMLElement>();
/** Monaco 按需加载:真的要下载时才显示加载中(已加载过的话马上就能建好,不闪遮罩) */
const loading = ref(false);
let monaco: MonacoApi | null = null;
let editor: Monaco.editor.IStandaloneCodeEditor | null = null;
let model: Monaco.editor.ITextModel | null = null;
let unmounted = false;
/** 编辑器还在加载时要跳的位置,建好后再跳 */
let pendingReveal: { line: number; column: number } | null = null;

function toMarkers(
  items: MarkerRange[],
  severity: Monaco.MarkerSeverity
): Monaco.editor.IMarkerData[] {
  return items.map(item => ({ ...item, severity }));
}

function applyMarkers() {
  if (!monaco || !model) return;
  monaco.editor.setModelMarkers(model, OWNER, [
    ...toMarkers(props.errors, monaco.MarkerSeverity.Error),
    ...toMarkers(props.warnings, monaco.MarkerSeverity.Warning)
  ]);
}

onMounted(async () => {
  const timer = setTimeout(() => (loading.value = true), 100);
  try {
    const api = await loadMonaco();
    // 加载期间组件已经卸载(切回界面配置、离开页面):不再创建编辑器,免得留下没人销毁的实例
    if (unmounted || !container.value) return;
    monaco = api;
    defineThemeAndLanguage(api);
    configureEditing(api);
    model = api.editor.createModel(props.modelValue, LANGUAGE);
    model.updateOptions({ tabSize: 2, insertSpaces: true });
    model.onDidChangeContent(() => {
      const value = model?.getValue() ?? "";
      if (value !== props.modelValue) emit("update:modelValue", value);
    });
    editor = api.editor.create(container.value, {
      model,
      theme: THEME,
      readOnly: props.readonly,
      automaticLayout: true,
      minimap: { enabled: false },
      scrollBeyondLastLine: false,
      fontSize: 13,
      wordWrap: "on",
      folding: true,
      foldingStrategy: "indentation",
      showFoldingControls: "always",
      stickyScroll: { enabled: true, defaultModel: "indentationModel" },
      unicodeHighlight: { ambiguousCharacters: false },
      fixedOverflowWidgets: true
    });
    editor.addCommand(api.KeyMod.CtrlCmd | api.KeyCode.KeyS, () =>
      emit("save")
    );
    applyMarkers();
    if (pendingReveal) {
      reveal(pendingReveal.line, pendingReveal.column);
      pendingReveal = null;
    }
  } finally {
    clearTimeout(timer);
    loading.value = false;
  }
});

// 页面换了内容(切换模式、恢复默认、重新加载):整体替换,能用 Ctrl+Z 撤回。
// 用 model 的编辑而不是 editor.executeEdits:编辑框只读(保存、加载中)时 executeEdits 会被忽略
watch(
  () => props.modelValue,
  value => {
    if (!model || model.getValue() === value) return;
    model.pushStackElement();
    model.pushEditOperations(
      [],
      [{ range: model.getFullModelRange(), text: value }],
      () => null
    );
    model.pushStackElement();
  }
);
watch(() => [props.errors, props.warnings], applyMarkers);
watch(
  () => props.readonly,
  value => editor?.updateOptions({ readOnly: value })
);

/** 跳到某一行并选中出错的地方 */
function reveal(line: number, column = 1) {
  if (!editor) {
    // 编辑器还在加载(刚切到 JSON 模式就点了保存 / 试运行):记下来,建好后再跳
    if (!unmounted) pendingReveal = { line, column };
    return;
  }
  editor.revealLineInCenter(line);
  editor.setPosition({ lineNumber: line, column });
  editor.focus();
}

defineExpose({ reveal });

onBeforeUnmount(() => {
  unmounted = true;
  pendingReveal = null;
  editor?.dispose();
  model?.dispose();
  editor = null;
  model = null;
  // 没加载完就卸载的没切过主题,不用换回
  monaco?.editor.setTheme("vs-dark");
});
</script>

<template>
  <div
    v-loading="loading"
    element-loading-background="rgba(0, 0, 0, 0.6)"
    class="rules-json-editor"
    :style="{ height }"
  >
    <!-- Monaco 只往这一层里放内容,加载遮罩挂在外层 -->
    <div ref="container" class="monaco-host" />
  </div>
</template>

<style scoped>
.rules-json-editor {
  width: 100%;
  overflow: hidden;
  background: #000;
  border-radius: 4px;
}

.monaco-host {
  width: 100%;
  height: 100%;
}
</style>
