<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref } from "vue";
import { onBeforeRouteLeave } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import dayjs from "dayjs";
import {
  type VmagentJobsCluster,
  type VmagentJobsPushResult,
  type VmagentJobsState,
  deleteClusterVmagentJobs,
  getVmagentJobs,
  pushVmagentJobs,
  saveClusterVmagentJobs,
  saveCommonVmagentJobs
} from "@/api/vmagent-jobs";
import YamlEditor from "@/components/YamlEditor.vue";
import {
  PUSH_STATUS_LABEL,
  PUSH_STATUS_TYPE,
  builtinLabel,
  builtinTagType,
  clusterConfigLabel,
  clusterConfigTagType,
  syncLabel,
  syncTagType,
  vmagentLabel,
  vmagentTagType,
  yamlJobsError
} from "./vmagent-jobs-utils";

defineOptions({ name: "SystemVmagentJobs" });

const loading = ref(false);
const loaded = ref(false);
const loadError = ref("");
const saving = ref(false);
const pushing = ref(false);
const state = ref<VmagentJobsState | null>(null);
const activeTab = ref("builtin");
const selectedEnv = ref("");
const commonText = ref("");
const commonBaseline = ref("");
const builtinText = ref("");
const selectedEnvs = ref<string[]>([]);
const clusterText = reactive<Record<string, string>>({});
const clusterBaseline = reactive<Record<string, string>>({});
const resultVisible = ref(false);
const pushResult = ref<VmagentJobsPushResult[]>([]);
const pushDialog = reactive<{
  visible: boolean;
  scope: "builtin" | "common" | "cluster";
  env: string;
  envs: string[];
}>({ visible: false, scope: "common", env: "", envs: [] });

const clusters = computed(() => state.value?.clusters ?? []);
const selectedCluster = computed(() =>
  clusters.value.find(item => item.env === selectedEnv.value)
);
const busy = computed(() => loading.value || saving.value || pushing.value);
const commonDirty = computed(
  () => loaded.value && commonText.value !== commonBaseline.value
);
const clusterDirty = computed(
  () =>
    loaded.value &&
    !!selectedEnv.value &&
    clusterText[selectedEnv.value] !== clusterBaseline[selectedEnv.value]
);
const dirtyEnvs = computed(
  () =>
    new Set(
      Object.keys(clusterText).filter(
        env => clusterText[env] !== clusterBaseline[env]
      )
    )
);
const anyDirty = computed(() => commonDirty.value || dirtyEnvs.value.size > 0);
const commonError = computed(() => yamlJobsError(commonText.value));
const clusterError = computed(() => yamlJobsError(selectedText.value));
const commonTargetCount = computed(
  () => clusters.value.filter(item => item.vmagent !== "reuse").length
);
const commonSyncedCount = computed(
  () =>
    clusters.value.filter(
      item => item.vmagent !== "reuse" && item.common_synced
    ).length
);
const builtinSyncedCount = computed(
  () =>
    clusters.value.filter(
      item => item.vmagent !== "reuse" && item.builtin_synced
    ).length
);
const pushTitle = computed(() => {
  if (pushDialog.scope === "builtin") return "下发内置任务";
  if (pushDialog.scope === "common") return "下发公共任务";
  return pushDialog.env ? "下发到集群" : "批量下发独立任务";
});
const commonLastPush = computed(() => {
  const times = clusters.value
    .map(item => item.pushed_at)
    .filter((item): item is string => !!item)
    .sort();
  return times.length ? times[times.length - 1] : "";
});

const selectedText = computed({
  get: () => clusterText[selectedEnv.value] ?? "",
  set: value => {
    if (selectedEnv.value) clusterText[selectedEnv.value] = value ?? "";
  }
});

function formatTime(value: string | null | undefined) {
  if (!value) return "";
  const parsed = dayjs(value);
  return parsed.isValid() ? parsed.format("YYYY-MM-DD HH:mm:ss") : value;
}

