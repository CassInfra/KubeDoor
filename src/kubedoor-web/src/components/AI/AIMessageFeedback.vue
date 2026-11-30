<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import {
  FEEDBACK_COMMENT_MAX,
  FEEDBACK_REASONS,
  aiQualityErrorText,
  clearMessageFeedback,
  feedbackReasonLabel,
  setMessageFeedback,
  type AIFeedback,
  type AIFeedbackReason
} from "@/api/aiQuality";

type Rating = AIFeedback["rating"];

const props = withDefaults(
  defineProps<{
    messageId: string;
    /** 当前用户在这条消息上的反馈;没有就是 null */
    feedback?: AIFeedback | null;
    /** 只读会话、消息还在生成等情况 */
    disabled?: boolean;
  }>(),
  { feedback: null, disabled: false }
);
/** 提交或取消成功后抛出服务端返回的最新反馈;取消是 null */
const emit = defineEmits<{ update: [feedback: AIFeedback | null] }>();

/** 打开的小面板在给哪个评分写备注;null 表示没打开 */
const panel = ref<Rating | null>(null);
const reason = ref<AIFeedbackReason | "">("");
const comment = ref("");
const saving = ref(false);
const clearing = ref(false);

const current = computed(() => props.feedback ?? null);
const busy = computed(() => props.disabled || saving.value || clearing.value);

// 列表复用组件时 messageId 变了,面板要收起
watch(() => props.messageId, close);

function open(rating: Rating) {
  if (props.disabled) return;
  const existing = current.value?.rating === rating ? current.value : null;
  reason.value = existing?.reason ?? "";
  comment.value = existing?.comment ?? "";
  panel.value = rating;
}

function close() {
  panel.value = null;
  reason.value = "";
  comment.value = "";
}

function pick(value: AIFeedbackReason) {
  reason.value = reason.value === value ? "" : value;
}

/** 👍/👎 主按钮:已高亮的再点一次就是取消;👍 直接提交,👎 先选原因 */
async function toggle(rating: Rating) {
  if (busy.value) return;
  if (current.value?.rating === rating) return clear();
  if (rating === -1) return open(-1);
  close();
  return submit(1, {});
}

async function clear() {
  clearing.value = true;
  try {
    await clearMessageFeedback(props.messageId);
    close();
    emit("update", null);
  } catch (error) {
    ElMessage.error(aiQualityErrorText(error));
  } finally {
    clearing.value = false;
  }
}

async function submit(
  rating: Rating,
  draft: { reason?: AIFeedbackReason | ""; comment?: string }
) {
  if (props.disabled || saving.value) return false;
  saving.value = true;
  try {
    const response = await setMessageFeedback(props.messageId, {
      rating,
      reason: draft.reason || undefined,
      comment: draft.comment
    });
    close();
    emit("update", response.feedback ?? null);
    ElMessage.success("已记录，谢谢反馈");
    return true;
  } catch (error) {
    ElMessage.error(aiQualityErrorText(error));
    return false;
  } finally {
    saving.value = false;
  }
}

function submitPanel() {
  return submit(panel.value ?? -1, {
    reason: reason.value,
    comment: comment.value
  });
}
</script>

<template>
  <div class="ai-feedback" role="group" aria-label="消息反馈">
    <div class="ai-feedback-bar">
      <button
        type="button"
        class="feedback-btn up"
        :class="{ active: current?.rating === 1 }"
        :disabled="disabled || saving || clearing"
        :aria-pressed="current?.rating === 1"
        title="有帮助"
        @click="toggle(1)"
      >
        👍
      </button>
      <button
        type="button"
        class="feedback-btn down"
        :class="{ active: current?.rating === -1 }"
        :disabled="disabled || saving || clearing"
        :aria-pressed="current?.rating === -1"
        title="没帮助"
        @click="toggle(-1)"
      >
        👎
      </button>
      <button
        v-if="!disabled"
        type="button"
        class="feedback-edit"
        :title="current ? '修改原因或备注' : '写一句备注（可选）'"
        @click="open(current?.rating ?? 1)"
      >
        {{ current ? "编辑" : "写备注" }}
      </button>
      <span v-if="current?.reason" class="feedback-reason">{{
        feedbackReasonLabel(current.reason)
      }}</span>
    </div>
    <div v-if="panel" class="ai-feedback-panel">
      <div v-if="panel === -1" class="reason-list">
        <button
          v-for="item in FEEDBACK_REASONS"
          :key="item.value"
          type="button"
          class="reason-chip"
          :class="{ active: reason === item.value }"
          :disabled="saving"
          @click="pick(item.value)"
        >
          {{ item.label }}
        </button>
      </div>
      <el-input
        v-model="comment"
        type="textarea"
        :rows="2"
        :maxlength="FEEDBACK_COMMENT_MAX"
        show-word-limit
        :disabled="saving"
        :placeholder="
          panel === -1 ? '补充说明哪里不对（可选）' : '补充说明（可选）'
        "
      />
      <div class="panel-actions">
        <el-button size="small" :disabled="saving" @click="close"
          >取消</el-button
        >
        <el-button
          size="small"
          type="primary"
          :loading="saving"
          @click="submitPanel"
          >提交</el-button
        >
      </div>
    </div>
  </div>
</template>

<style scoped lang="scss">
.ai-feedback {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 6px;
  margin-top: 8px;
  font-size: 12px;
}

.ai-feedback-bar {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  color: var(--el-text-color-secondary);
}

.feedback-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 24px;
  padding: 0;
  font-size: 14px;
  line-height: 1;
  color: var(--el-text-color-placeholder);
  background: transparent;
  border: 1px solid transparent;
  border-radius: 6px;
  cursor: pointer;
  transition:
    background-color 0.2s,
    color 0.2s;

  &:hover:not(:disabled) {
    background: var(--el-fill-color);
  }

  &:disabled {
    cursor: not-allowed;
    opacity: 0.6;
  }

  &.up.active {
    color: var(--el-color-primary);
    background: var(--el-color-primary-light-9);
  }

  &.down.active {
    color: var(--el-color-danger);
    background: var(--el-color-danger-light-9);
  }
}

.feedback-edit {
  padding: 0 2px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  background: none;
  border: none;
  cursor: pointer;

  &:hover {
    color: var(--el-color-primary);
  }
}

.feedback-reason {
  color: var(--el-text-color-placeholder);
}

.ai-feedback-panel {
  width: min(420px, 100%);
  padding: 10px 12px;
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  box-shadow: var(--el-box-shadow-lighter);

  :deep(.el-textarea__inner) {
    font-size: 13px;
    line-height: 1.6;
  }
}

.reason-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 8px;
}

.reason-chip {
  padding: 2px 10px;
  font-size: 12px;
  color: var(--el-text-color-regular);
  background: var(--el-fill-color-light);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 12px;
  cursor: pointer;

  &:hover:not(:disabled) {
    color: var(--el-color-primary);
    border-color: var(--el-color-primary-light-5);
  }

  &.active {
    color: var(--el-color-primary);
    background: var(--el-color-primary-light-9);
    border-color: var(--el-color-primary-light-5);
  }

  &:disabled {
    cursor: not-allowed;
    opacity: 0.6;
  }
}

.panel-actions {
  display: flex;
  gap: 8px;
  justify-content: flex-end;
  margin-top: 8px;
}
</style>
