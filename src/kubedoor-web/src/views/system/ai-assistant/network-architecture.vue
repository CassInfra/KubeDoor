<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import dayjs from "dayjs";
import { ElMessageBox } from "element-plus";
import { message } from "@/utils/message";
import {
  type ClusterArchitectureGroup,
  type ClusterArchitectureSettings,
  getClusterArchitectureConfig,
  getLogSourcesConfig,
  saveClusterArchitectureConfig
} from "@/api/system";
import MarkdownEditor from "@/views/system/log-sources/components/MarkdownEditor.vue";

defineOptions({ name: "SystemClusterArchitecture" });

const SUMMARY_MAX_LENGTH = 300;
const ARCHITECTURE_MAX_LENGTH = 20000;
let groupSeq = 0;

const loading = ref(false);
const saving = ref(false);
const loaded = ref(false);
const loadError = ref("");
const settings = ref<ClusterArchitectureSettings | null>(null);
const form = reactive<{ enabled: boolean; groups: ClusterArchitectureGroup[] }>({
  enabled: true,
  groups: []
});
const snapshot = ref("");
const legacyArchitecture = ref("");

const busy = computed(() => loading.value || saving.value);
const known = computed(() => settings.value?.clusters_known ?? []);
const dirty = computed(
  () => loaded.value && JSON.stringify(form) !== snapshot.value
);

const clusterOptions = computed(() => {
  const knownItems = known.value;
  const extra = new Set<string>();
  for (const group of form.groups) {
    for (const env of group.envs) {
      if (!knownItems.some(item => item.env === env)) extra.add(env);
    }
  }
  return [
    ...knownItems.map(item => ({
      value: item.env,
      aliases: item.aliases.join("、"),
      online: item.online,
      removed: false
    })),
    ...[...extra].map(env => ({
      value: env,
      aliases: "",
      online: false,
      removed: true
    }))
  ];
});

const overview = computed(() => {
  const clusters = new Set(form.groups.flatMap(group => group.envs)).size;
  return `${form.groups.length} 套说明 · 覆盖 ${clusters} 个集群`;
});

function newGroupId(): string {
  groupSeq += 1;
  return `arch-${Date.now().toString(36)}-${groupSeq}`;
}

function emptyGroup(envs: string[] = []): ClusterArchitectureGroup {
  return {
    id: newGroupId(),
    name: "",
    envs: [...envs],
    summary: "",
    architecture: "",
    updated_by: "",
    updated_at: ""
  };
}

function architectureTemplate(): string {
  return [
    "## 入口",
    "",
    "- 客户端 → 公网 CLB/WAF → istio-ingressgateway-ext",
    "- 域名 → VirtualService 的映射",
    "",
    "## 网关 / 路由",
    "",
    "- external Gateway → 各业务 VirtualService",
    "- internal Gateway → 内部东西向流量",
    "",
    "## 服务",
    "",
    "- 前端：namespace/... → Service → Deployment",
    "- 后端：namespace/... → Service → Deployment",
    "",
    "## 日志源对应",
    "",
    "- 入口网关访问日志：`ingress`",
    "- 应用日志：`app`",
    "- 链路 ID：`trace_id` / `request_id`",
    "",
    "## 域名归属 / 例外",
    "",
    "- beta-wms.casstime.com 不在本集群，属于 xxx"
  ].join("\n");
}

function errorText(reason: unknown, fallback: string): string {
  const error = reason as { response?: { data?: { message?: string } }; message?: string };
  return error?.response?.data?.message || error?.message || fallback;
}

function applySettings(data: ClusterArchitectureSettings) {
  settings.value = data;
  form.enabled = data.enabled;
  form.groups = data.groups.map(group => ({ ...group, envs: [...group.envs] }));
  snapshot.value = JSON.stringify(form);
  loaded.value = true;
}

async function load() {
  if (busy.value) return;
  loading.value = true;
  loadError.value = "";
  try {
    const res = await getClusterArchitectureConfig();
    applySettings(res.data);
    // 旧的全局说明只在历史日志配置里；提供“复制”迁移，不自动覆盖
    try {
      const legacy = await getLogSourcesConfig();
      legacyArchitecture.value = legacy.data.architecture || "";
    } catch {
      legacyArchitecture.value = "";
    }
  } catch (reason) {
    loadError.value = errorText(reason, "读取网络架构说明失败");
  } finally {
    loading.value = false;
  }
}

function validate(): string {
  const seenEnv = new Map<string, string>();
  const seenId = new Set<string>();
  for (const [index, group] of form.groups.entries()) {
    const label = `第 ${index + 1} 套说明`;
    if (!group.id) return `${label}缺少 ID`;
    if (seenId.has(group.id)) return `${label}的 ID 重复`;
    seenId.add(group.id);
    if (!group.envs.length) return `${label}至少选择一个集群`;
    for (const env of group.envs) {
      if (seenEnv.has(env)) {
        return `集群 ${env} 已经绑定在说明 ${seenEnv.get(env)} 里；一个集群只能属于一套说明`;
      }
      seenEnv.set(env, group.name || group.id);
    }
    if (group.name.length > 50) return `${label}的名称最长 50 个字符`;
    if (group.summary.length > SUMMARY_MAX_LENGTH) {
      return `${label}的摘要最长 ${SUMMARY_MAX_LENGTH} 个字符`;
    }
    if (group.architecture.length > ARCHITECTURE_MAX_LENGTH) {
      return `${label}的正文最长 ${ARCHITECTURE_MAX_LENGTH} 个字符`;
    }
  }
  return "";
}

