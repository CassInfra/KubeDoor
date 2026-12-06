<script setup lang="ts">
// Markdown 文本框：普通 textarea（等宽字体）+ 预览（用 AI 助手的 Markdown 渲染，不允许 HTML）
import { defineAsyncComponent, nextTick, ref, watch } from "vue";
import type { InputInstance } from "element-plus";

// 预览用的 Markdown 渲染(含 markdown-it,一百多 KB)切到「预览」时才加载
const AIMarkdown = defineAsyncComponent(
  () => import("@/components/AI/AIMarkdown.vue")
);

defineOptions({ name: "LogMarkdownEditor" });

const model = defineModel<string>({ required: true });

const props = withDefaults(
  defineProps<{
    rows?: number;
    maxlength?: number;
    placeholder?: string;
    /** 只读（例如 AI 正在往里写的时候） */
    readonly?: boolean;
    /** 跟随：内容变化后把 textarea 滚到底（流式写入时用） */
    follow?: boolean;
  }>(),
  {
    rows: 8,
    maxlength: undefined,
    placeholder: "",
    readonly: false,
    follow: false
  }
);

const mode = ref<"edit" | "preview">("edit");
const inputRef = ref<InputInstance>();

/** 离底部不超过这么多像素算「在底部」 */
const FOLLOW_SLACK = 24;

function scrollToBottom() {
  const textarea = inputRef.value?.textarea;
  if (textarea) textarea.scrollTop = textarea.scrollHeight;
}

// 跟随时内容变了就滚到底；用户往上翻看时（变化前不在底部）不拉回，翻回底部后继续跟随
watch(model, async () => {
  if (!props.follow) return;
  const textarea = inputRef.value?.textarea;
  if (
    textarea &&
    textarea.scrollHeight - textarea.scrollTop - textarea.clientHeight >
      FOLLOW_SLACK
  )
    return;
  await nextTick();
  scrollToBottom();
});

// 开始跟随、从预览切回编辑时先滚到底
watch([() => props.follow, mode], async ([follow, current]) => {
  if (!follow || current !== "edit") return;
  await nextTick();
  scrollToBottom();
});
</script>

<template>
  <div class="markdown-editor">
    <div class="editor-bar">
      <el-radio-group v-model="mode" size="small">
        <el-radio-button value="edit">编辑</el-radio-button>
        <el-radio-button value="preview">预览</el-radio-button>
      </el-radio-group>
      <span class="editor-tip">支持 Markdown</span>
      <div class="editor-actions"><slot name="actions" /></div>
    </div>
    <el-input
      v-show="mode === 'edit'"
      ref="inputRef"
      v-model="model"
      type="textarea"
      :rows="rows"
      :maxlength="maxlength"
      :show-word-limit="!!maxlength"
      :placeholder="placeholder"
      :readonly="readonly"
      class="markdown-input"
    />
    <div
      v-if="mode === 'preview'"
      class="markdown-preview"
      :style="{ minHeight: `${rows * 20 + 12}px` }"
    >
      <AIMarkdown v-if="model.trim()" :content="model" />
      <span v-else class="preview-empty">（空）</span>
    </div>
  </div>
</template>

<style scoped lang="scss">
.markdown-editor {
  width: 100%;
}

.editor-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin-bottom: 6px;
}

.editor-tip {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.editor-actions {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-left: auto;
}

.markdown-input :deep(textarea) {
  font-family: Menlo, Consolas, monospace;
  font-size: 12px;
  line-height: 1.6;
}

.markdown-preview {
  padding: 8px 12px;
  overflow: auto;
  border: 1px solid var(--el-border-color);
  border-radius: 4px;
}

.preview-empty {
  color: var(--el-text-color-secondary);
}
</style>
