<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from "vue";
import type * as Monaco from "monaco-editor";
import { type MonacoApi, loadMonaco } from "@/utils/monaco";

defineOptions({ name: "IstioMonacoYamlInput" });

/** 可编辑的 YAML 输入框:黑底、按 YAML 着色,缩进两个空格;errorLine 给了时把那一行标红(鼠标移上去看原因) */
const props = withDefaults(
  defineProps<{
    modelValue: string;
    /** YAML 语法错误所在的行(从 1 开始) */
    errorLine?: number | null;
    errorMessage?: string;
    height?: string;
  }>(),
  { errorLine: null, errorMessage: "", height: "300px" }
);
const emit = defineEmits<{ (e: "update:modelValue", value: string): void }>();

// 和 MonacoView、规则 JSON 编辑框同名同内容的黑底主题。Monaco 的主题是全局的:创建时切到黑底,销毁时换回 vs-dark
const THEME = "kubedoor-black";
const OWNER = "istio-route-yaml";

const container = ref<HTMLElement>();
/** Monaco 按需加载:真的要下载时才显示加载中(已加载过的话马上就能建好,不闪遮罩) */
const loading = ref(false);
let monaco: MonacoApi | null = null;
let editor: Monaco.editor.IStandaloneCodeEditor | null = null;
let model: Monaco.editor.ITextModel | null = null;
let unmounted = false;

function applyMarkers() {
  if (!monaco || !model) return;
  const line = props.errorLine;
  const markers =
    line && line <= model.getLineCount()
      ? [
          {
            severity: monaco.MarkerSeverity.Error,
            message: props.errorMessage || "YAML 格式有误",
            startLineNumber: line,
            startColumn: 1,
            endLineNumber: line,
            endColumn: model.getLineMaxColumn(line)
          }
        ]
      : [];
  monaco.editor.setModelMarkers(model, OWNER, markers);
}

onMounted(async () => {
  const timer = setTimeout(() => (loading.value = true), 100);
  try {
    const api = await loadMonaco();
    // 加载期间组件已经卸载(关了弹窗、切回表单):不再创建编辑器,免得留下没人销毁的实例
    if (unmounted || !container.value) return;
    monaco = api;
    api.editor.defineTheme(THEME, {
      base: "vs-dark",
      inherit: true,
      rules: [],
      colors: {
        "editor.background": "#000000",
        "editorGutter.background": "#000000"
      }
    });
    model = api.editor.createModel(props.modelValue, "yaml");
    model.updateOptions({ tabSize: 2, insertSpaces: true });
    model.onDidChangeContent(() => {
      const value = model?.getValue() ?? "";
      if (value !== props.modelValue) emit("update:modelValue", value);
    });
    editor = api.editor.create(container.value, {
      model,
      theme: THEME,
      automaticLayout: true,
      minimap: { enabled: false },
      scrollBeyondLastLine: false,
      fontSize: 13,
      folding: true,
      foldingStrategy: "indentation",
      // 编辑框不高,顶部常驻的「粘性」标题行反而容易看错行号
      stickyScroll: { enabled: false },
      unicodeHighlight: { ambiguousCharacters: false },
      fixedOverflowWidgets: true
    });
    applyMarkers();
  } finally {
    clearTimeout(timer);
    loading.value = false;
  }
});

// 外面换了内容(整理格式):整体替换,能用 Ctrl+Z 撤回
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
watch(() => [props.errorLine, props.errorMessage], applyMarkers);

onBeforeUnmount(() => {
  unmounted = true;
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
    class="istio-yaml-input"
    :style="{ height }"
  >
    <!-- Monaco 只往这一层里放内容,加载遮罩挂在外层 -->
    <div ref="container" class="monaco-host" />
  </div>
</template>

<style scoped>
.istio-yaml-input {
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
