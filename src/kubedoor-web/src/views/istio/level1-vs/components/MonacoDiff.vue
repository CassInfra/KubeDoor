<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from "vue";
import type * as Monaco from "monaco-editor";
import { type MonacoApi, loadMonaco } from "@/utils/monaco";

defineOptions({ name: "IstioMonacoDiff" });

/** 左右对比 YAML(只读);original 在左,modified 在右 */
const props = withDefaults(
  defineProps<{
    original: string;
    modified: string;
    height?: string;
  }>(),
  { height: "420px" }
);

const container = ref<HTMLElement>();
/** Monaco 按需加载:真的要下载时才显示加载中(已加载过的话马上就能建好,不闪遮罩) */
const loading = ref(false);
let monaco: MonacoApi | null = null;
let editor: Monaco.editor.IStandaloneDiffEditor | null = null;
let models: Monaco.editor.ITextModel[] = [];
let unmounted = false;

function setModels() {
  if (!monaco || !editor) return;
  const original = monaco.editor.createModel(props.original || "", "yaml");
  const modified = monaco.editor.createModel(props.modified || "", "yaml");
  editor.setModel({ original, modified });
  models.forEach(model => model.dispose());
  models = [original, modified];
}

onMounted(async () => {
  const timer = setTimeout(() => (loading.value = true), 100);
  try {
    const api = await loadMonaco();
    // 加载期间组件已经卸载(关了弹窗):不再创建编辑器,免得留下没人销毁的实例
    if (unmounted || !container.value) return;
    monaco = api;
    editor = api.editor.createDiffEditor(container.value, {
      readOnly: true,
      originalEditable: false,
      automaticLayout: true,
      renderSideBySide: true,
      minimap: { enabled: false },
      scrollBeyondLastLine: false,
      fontSize: 13,
      theme: "vs-dark",
      // 规则多的 VS(上百条)只看改动附近,相同的部分折叠,点开可展开
      hideUnchangedRegions: { enabled: true, contextLineCount: 4 }
    });
    setModels();
  } finally {
    clearTimeout(timer);
    loading.value = false;
  }
});

watch(() => [props.original, props.modified], setModels);

onBeforeUnmount(() => {
  unmounted = true;
  editor?.dispose();
  models.forEach(model => model.dispose());
  editor = null;
  models = [];
});
</script>

<template>
  <div v-loading="loading" class="istio-monaco-diff" :style="{ height }">
    <!-- Monaco 只往这一层里放内容,加载遮罩挂在外层 -->
    <div ref="container" class="monaco-host" />
  </div>
</template>

<style scoped>
.istio-monaco-diff {
  width: 100%;
  overflow: hidden;
  border: 1px solid var(--el-border-color);
  border-radius: 4px;
}

.monaco-host {
  width: 100%;
  height: 100%;
}
</style>