/**
 * 用接口返回的状态刷新页面。all=true 用服务端的文本覆盖编辑区（第一次加载）；
 * 否则只更新下发状态和没改过的编辑区，保留其他页签 / 集群里没保存的修改。
 */
function apply(
  data: VmagentJobsState,
  options: { all?: boolean; common?: boolean; env?: string } = {}
) {
  const all = options.all === true;
  const dirtyCommon = !all && commonText.value !== commonBaseline.value;
  const dirty = new Set<string>();
  if (!all) {
    for (const env of Object.keys(clusterText)) {
      if (clusterText[env] !== clusterBaseline[env]) dirty.add(env);
    }
  }
  state.value = data;
  builtinText.value = data.builtin ?? "";
  commonBaseline.value = data.common ?? "";
  if (all || options.common || !dirtyCommon)
    commonText.value = data.common ?? "";

  const next = new Map((data.clusters ?? []).map(item => [item.env, item]));
  for (const env of Object.keys(clusterBaseline)) {
    if (!next.has(env)) {
      delete clusterBaseline[env];
      delete clusterText[env];
    }
  }
  for (const [env, item] of next) {
    clusterBaseline[env] = item.yaml ?? "";
    if (all || options.env === env || !dirty.has(env)) {
      clusterText[env] = item.yaml ?? "";
    }
  }
  if (!selectedEnv.value || !next.has(selectedEnv.value)) {
    selectedEnv.value = data.clusters?.[0]?.env ?? "";
  }
}

async function load(all = false) {
  loading.value = true;
  loadError.value = "";
  try {
    const response = await getVmagentJobs();
    apply(response.data, { all });
    loaded.value = true;
  } catch (error) {
    loadError.value = error instanceof Error ? error.message : String(error);
  } finally {
    loading.value = false;
  }
}

async function saveCommon() {
  if (commonError.value) {
    ElMessage.error(commonError.value);
    return;
  }
  saving.value = true;
  try {
    const response = await saveCommonVmagentJobs(commonText.value);
    const saved = response.data.common ?? "";
    apply(response.data, { common: true });
    // 服务端会去掉整段多余缩进 / 规范化格式；保存成功后以返回值为准。
    // 等编辑器把 setValue 触发的 change 事件处理完再写一次，避免被旧值覆盖后按钮又变灰。
    await nextTick();
    commonText.value = saved;
    commonBaseline.value = saved;
    ElMessage.success("公共任务已保存，下发后生效");
  } catch {
    // http 封装已经提示错误
  } finally {
    saving.value = false;
  }
}

async function saveCluster() {
  if (!selectedEnv.value) return;
  if (clusterError.value) {
    ElMessage.error(clusterError.value);
    return;
  }
  saving.value = true;
  try {
    const env = selectedEnv.value;
    const response = await saveClusterVmagentJobs(env, selectedText.value);
    const saved =
      response.data.clusters.find(item => item.env === env)?.yaml ?? "";
    apply(response.data, { env });
    await nextTick();
    if (selectedEnv.value === env) {
      clusterText[env] = saved;
      clusterBaseline[env] = saved;
    }
    ElMessage.success(`集群 ${env} 的独立任务已保存，下发后生效`);
  } catch {
    // http 封装已经提示错误
  } finally {
    saving.value = false;
  }
}

async function removeCluster() {
  const env = selectedEnv.value;
  if (!env || !selectedCluster.value?.has_config) return;
  try {
    await ElMessageBox.confirm(
      `删除集群 ${env} 的独立任务？集群里的配置要等下次下发（或删除后下发公共任务）才会更新。`,
      "删除独立任务",
      { confirmButtonText: "删除", cancelButtonText: "取消", type: "warning" }
    );
  } catch {
    return;
  }
  saving.value = true;
  try {
    const response = await deleteClusterVmagentJobs(env);
    apply(response.data, { env });
    delete clusterText[env];
    delete clusterBaseline[env];
    ElMessage.success("已删除，下发后生效");
  } catch {
    // http 封装已经提示错误
  } finally {
    saving.value = false;
  }
}

