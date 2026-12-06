<script setup lang="ts">
import { defineAsyncComponent, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";

defineOptions({ name: "SystemAIAssistant" });

const TABS = [
  "bots",
  "public-share",
  "tracing",
  "network",
  "logs",
  "tencentcloud"
] as const;
type TabName = (typeof TABS)[number];

/** 各页签的代码:异步组件和下面的提前加载共用(同一个模块只下载一次) */
const TAB_LOADERS = {
  bots: () => import("@/views/system/wecom-ai/index.vue"),
  "public-share": () => import("@/views/system/ai-public-share/index.vue"),
  tracing: () => import("@/views/system/tracing/index.vue"),
  network: () => import("./network-architecture.vue"),
  logs: () => import("@/views/system/log-sources/index.vue"),
  tencentcloud: () => import("./tencent-cloud.vue")
} satisfies Record<TabName, () => Promise<unknown>>;

const WecomAI = defineAsyncComponent(TAB_LOADERS.bots);
const AIPublicShare = defineAsyncComponent(TAB_LOADERS["public-share"]);
const Tracing = defineAsyncComponent(TAB_LOADERS.tracing);
const LogSources = defineAsyncComponent(TAB_LOADERS.logs);
const NetworkArchitecture = defineAsyncComponent(TAB_LOADERS.network);
const TencentCloud = defineAsyncComponent(TAB_LOADERS.tencentcloud);

const route = useRoute();
const router = useRouter();
/** 本页的 path:离场动画期间 route 已经是新页面的,这时不再同步页签和地址栏 */
const selfPath = route.path;
/** 地址栏里的页签;没带或不认识的用第一个页签 */
const tabOf = (value: unknown): TabName =>
  TABS.find(item => item === value) ?? "bots";
const activeTab = ref<TabName>(tabOf(route.query.tab));
// 直接打开 ?tab=logs 这类地址时,现在就开始下载这个页签的代码,不等页签渲染到它;
// 失败时不管,页签渲染时异步组件会再加载一次并照常报错
const preloadTab: () => Promise<unknown> = TAB_LOADERS[activeTab.value];
preloadTab().catch(() => undefined);

// 切 tab 时把 tab 写进地址栏，刷新 / 分享链接能回到同一个页签
watch(activeTab, value => {
  if (route.path !== selfPath) return;
  void router.replace({ query: { ...route.query, tab: value } });
});

// 路由按 path 复用本页(meta.usePathKey):浏览器前进 / 后退、外部链接、点菜单只改了 ?tab= 时页面不再重建,
// 在这里切页签(其他页签里没保存的修改还在);没带 tab 的回到第一个页签,和直接打开这个地址一样
watch(
  () => route.query.tab,
  value => {
    if (route.path !== selfPath) return;
    activeTab.value = tabOf(value);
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
