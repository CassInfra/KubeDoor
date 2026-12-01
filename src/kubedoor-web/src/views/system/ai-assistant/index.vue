<script setup lang="ts">
import { defineAsyncComponent, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";

defineOptions({ name: "SystemAIAssistant" });

const WecomAI = defineAsyncComponent(
  () => import("@/views/system/wecom-ai/index.vue")
);
const AIPublicShare = defineAsyncComponent(
  () => import("@/views/system/ai-public-share/index.vue")
);
const Tracing = defineAsyncComponent(
  () => import("@/views/system/tracing/index.vue")
);
const LogSources = defineAsyncComponent(
  () => import("@/views/system/log-sources/index.vue")
);
const NetworkArchitecture = defineAsyncComponent(
  () => import("./network-architecture.vue")
);
const TencentCloud = defineAsyncComponent(() => import("./tencent-cloud.vue"));

const TABS = [
  "bots",
  "public-share",
  "tracing",
  "network",
  "logs",
  "tencentcloud"
] as const;
type TabName = (typeof TABS)[number];

const route = useRoute();
const router = useRouter();
const requested = TABS.find(item => item === route.query.tab) ?? "bots";
const activeTab = ref<TabName>(requested);

// 切 tab 时把 tab 写进地址栏，刷新 / 分享链接能回到同一个页签
watch(activeTab, value => {
  void router.replace({ query: { ...route.query, tab: value } });
});

// 浏览器前进 / 后退或外部链接改了 ?tab= 时同步页签
watch(
  () => route.query.tab,
  value => {
    if (TABS.includes(value as TabName)) activeTab.value = value as TabName;
  }
);
</script>

<template>
  <div class="ai-assistant">
    <div class="page-header">
      <div>
        <h2>AI助手</h2>
        <p>
          统一管理 AI
          助手的机器人与公共模型、公网分享、链路追踪、网络架构、历史日志，以及腾讯云数据库排障凭证。
        </p>
      </div>
    </div>

    <el-tabs v-model="activeTab" class="ai-assistant-tabs">
      <el-tab-pane label="机器人与模型" name="bots" lazy>
        <WecomAI />
      </el-tab-pane>
      <el-tab-pane label="AI 公网分享" name="public-share" lazy>
        <AIPublicShare />
      </el-tab-pane>
      <el-tab-pane label="链路追踪" name="tracing" lazy>
        <Tracing />
      </el-tab-pane>
      <el-tab-pane label="网络架构" name="network" lazy>
        <NetworkArchitecture />
      </el-tab-pane>
      <el-tab-pane label="历史日志" name="logs" lazy>
        <LogSources />
      </el-tab-pane>
      <el-tab-pane label="腾讯云凭证" name="tencentcloud" lazy>
        <TencentCloud />
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<style scoped>
.ai-assistant {
  padding: 20px 20px 0;
}

.page-header {
  margin-bottom: 16px;
}

.page-header h2 {
  margin: 0;
  font-size: 22px;
  font-weight: 600;
}

.page-header p {
  max-width: 960px;
  margin: 6px 0 0;
  line-height: 1.7;
  color: var(--el-text-color-secondary);
}

.ai-assistant-tabs :deep(.el-tabs__content) {
  padding: 0;
}

/* 各页签里的内容原本是独立页面，自带页面级内边距；放进 tab 后由外层统一留白 */
.ai-assistant-tabs :deep(.im-admin),
.ai-assistant-tabs :deep(.ai-public-share),
.ai-assistant-tabs :deep(.system-tracing),
.ai-assistant-tabs :deep(.system-log-sources) {
  padding: 0;
}

@media (width <= 640px) {
  .ai-assistant {
    padding: 12px 12px 0;
  }
}
</style>
