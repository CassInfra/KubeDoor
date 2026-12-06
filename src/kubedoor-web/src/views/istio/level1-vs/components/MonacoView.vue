<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from "vue";
import type * as Monaco from "monaco-editor";
import { type MonacoApi, loadMonaco } from "@/utils/monaco";

defineOptions({ name: "IstioMonacoView" });

/** 只读查看 YAML:黑底、按 YAML 着色,可以折叠、Ctrl+F 搜索 */
const props = withDefaults(
  defineProps<{
    value: string;
    height?: string;
  }>(),
  { height: "420px" }
);

// Monaco 的主题是全局的:创建时切到黑底,销毁时换回其他编辑器(对比、YAML 编辑)用的 vs-dark
const THEME = "kubedoor-black";

const container = ref<HTMLElement>();
/** Monaco 按需加载:真的要下载时才显示加载中(已加载过的话马上就能建好,不闪遮罩) */
const loading = ref(false);
let monaco: MonacoApi | null = null;
let editor: Monaco.editor.IStandaloneCodeEditor | null = null;
let unmounted = false;

onMounted(async () => {
  const timer = setTimeout(() => (loading.value = true), 100);
  try {
    const api = await loadMonaco();
    // 加载期间组件已经卸载(关了弹窗):不再创建编辑器,免得留下没人销毁的实例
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
    editor = api.editor.create(container.value, {
      value: props.value,
      language: "yaml",
      theme: THEME,
      readOnly: true,
      domReadOnly: true,
      automaticLayout: true,
      minimap: { enabled: false },
      scrollBeyondLastLine: false,
      renderLineHighlight: "none",
      fontSize: 13
    });
  } finally {
    clearTimeout(timer);
    loading.value = false;
  }
});

watch(
  () => props.value,
  value => editor?.setValue(value)
);

onBeforeUnmount(() => {
  unmounted = true;
  editor?.dispose();
  editor = null;
  // 没加载完就卸载的没切过主题,不用换回
  monaco?.editor.setTheme("vs-dark");
});
</script>

<template>
  <div v-loading="loading" class="istio-monaco-view" :style="{ height }">
    <!-- Monaco 只往这一层里放内容,加载遮罩挂在外层 -->
    <div ref="container" class="monaco-host" />
  </div>
</template>

<style scoped>
.istio-monaco-view {
  width: 100%;
  overflow: hidden;
  border-radius: 4px;
}

.monaco-host {
  width: 100%;
  height: 100%;
}
</style>
