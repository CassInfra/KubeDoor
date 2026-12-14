<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import type * as Monaco from "monaco-editor";
import { loadMonaco, type MonacoApi } from "@/utils/monaco";

defineOptions({ name: "YamlEditor" });

const props = withDefaults(
  defineProps<{
    modelValue?: string;
    height?: string;
    readOnly?: boolean;
  }>(),
  { modelValue: "", height: "420px", readOnly: false }
);
const emit = defineEmits<{
  (event: "update:modelValue", value: string): void;
}>();

const container = ref<HTMLElement>();
const loading = ref(true);
let editor: Monaco.editor.IStandaloneCodeEditor | null = null;
let monaco: MonacoApi | null = null;
let unmounted = false;

onMounted(async () => {
  const api = await loadMonaco().catch(error => {
    console.error("Monaco 编辑器加载失败:", error);
    if (!unmounted) ElMessage.error("编辑器加载失败，请检查网络后重试");
    return null;
  });
  loading.value = false;
  if (!api || unmounted || !container.value) return;
  monaco = api;
  editor = api.editor.create(container.value, {
    value: props.modelValue ?? "",
    language: "yaml",
    theme: "vs-dark",
    automaticLayout: true,
    minimap: { enabled: false },
    scrollBeyondLastLine: false,
    wordWrap: "on",
    fontSize: 13,
    lineNumbers: "on",
    folding: true,
    readOnly: props.readOnly,
    domReadOnly: props.readOnly,
    renderLineHighlight: props.readOnly ? "none" : "all",
    unicodeHighlight: { ambiguousCharacters: false }
  });
  editor.onDidChangeModelContent(() => {
    if (editor) emit("update:modelValue", editor.getValue());
  });
});

watch(
  () => props.modelValue,
  value => {
    if (!editor) return;
    const next = value ?? "";
    if (editor.getValue() !== next) {
      editor.setValue(next);
      editor.setScrollPosition({ scrollTop: 0, scrollLeft: 0 });
    }
  }
);

watch(
  () => props.readOnly,
  value => editor?.updateOptions({ readOnly: value, domReadOnly: value })
);

function focus() {
  nextTick(() => editor?.focus());
}

defineExpose({ focus });

onBeforeUnmount(() => {
  unmounted = true;
  editor?.dispose();
  editor = null;
  monaco?.editor.setTheme("vs-dark");
});
</script>

<template>
  <div
    ref="container"
    v-loading="loading"
    element-loading-background="rgba(0, 0, 0, 0.5)"
    class="yaml-editor"
    :style="{ height }"
  />
</template>

<style scoped>
.yaml-editor {
  width: 100%;
  overflow: hidden;
  background: #1e1e1e;
  border: 1px solid var(--el-border-color);
  border-radius: 4px;
}
</style>