async function selectCluster(env: string) {
  if (!env || env === selectedEnv.value) return;
  if (clusterDirty.value) {
    try {
      await ElMessageBox.confirm(
        "当前集群的独立任务还没保存，切换后修改会保留在本页，但不会自动保存，是否继续？",
        "未保存的修改",
        {
          confirmButtonText: "继续切换",
          cancelButtonText: "继续编辑",
          type: "warning"
        }
      );
    } catch {
      return;
    }
  }
  selectedEnv.value = env;
}

function defaultPushTargets() {
  return clusters.value
    .filter(
      item =>
        item.online &&
        item.vmagent !== "reuse" &&
        !dirtyEnvs.value.has(item.env)
    )
    .map(item => item.env);
}

function openPush(scope: "builtin" | "common", env?: string) {
  if (commonDirty.value) {
    ElMessage.warning("请先保存公共任务");
    return;
  }
  if (
    env &&
    clusters.value.find(item => item.env === env)?.vmagent === "reuse"
  ) {
    ElMessage.warning("这个集群不安装 vmagent，无需下发");
    return;
  }
  if (env && dirtyEnvs.value.has(env)) {
    ElMessage.warning(`请先保存集群 ${env} 的独立任务`);
    return;
  }
  pushDialog.scope = scope;
  pushDialog.env = "";
  pushDialog.envs = env ? [env] : defaultPushTargets();
  pushDialog.visible = true;
}

function openBatchPush(scope: "builtin" | "common" | "cluster") {
  if (!selectedEnvs.value.length) return;
  if (commonDirty.value) {
    ElMessage.warning("请先保存公共任务");
    return;
  }
  const dirty = selectedEnvs.value.filter(env => dirtyEnvs.value.has(env));
  if (dirty.length) {
    ElMessage.warning(`请先保存集群 ${dirty.join("、")} 的独立任务`);
    return;
  }
  const notReady = selectedEnvs.value.filter(env => {
    const cluster = clusters.value.find(item => item.env === env);
    return !cluster?.online || cluster.vmagent === "reuse";
  });
  if (notReady.length) {
    ElMessage.warning(
      `集群 ${notReady.join("、")} 离线或未安装 vmagent，无法下发`
    );
    return;
  }
  pushDialog.scope = scope;
  pushDialog.env = "";
  pushDialog.envs = [...selectedEnvs.value];
  pushDialog.visible = true;
}

function handleSelectionChange(rows: VmagentJobsCluster[]) {
  selectedEnvs.value = rows.map(row => row.env);
}

function canSelect(row: VmagentJobsCluster) {
  return row.online && row.vmagent !== "reuse";
}

function openClusterPush(env = selectedEnv.value) {
  if (!env) return;
  if (commonDirty.value) {
    ElMessage.warning("请先保存公共任务");
    return;
  }
  const cluster = clusters.value.find(item => item.env === env);
  if (!cluster) return;
  if (!cluster.online) {
    ElMessage.warning("这个集群的 Agent 离线，无法下发");
    return;
  }
  if (cluster.vmagent === "reuse") {
    ElMessage.warning("这个集群不安装 vmagent，无需下发");
    return;
  }
  const dirty =
    env === selectedEnv.value
      ? clusterDirty.value
      : clusterText[env] !== clusterBaseline[env];
  if (dirty) {
    ElMessage.warning(`请先保存集群 ${env} 的独立任务`);
    return;
  }
  pushDialog.scope = "cluster";
  pushDialog.env = env;
  pushDialog.envs = [];
  pushDialog.visible = true;
}