async function save() {
  if (busy.value) return;
  const problem = validate();
  if (problem) {
    message(problem, { type: "warning" });
    return;
  }
  saving.value = true;
  try {
    const res = await saveClusterArchitectureConfig({
      enabled: form.enabled,
      groups: form.groups
    });
    applySettings(res.data);
    message("保存成功", { type: "success" });
  } catch (reason) {
    message(errorText(reason, "保存失败"), { type: "error" });
  } finally {
    saving.value = false;
  }
}

function addGroup() {
  form.groups.push(emptyGroup());
}

async function reset() {
  if (dirty.value) {
    try {
      await ElMessageBox.confirm("有未保存的修改，是否放弃？", "未保存的修改", {
        confirmButtonText: "放弃修改",
        cancelButtonText: "继续编辑",
        type: "warning"
      });
    } catch {
      return;
    }
  }
  await load();
}

async function removeGroup(index: number) {
  const group = form.groups[index];
  if (!group) return;
  try {
    await ElMessageBox.confirm(
      `删除「${group.name || group.id}」？它绑定的集群将不再有网络架构说明。`,
      "删除说明",
      { type: "warning", confirmButtonText: "删除", cancelButtonText: "取消" }
    );
  } catch {
    return;
  }
  form.groups.splice(index, 1);
}

async function insertTemplate(group: ClusterArchitectureGroup) {
  const template = architectureTemplate();
  if (!group.architecture.trim()) {
    group.architecture = template;
    return;
  }
  try {
    await ElMessageBox.confirm(
      "已经写了内容，示例会追加到末尾，改成实际的情况后再保存",
      "插入示例",
      { type: "info", confirmButtonText: "追加", cancelButtonText: "取消" }
    );
  } catch {
    return;
  }
  group.architecture = `${group.architecture.trim()}\n\n${template}`;
}

async function copyLegacy(group: ClusterArchitectureGroup) {
  if (!legacyArchitecture.value.trim()) {
    message("历史日志里没有旧的网络架构说明", { type: "warning" });
    return;
  }
  if (group.architecture.trim()) {
    try {
      await ElMessageBox.confirm(
        "当前说明已有内容，旧的全局说明会覆盖它。建议先复制到空说明，再按集群拆分。",
        "从历史日志复制",
        { type: "warning", confirmButtonText: "覆盖", cancelButtonText: "取消" }
      );
    } catch {
      return;
    }
  }
  group.architecture = legacyArchitecture.value;
}

function updatedText(group: ClusterArchitectureGroup): string {
  if (!group.updated_at) return "尚未保存过";
  const who = group.updated_by || "-";
  const when = dayjs(group.updated_at).format("YYYY-MM-DD HH:mm:ss");
  return `上次修改：${who} · ${when}`;
}

onMounted(load);
</script>

