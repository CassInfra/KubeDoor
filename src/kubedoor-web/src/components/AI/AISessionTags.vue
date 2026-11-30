<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import {
  SESSION_TAGS,
  aiQualityErrorText,
  normalizeAITags,
  sessionTagLabel,
  setSessionTags,
  type AITag
} from "@/api/aiQuality";

const props = withDefaults(
  defineProps<{
    sessionId: string;
    /** 会话当前的标签,可能同时含 user / model / rule 三种来源 */
    tags: AITag[];
    /** 规则或模型给的建议(没在 tags 里时从这里传) */
    suggestions?: AITag[];
    /** 只读会话 */
    disabled?: boolean;
  }>(),
  { suggestions: () => [], disabled: false }
);
/** 保存成功后抛出服务端返回的最新标签(含建议) */
const emit = defineEmits<{ update: [tags: AITag[]] }>();

const saving = ref(false);
const adding = ref("");

const allTags = computed(() => normalizeAITags(props.tags));
const userTags = computed(() =>
  allTags.value.filter(item => item.source === "user")
);
const userValues = computed(() => userTags.value.map(item => item.tag));
/** 建议:tags 里来源不是 user 的 + suggestions 里没在 tags 里的,按 tag 去重 */
const suggested = computed(() => {
  const seen = new Set<string>();
  return [
    ...allTags.value.filter(item => item.source !== "user"),
    ...normalizeAITags(props.suggestions)
  ].filter(item => {
    if (seen.has(item.tag) || userValues.value.includes(item.tag)) return false;
    seen.add(item.tag);
    return true;
  });
});
/** 下拉里还能加的:固定标签里既不是用户标签、也不是建议的 */
const options = computed(() => {
  const taken = new Set([
    ...userValues.value,
    ...suggested.value.map(i => i.tag)
  ]);
  return SESSION_TAGS.filter(item => !taken.has(item.value));
});

watch(
  () => props.sessionId,
  () => (adding.value = "")
);

/** 只提交用户标签:PUT 会替换 source='user' 的标签,model/rule 建议由后端保留 */
async function save(next: string[], fallback: AITag[]) {
  if (props.disabled || saving.value) return false;
  saving.value = true;
  try {
    const response = await setSessionTags(props.sessionId, next);
    emit("update", normalizeAITags(response.tags ?? fallback));
    return true;
  } catch (error) {
    ElMessage.error(aiQualityErrorText(error));
    return false;
  } finally {
    saving.value = false;
  }
}

function add(tag: string) {
  if (!tag || userValues.value.includes(tag)) return Promise.resolve(false);
  return save(
    [...userValues.value, tag],
    [...userTags.value, { tag, source: "user" }]
  );
}

function remove(tag: string) {
  const kept = userTags.value.filter(item => item.tag !== tag);
  return save(
    kept.map(item => item.tag),
    kept
  );
}

async function pick(value: string) {
  await add(value);
  adding.value = "";
}
</script>

<template>
  <div class="ai-session-tags" role="group" aria-label="故障标签">
    <span class="tag-caption">故障标签</span>
    <el-tag
      v-for="item in userTags"
      :key="item.tag"
      class="session-tag"
      size="small"
      effect="light"
      :closable="!disabled"
      disable-transitions
      @close="remove(item.tag)"
      >{{ sessionTagLabel(item.tag) }}</el-tag
    >
    <span
      v-for="item in suggested"
      :key="`suggest-${item.tag}`"
      class="suggested-tag"
      :title="
        item.source === 'model' ? '模型建议，点击采用' : '规则建议，点击采用'
      "
    >
      <span class="suggested-text">{{ sessionTagLabel(item.tag) }}</span>
      <span class="suggested-source">{{
        item.source === "model" ? "AI" : "规则"
      }}</span>
      <button
        v-if="!disabled"
        type="button"
        class="adopt-btn"
        :disabled="saving"
        @click="add(item.tag)"
      >
        采用
      </button>
    </span>
    <el-select
      v-if="!disabled"
      v-model="adding"
      class="tag-select"
      size="small"
      filterable
      placeholder="+ 标签"
      :disabled="saving"
      @change="pick"
    >
      <el-option
        v-for="item in options"
        :key="item.value"
        :label="item.label"
        :value="item.value"
      />
    </el-select>
    <span
      v-if="disabled && !userTags.length && !suggested.length"
      class="tag-empty"
      >暂无标签</span
    >
  </div>
</template>

<style scoped lang="scss">
.ai-session-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.tag-caption {
  margin-right: 2px;
}

.suggested-tag {
  display: inline-flex;
  gap: 4px;
  align-items: center;
  height: 24px;
  padding: 0 8px;
  font-size: 12px;
  color: var(--el-text-color-regular);
  background: var(--el-fill-color-lighter);
  border: 1px dashed var(--el-border-color);
  border-radius: 4px;
}

.suggested-source {
  font-size: 10px;
  color: var(--el-text-color-placeholder);
}

.adopt-btn {
  padding: 0 4px;
  font-size: 12px;
  color: var(--el-color-primary);
  background: none;
  border: none;
  cursor: pointer;

  &:hover:not(:disabled) {
    text-decoration: underline;
  }

  &:disabled {
    cursor: not-allowed;
    opacity: 0.6;
  }
}

.tag-select {
  width: 96px;
}

.tag-empty {
  color: var(--el-text-color-placeholder);
}
</style>