async function confirmPush() {
  const singleCluster = pushDialog.scope === "cluster" && !!pushDialog.env;
  if (!singleCluster && !pushDialog.envs.length) {
    ElMessage.warning("请选择要下发的集群");
    return;
  }
  if (!commonText.value.trim()) {
    try {
      await ElMessageBox.confirm(
        pushDialog.scope === "builtin"
          ? "公共任务为空，下发内置任务时会同时写入空的公共任务，是否继续？"
          : "公共任务为空，下发后会清空这些集群的公共抓取任务，是否继续？",
        "公共任务为空",
        {
          confirmButtonText: "继续下发",
          cancelButtonText: "取消",
          type: "warning"
        }
      );
    } catch {
      return;
    }
  }
  pushing.value = true;
  try {
    const response = await pushVmagentJobs(
      singleCluster
        ? { scope: "cluster", env: pushDialog.env }
        : { scope: pushDialog.scope, envs: pushDialog.envs }
    );
    pushResult.value = response.data.results;
    resultVisible.value = true;
    pushDialog.visible = false;
    selectedEnvs.value = [];
    await load();
  } catch {
    // http 封装已经提示错误
  } finally {
    pushing.value = false;
  }
}

async function beforeLeaveTab(name: string | number) {
  if (activeTab.value === "common" && commonDirty.value) {
    try {
      await ElMessageBox.confirm(
        "公共任务还没保存，切换页签不会保存，修改会保留在本页，是否继续？",
        "未保存的修改",
        {
          confirmButtonText: "继续切换",
          cancelButtonText: "继续编辑",
          type: "warning"
        }
      );
      return true;
    } catch {
      return false;
    }
  }
  if (activeTab.value === "cluster" && clusterDirty.value) {
    try {
      await ElMessageBox.confirm(
        "当前集群的独立任务还没保存，切换页签不会保存，修改会保留在本页，是否继续？",
        "未保存的修改",
        {
          confirmButtonText: "继续切换",
          cancelButtonText: "继续编辑",
          type: "warning"
        }
      );
      return true;
    } catch {
      return false;
    }
  }
  return true;
}

onBeforeRouteLeave(async () => {
  if (!anyDirty.value) return true;
  try {
    await ElMessageBox.confirm(
      "还有没保存的抓取任务，离开页面后会丢失，是否继续？",
      "未保存的修改",
      {
        confirmButtonText: "离开",
        cancelButtonText: "留在此页",
        type: "warning"
      }
    );
    return true;
  } catch {
    return false;
  }
});

onMounted(() => load(true));
</script>