<template>
  <div class="cluster-architecture" v-loading="loading">
    <el-alert
      v-if="loadError"
      :title="loadError"
      type="error"
      show-icon
      :closable="false"
      class="page-alert"
    >
      <el-button size="small" @click="load">重试</el-button>
    </el-alert>

    <el-alert type="info" show-icon :closable="false" class="page-alert">
      <template #title>
        每个集群可以绑定一套网络架构说明；同一业务的生产 / 测试环境架构一样时，可以共用一套。
        AI 排查域名 / 路由 / 连不上时会先读这段说明，再用 <code>istio_routes</code> /
        <code>ingresses</code> 核对实时路由。说明可能过时，以实时查询为准。
      </template>
      <div class="alert-tip">
        不要填写密码、Token、Secret；这段说明会作为上下文发给模型服务商。
      </div>
    </el-alert>

    <el-card shadow="never" class="switch-card">
      <div class="switch-row">
        <div>
          <strong>启用网络架构说明</strong>
          <div class="hint">
            关闭后 AI 调用 <code>cluster_architecture</code> 会得到
            <code>not_configured</code>，但实时路由工具不受影响。
          </div>
          <div v-if="settings?.updated_at" class="hint">
            上次修改：{{ settings.updated_by || "-" }} ·
            {{ dayjs(settings.updated_at).format("YYYY-MM-DD HH:mm:ss") }}
          </div>
        </div>
        <el-switch v-model="form.enabled" :disabled="!loaded || saving" />
      </div>
    </el-card>

    <div class="toolbar">
      <div>
        <strong>说明列表</strong>
        <span class="hint inline">{{ overview }}</span>
      </div>
      <div class="toolbar-actions">
        <el-tag v-if="legacyArchitecture.trim()" type="info" effect="plain">
          历史日志里有一段旧说明，可在某套说明里点「从历史日志复制」
        </el-tag>
        <el-button type="primary" size="small" :disabled="!loaded || saving" @click="addGroup">
          新增一套说明
        </el-button>
      </div>
    </div>

    <el-empty
      v-if="loaded && !form.groups.length"
      description="还没有网络架构说明。点击「新增一套说明」，选择适用集群并填写入口 / 网关 / 转发关系。"
    >
      <el-button type="primary" @click="addGroup">新增一套说明</el-button>
    </el-empty>

    <el-card
      v-for="(group, index) in form.groups"
      :key="group.id"
      shadow="never"
      class="group-card"
    >
      <template #header>
        <div class="group-header">
          <div class="group-title">
            <span class="group-index">{{ index + 1 }}</span>
            <el-input
              v-model="group.name"
              placeholder="名称（可选，例如：WMS 生产 / 测试）"
              maxlength="50"
              class="name-input"
            />
            <el-tag v-if="group.id" type="info" effect="plain">{{ group.id }}</el-tag>
          </div>
          <div class="group-actions">
            <span class="hint inline">{{ updatedText(group) }}</span>
            <el-button size="small" :disabled="saving" @click="insertTemplate(group)">插入示例</el-button>
            <el-button
              v-if="legacyArchitecture.trim()"
              size="small"
              :disabled="saving"
              @click="copyLegacy(group)"
            >
              从历史日志复制
            </el-button>
            <el-button size="small" type="danger" plain :disabled="saving" @click="removeGroup(index)">
              删除
            </el-button>
          </div>
        </div>
      </template>

      <el-form label-position="top" class="group-form">
        <el-form-item label="适用集群（一套说明可以绑定多个集群）">
          <el-select
            v-model="group.envs"
            multiple
            filterable
            collapse-tags
            collapse-tags-tooltip
            placeholder="选择适用集群；同一业务的生产 / 测试环境可以一起选"
            class="cluster-select"
          >
            <el-option
              v-for="item in clusterOptions"
              :key="item.value"
              :value="item.value"
              :label="item.value"
            >
              <span>{{ item.value }}</span>
              <span v-if="item.aliases" class="cluster-aliases">{{ item.aliases }}</span>
              <el-tag v-if="item.removed" type="danger" size="small">已移除</el-tag>
              <el-tag v-else :type="item.online ? 'success' : 'info'" size="small">
                {{ item.online ? "在线" : "离线" }}
              </el-tag>
            </el-option>
          </el-select>
        </el-form-item>

        <el-form-item label="摘要（AI 每轮会看到；不填取正文第一行）">
          <el-input
            v-model="group.summary"
            maxlength="300"
            show-word-limit
            placeholder="例如：公网 CLB → istio-ingressgateway-ext → 各服务；beta-wms 不在本集群"
          />
        </el-form-item>

        <el-form-item label="网络架构说明（Markdown）">
          <MarkdownEditor
            v-model="group.architecture"
            :rows="14"
            :maxlength="ARCHITECTURE_MAX_LENGTH"
            placeholder="写清楚：入口、网关、DNS/CLB/WAF、Service 转发关系、各层对应哪个日志源、哪些域名不属于本集群"
          >
            <template #actions>
              <el-button size="small" :disabled="saving" @click="insertTemplate(group)">插入示例</el-button>
            </template>
          </MarkdownEditor>
        </el-form-item>
      </el-form>
    </el-card>

    <el-affix v-if="loaded" position="bottom" :offset="0">
      <div class="save-bar">
        <el-button type="primary" :loading="saving" :disabled="!loaded" @click="save">
          保存
        </el-button>
        <el-button :disabled="busy || !dirty" @click="reset">重置</el-button>
        <el-tag v-if="dirty" type="warning" effect="plain">有未保存的修改</el-tag>
        <span class="hint inline">{{ overview }}</span>
      </div>
    </el-affix>
  </div>
</template>

<style scoped lang="scss">
.cluster-architecture {
  max-width: 1280px;
  padding: 16px 16px 0;
}

.page-alert {
  margin-bottom: 12px;
}

.alert-tip {
  margin-top: 4px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.switch-card {
  margin-bottom: 12px;
}

.switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}

.hint {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.7;
}

.hint.inline {
  margin-left: 8px;
}

.toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin: 8px 0 12px;
}

.toolbar-actions {
  display: flex;
  gap: 8px;
  align-items: center;
}

.group-card {
  margin-bottom: 14px;
}

.group-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.group-title {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.group-index {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: var(--el-fill-color);
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.name-input {
  width: 280px;
}

.group-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.cluster-select {
  width: 100%;
}

.cluster-aliases {
  margin-left: 8px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.group-form {
  margin-top: 4px;
}

.save-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 16px;
  background: var(--el-bg-color);
  border-top: 1px solid var(--el-border-color);
}

@media (width <= 640px) {
  .cluster-architecture {
    padding: 12px 12px 0;
  }

  .name-input {
    width: 100%;
  }

  .group-header,
  .toolbar,
  .switch-row {
    align-items: flex-start;
    flex-direction: column;
  }
}
</style>
