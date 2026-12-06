<script setup lang="ts">
// 屏蔽页「剩余」列:进度条和剩余时间每秒走动。在这个小组件里读共享的当前时间,
// 时间走动时只重渲染这一格,不会带着整张表重渲染
import { computed, inject, ref } from "vue";
import type { SilenceRule } from "@/api/silence";
import {
  SILENCE_NOW,
  elapsedColor,
  elapsedPercent,
  expiredText,
  pendingText,
  remainText,
  revokedText
} from "./silence-time";

defineOptions({ name: "SilenceRemain" });

const props = defineProps<{ row: SilenceRule }>();

// 页面没有提供时(单独使用)按挂载时的时间显示
const now = inject(SILENCE_NOW, () => ref(Date.now()), true);
const percent = computed(() => elapsedPercent(props.row, now.value));
</script>

<template>
  <div v-if="row.status === 'active'">
    <el-progress
      :percentage="percent"
      :stroke-width="6"
      :show-text="false"
      :color="elapsedColor(percent)"
    />
    <div class="remain-text">{{ remainText(row, now) }}</div>
  </div>
  <div v-else-if="row.status === 'pending'" class="remain-text">
    {{ pendingText(row, now) }}后生效
  </div>
  <!-- 已解除的和时间无关,不读当前时间,时间走动时不重渲染 -->
  <div v-else-if="row.status === 'revoked'" class="remain-text muted">
    {{ revokedText(row) }}
  </div>
  <div v-else class="remain-text muted">
    {{ expiredText(row, now) }}
  </div>
</template>

<style scoped>
.remain-text {
  margin-top: 3px;
  font-size: 12px;
  color: var(--el-text-color-regular);
}

.muted {
  color: var(--el-text-color-secondary);
}
</style>