<template>
  <div class="vmagent-jobs-page">
    <el-card v-loading="loading" class="main-card">
      <template #header>
        <div class="card-header">
          <div class="header-title">
            <span>vmagent 采集任务</span>
            <el-tag size="small" effect="plain">kubedoor 命名空间</el-tag>
          </div>
          <span v-if="state?.updated_at" class="hint">
            上次更新：{{ state.updated_by || "未知" }} ·
            {{ formatTime(state.updated_at) }}
          </span>
        </div>
      </template>

      <el-alert type="info" :closable="false" class="page-alert">
        <template #title>
          只管理抓取任务（scrape_configs）。公共任务对所有集群生效；独立任务只对选中的集群生效。
          保存只写入控制端，点「下发」后才会更新集群里的
          vmagent；保存时会自动去掉整段统一多出来的缩进（保留注释）。
        </template>
      </el-alert>
      <el-alert type="info" :closable="false" class="page-alert">
        <template #title>
          安装清单里的 6
          个内置任务（vmagent、k8s-node-exporter、k8s-kubelet、k8s-cadvisor、
          kube-state-metrics、k8s-pods-jvm）在「内置任务」页签只读查看；如果在集群里改过，可以在那里下发恢复。
          「公共任务」「独立任务」里配置的是额外的抓取任务。抓取任务里如果需要账号密码，建议用
          password_file / bearer_token_file 引用集群里的
          Secret，不要直接写明文口令。
        </template>
      </el-alert>

      <el-alert
        v-if="loadError"
        type="error"
        :closable="false"
        show-icon
        class="page-alert"
        :title="`读取采集任务失败：${loadError}`"
      >
        <el-button size="small" :disabled="busy" @click="load(true)"
          >重新加载</el-button
        >
      </el-alert>

      <el-tabs
        v-model="activeTab"
        :before-leave="beforeLeaveTab"
        class="jobs-tabs"
      >
        <el-tab-pane label="内置任务" name="builtin">
          <div class="section-head">
            <div>
              <div class="section-title">安装清单自带的 6 个任务</div>
              <div class="hint">
                只读。vmagent、k8s-node-exporter、k8s-kubelet、k8s-cadvisor、kube-state-metrics、
                k8s-pods-jvm 由安装 /
                修复维护，不能在这里编辑；如果在集群里改过，可以在这里下发恢复。
              </div>
            </div>
            <div class="section-actions">
              <span class="hint">
                已同步 {{ builtinSyncedCount }}/{{ commonTargetCount }}
              </span>
              <el-button
                type="primary"
                :disabled="!loaded || busy || commonDirty"
                @click="openPush('builtin')"
              >
                下发到集群
              </el-button>
            </div>
          </div>
          <YamlEditor :model-value="builtinText" height="420px" read-only />
          <div class="hint builtin-note">
            下发时会按当前安装模板重新生成内置任务（KSM 固定在 kubedoor
            命名空间），写入 vmagent-config/scrape.yml，并保留集群里的公共任务 /
            独立任务。
          </div>
        </el-tab-pane>

        <el-tab-pane label="公共任务" name="common">
          <div class="section-head">
            <div>
              <div class="section-title">所有集群共用</div>
              <div class="hint">
                写在 common.yml，和每个集群的独立任务一起加载；job_name
                不能和独立任务、内置任务重复。
              </div>
            </div>
            <div class="section-actions">
              <span class="hint">
                已同步 {{ commonSyncedCount }}/{{ commonTargetCount }}
                <template v-if="commonLastPush">
                  · 最近下发 {{ formatTime(commonLastPush) }}
                </template>
              </span>
              <el-button :disabled="!loaded || busy" @click="saveCommon"
                >保存</el-button
              >
              <el-button
                type="primary"
                :disabled="!loaded || busy || commonDirty"
                @click="openPush('common')"
              >
                下发到集群
              </el-button>
            </div>
          </div>
          <YamlEditor v-model="commonText" height="420px" :read-only="busy" />
          <div v-if="commonError" class="editor-error">{{ commonError }}</div>
          <div class="example">
            <span class="example-title">格式示例</span>
            <pre>
- job_name: my-job
  static_configs:
    - targets: ["10.0.0.1:9100"]</pre
            >
          </div>
        </el-tab-pane>

        <el-tab-pane label="独立任务" name="cluster">
          <div class="section-head">
            <div>
              <div class="section-title">每个集群独有</div>
              <div class="hint">
                写在
                cluster.yml，只对这个集群生效；下发独立任务时会连同公共任务一起下发。
              </div>
            </div>
            <el-select
              :model-value="selectedEnv"
              placeholder="选择集群"
              class="env-select"
              :disabled="busy"
              @update:model-value="selectCluster"
            >
              <el-option
                v-for="item in clusters"
                :key="item.env"
                :label="item.env"
                :value="item.env"
              >
                <span>{{ item.env }}</span>
                <el-tag
                  v-if="!item.online"
                  size="small"
                  type="info"
                  class="option-tag"
                >
                  离线
                </el-tag>
              </el-option>
            </el-select>
          </div>

          <div v-if="selectedCluster" class="cluster-status">
            <el-tag
              :type="selectedCluster.online ? 'success' : 'info'"
              size="small"
            >
              {{ selectedCluster.online ? "在线" : "离线" }}
            </el-tag>
            <el-tag
              :type="vmagentTagType(selectedCluster.vmagent)"
              size="small"
            >
              vmagent：{{ vmagentLabel(selectedCluster.vmagent) }}
            </el-tag>
            <el-tag
              v-if="selectedCluster.vmagent === 'reuse'"
              type="info"
              size="small"
            >
              公共任务：不需要
            </el-tag>
            <el-tag
              v-else
              :type="syncTagType(selectedCluster.common_synced)"
              size="small"
            >
              公共任务：{{ syncLabel(selectedCluster.common_synced) }}
            </el-tag>
            <el-tag
              v-if="selectedCluster.vmagent === 'reuse'"
              type="info"
              size="small"
            >
              独立任务：不需要
            </el-tag>
            <el-tag
              v-else
              :type="clusterConfigTagType(selectedCluster)"
              size="small"
            >
              独立任务：{{ clusterConfigLabel(selectedCluster) }}
            </el-tag>
            <span v-if="selectedCluster.pushed_at" class="hint">
              最近下发：{{ formatTime(selectedCluster.pushed_at) }}
            </span>
          </div>

          <YamlEditor
            v-model="selectedText"
            height="420px"
            :read-only="busy || !selectedEnv"
          />
          <div v-if="clusterError" class="editor-error">{{ clusterError }}</div>
          <div class="section-actions cluster-actions">
            <el-button
              :disabled="!loaded || busy || !selectedEnv"
              @click="saveCluster"
            >
              保存
            </el-button>
            <el-button
              type="primary"
              :disabled="
                !loaded ||
                busy ||
                !selectedEnv ||
                clusterDirty ||
                commonDirty ||
                !selectedCluster?.online ||
                selectedCluster?.vmagent === 'reuse'
              "
              @click="openClusterPush()"
            >
              下发到此集群
            </el-button>
            <el-button
              type="danger"
              plain
              :disabled="!loaded || busy || !selectedCluster?.has_config"
              @click="removeCluster"
            >
              删除此集群配置
            </el-button>
          </div>
        </el-tab-pane>

        <el-tab-pane label="下发状态" name="status">
          <div class="section-head">
            <div class="hint">
              按最近一次下发的内容判断是否同步；在集群里直接改过 vmagent-jobs
              时这里看不出来，可以重新下发覆盖。
            </div>
            <el-button :disabled="!loaded || busy" @click="load()"
              >刷新</el-button
            >
          </div>
          <div class="status-toolbar">
            <span class="hint">已选 {{ selectedEnvs.length }} 个集群</span>
            <el-button
              size="small"
              type="primary"
              plain
              :disabled="!selectedEnvs.length || busy || commonDirty"
              @click="openBatchPush('builtin')"
            >
              批量下发内置
            </el-button>
            <el-button
              size="small"
              type="primary"
              plain
              :disabled="!selectedEnvs.length || busy || commonDirty"
              @click="openBatchPush('common')"
            >
              批量下发公共
            </el-button>
            <el-button
              size="small"
              type="primary"
              plain
              :disabled="!selectedEnvs.length || busy || commonDirty"
              @click="openBatchPush('cluster')"
            >
              批量下发独立
            </el-button>
          </div>
          <el-table
            :data="clusters"
            border
            size="small"
            row-key="env"
            empty-text="还没有集群"
            @selection-change="handleSelectionChange"
          >
            <el-table-column
              type="selection"
              width="45"
              :selectable="canSelect"
            />
            <el-table-column prop="env" label="集群" min-width="150" />
            <el-table-column label="在线" width="75" align="center">
              <template #default="{ row }">
                <el-tag :type="row.online ? 'success' : 'info'" size="small">
                  {{ row.online ? "在线" : "离线" }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="vmagent" width="95" align="center">
              <template #default="{ row }">
                <el-tag :type="vmagentTagType(row.vmagent)" size="small">
                  {{ vmagentLabel(row.vmagent) }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="内置任务" width="95" align="center">
              <template #default="{ row }">
                <el-tag v-if="row.vmagent === 'reuse'" type="info" size="small">
                  不需要
                </el-tag>
                <el-tag v-else :type="builtinTagType(row)" size="small">
                  {{ builtinLabel(row) }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="公共任务" width="95" align="center">
              <template #default="{ row }">
                <el-tag v-if="row.vmagent === 'reuse'" type="info" size="small">
                  不需要
                </el-tag>
                <el-tag
                  v-else
                  :type="syncTagType(row.common_synced)"
                  size="small"
                >
                  {{ syncLabel(row.common_synced) }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="独立任务" width="100" align="center">
              <template #default="{ row }">
                <el-tag v-if="row.vmagent === 'reuse'" type="info" size="small">
                  不需要
                </el-tag>
                <el-tag v-else :type="clusterConfigTagType(row)" size="small">
                  {{ clusterConfigLabel(row) }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="最近下发" min-width="210">
              <template #default="{ row }">
                <div v-if="row.builtin_pushed_at" class="push-line">
                  内置：{{ formatTime(row.builtin_pushed_at) }}
                  <span v-if="row.builtin_pushed_by" class="hint">
                    · {{ row.builtin_pushed_by }}
                  </span>
                </div>
                <div v-if="row.pushed_at" class="push-line">
                  公共/独立：{{ formatTime(row.pushed_at) }}
                  <span v-if="row.pushed_by" class="hint">
                    · {{ row.pushed_by }}
                  </span>
                </div>
                <span
                  v-if="!row.pushed_at && !row.builtin_pushed_at"
                  class="hint"
                >
                  未下发
                </span>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="315" fixed="right">
              <template #default="{ row }">
                <el-button
                  size="small"
                  type="primary"
                  plain
                  :disabled="
                    busy ||
                    !row.online ||
                    row.vmagent === 'reuse' ||
                    commonDirty ||
                    dirtyEnvs.has(row.env)
                  "
                  @click="openPush('builtin', row.env)"
                >
                  下发内置
                </el-button>
                <el-button
                  size="small"
                  type="primary"
                  plain
                  :disabled="
                    busy ||
                    !row.online ||
                    row.vmagent === 'reuse' ||
                    commonDirty ||
                    dirtyEnvs.has(row.env)
                  "
                  @click="openPush('common', row.env)"
                >
                  下发公共
                </el-button>
                <el-button
                  size="small"
                  type="primary"
                  plain
                  :disabled="
                    busy ||
                    !row.online ||
                    row.vmagent === 'reuse' ||
                    commonDirty ||
                    dirtyEnvs.has(row.env)
                  "
                  @click="openClusterPush(row.env)"
                >
                  下发独立
                </el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>
      </el-tabs>
    </el-card>

    <el-dialog v-model="pushDialog.visible" :title="pushTitle" width="620px">
      <template v-if="pushDialog.scope === 'builtin'">
        <p>
          将按当前安装模板重新生成内置抓取任务（KSM 固定在 kubedoor
          命名空间），写入 <code>vmagent-config/scrape.yml</code>。
        </p>
        <p class="hint">
          同时会写入当前保存的公共任务和独立任务；如果公共任务为空，会把集群里的公共任务清空。
        </p>
      </template>
      <template v-else-if="pushDialog.scope === 'common'">
        <p>选择要下发公共任务的集群：</p>
      </template>
      <template v-else>
        <p v-if="pushDialog.env">
          将把公共任务和集群 <b>{{ pushDialog.env }}</b>
          的独立任务一起下发到这个集群。
        </p>
        <p v-else>
          将把公共任务和以下 {{ pushDialog.envs.length }}
          个集群各自的独立任务一起下发。
        </p>
        <p class="hint">
          vmagent 会在约 1 分钟内自动加载；如果集群还没挂载
          vmagent-jobs，会自动补上并重启 vmagent。
        </p>
      </template>

      <el-checkbox-group
        v-if="pushDialog.scope !== 'cluster'"
        v-model="pushDialog.envs"
        class="push-list"
      >
        <div v-for="item in clusters" :key="item.env" class="push-row">
          <el-checkbox
            :value="item.env"
            :disabled="
              !item.online ||
              item.vmagent === 'reuse' ||
              dirtyEnvs.has(item.env)
            "
          >
            <span>{{ item.env }}</span>
            <el-tag
              v-if="!item.online"
              size="small"
              type="info"
              class="option-tag"
            >
              离线
            </el-tag>
            <el-tag
              v-else-if="item.vmagent === 'reuse'"
              size="small"
              type="warning"
              class="option-tag"
            >
              未安装 vmagent
            </el-tag>
            <el-tag
              v-else-if="dirtyEnvs.has(item.env)"
              size="small"
              type="warning"
              class="option-tag"
            >
              有未保存修改
            </el-tag>
          </el-checkbox>
        </div>
      </el-checkbox-group>
      <div v-else class="push-list">
        <div
          v-for="env in pushDialog.env ? [pushDialog.env] : pushDialog.envs"
          :key="env"
          class="push-row"
        >
          {{ env }}
        </div>
      </div>
      <el-alert
        type="info"
        :closable="false"
        :title="
          pushDialog.scope === 'builtin'
            ? '下发内置任务会同时写入当前保存的公共 / 独立任务；未安装 vmagent 的集群会自动跳过。'
            : '未安装 vmagent 的集群会自动跳过；离线的集群无法下发。'
        "
      />
      <template #footer>
        <el-button @click="pushDialog.visible = false">取消</el-button>
        <el-button
          type="primary"
          :loading="pushing"
          :disabled="
            pushDialog.scope === 'cluster' && pushDialog.env
              ? false
              : !pushDialog.envs.length
          "
          @click="confirmPush"
        >
          确定下发
        </el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="resultVisible" title="下发结果" width="720px">
      <el-table :data="pushResult" border size="small">
        <el-table-column prop="env" label="集群" width="180" />
        <el-table-column label="结果" width="100" align="center">
          <template #default="{ row }">
            <el-tag :type="PUSH_STATUS_TYPE[row.status]" size="small">
              {{ PUSH_STATUS_LABEL[row.status] }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="message" label="说明" min-width="320" />
      </el-table>
      <template #footer>
        <el-button type="primary" @click="resultVisible = false"
          >关闭</el-button
        >
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.vmagent-jobs-page {
  padding: 0;
}

.main-card {
  margin-bottom: 16px;
}

.card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.header-title {
  display: flex;
  align-items: center;
  gap: 10px;
  font-weight: 600;
}

.page-alert {
  margin-bottom: 12px;
}

.jobs-tabs {
  margin-top: 4px;
}

.section-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 10px;
}

.section-title {
  font-weight: 600;
  margin-bottom: 4px;
}

.section-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.cluster-actions {
  justify-content: flex-end;
  margin-top: 10px;
}

.env-select {
  width: 260px;
  flex-shrink: 0;
}

.cluster-status {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 10px;
}

.hint {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.editor-error {
  margin-top: 6px;
  color: var(--el-color-danger);
  font-size: 12px;
}

.example {
  margin-top: 10px;
  padding: 8px 12px;
  background: var(--el-fill-color-light);
  border-radius: 4px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.example-title {
  font-weight: 600;
  margin-right: 8px;
}

.example pre {
  margin: 4px 0 0;
  font-family: var(--el-font-family-mono, monospace);
  white-space: pre-wrap;
}

.push-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 320px;
  overflow: auto;
  margin-bottom: 12px;
}

.push-row {
  display: flex;
  align-items: center;
}

.option-tag {
  margin-left: 6px;
}

.status-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
}

.push-line {
  line-height: 1.6;
}

.builtin-note {
  margin-top: 8px;
}
</style>
