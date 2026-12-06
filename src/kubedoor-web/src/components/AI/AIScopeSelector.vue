<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";
import {
  aiApi,
  type AIBatchMode,
  type AICluster,
  type AIResource,
  type AIScope
} from "@/api/ai";
import {
  AI_BATCH_DEFAULT_CONCURRENCY,
  AI_BATCH_MAX_CONCURRENCY,
  parseResourceKey,
  resourceKey
} from "@/utils/ai";

const props = defineProps<{
  modelValue: AIScope;
  clusters: AICluster[];
  disabled?: boolean;
  /** 系统管理员批量模式：K8S 下拉可多选 */
  multiple?: boolean;
  executionMode?: AIBatchMode;
  executionModeLocked?: boolean;
  concurrency?: number;
}>();
const emit = defineEmits<{
  "update:modelValue": [value: AIScope];
  "update:executionMode": [value: AIBatchMode];
  "update:concurrency": [value: number];
}>();
const namespaces = ref<AIResource[]>([]);
const deployments = ref<AIResource[]>([]);
const pods = ref<AIResource[]>([]);
type ResourceKind = "namespaces" | "deployments" | "pods";
const lists = { namespaces, deployments, pods };
const loading = reactive({
  namespaces: false,
  deployments: false,
  pods: false
});
const errors = reactive({ namespaces: "", deployments: "", pods: "" });
const error = computed(() =>
  [...new Set(Object.values(errors).filter(Boolean))].join("；")
);
const controllers = new Map<ResourceKind, AbortController>();
const available = computed(() => {
  const cluster = props.clusters.find(
    item => item.env === props.modelValue.env
  );
  return !!(cluster?.online || cluster?.configured);
});
const selected = computed(
  () =>
    props.modelValue.envs ??
    (props.modelValue.env ? [props.modelValue.env] : [])
);
const allSelected = computed(
  () =>
    props.clusters.length > 0 &&
    props.clusters.every(cluster => selected.value.includes(cluster.env))
);
const someSelected = computed(
  () => selected.value.length > 0 && !allSelected.value
);
const batchMode = computed(() => !!props.multiple && selected.value.length > 1);
const deployment = computed(() => resourceKey(props.modelValue.deployment));
const pod = computed(() => resourceKey(props.modelValue.pod));
const namespace = computed(() => props.modelValue.namespace || "");

function changeCluster(value: string | string[]) {
  const envs = Array.isArray(value)
    ? [...new Set(value)]
    : value
      ? [value]
      : [];
  emit("update:modelValue", {
    env: envs[0] || "",
    ...(props.multiple && envs.length > 1 ? { envs } : {}),
    namespace: null,
    deployment: null,
    pod: null
  });
}
function toggleAll(checked: string | number | boolean) {
  if (props.multiple)
    changeCluster(checked ? props.clusters.map(cluster => cluster.env) : []);
}
function changeNamespace(value: string) {
  if (batchMode.value) return;
  emit("update:modelValue", {
    ...props.modelValue,
    namespace: value || null,
    deployment: null,
    pod: null
  });
}
function changeDeployment(value: string) {
  if (batchMode.value) return;
  emit("update:modelValue", {
    ...props.modelValue,
    deployment: parseResourceKey(value),
    pod: null
  });
}
function changePod(value: string) {
  if (batchMode.value) return;
  emit("update:modelValue", {
    ...props.modelValue,
    pod: parseResourceKey(value)
  });
}

async function loadLevel(kind: ResourceKind) {
  controllers.get(kind)?.abort();
  controllers.delete(kind);
  const snapshot: AIScope = JSON.parse(JSON.stringify(props.modelValue));
  lists[kind].value = [];
  errors[kind] = "";
  loading[kind] = false;
  if (!snapshot.env || !available.value || batchMode.value) return;
  if (kind !== "namespaces" && !snapshot.namespace) return;
  if (kind === "pods" && !snapshot.deployment) return;
  const controller = new AbortController();
  controllers.set(kind, controller);
  loading[kind] = true;
  try {
    const response = await aiApi.resources(kind, snapshot, controller.signal);
    if (controllers.get(kind) !== controller || controller.signal.aborted)
      return;
    lists[kind].value = response.items || [];
  } catch (reason) {
    if (controllers.get(kind) !== controller || controller.signal.aborted)
      return;
    errors[kind] =
      reason instanceof Error ? reason.message : "资源列表加载失败";
  } finally {
    if (controllers.get(kind) === controller) {
      loading[kind] = false;
      controllers.delete(kind);
    }
  }
}

function retry() {
  for (const kind of ["namespaces", "deployments", "pods"] as ResourceKind[])
    if (errors[kind]) void loadLevel(kind);
}

watch(
  [() => props.modelValue.env, available, batchMode],
  () => void loadLevel("namespaces"),
  { immediate: true }
);
watch(
  [() => props.modelValue.env, namespace, available, batchMode],
  () => void loadLevel("deployments"),
  { immediate: true }
);
watch(
  [() => props.modelValue.env, namespace, deployment, available, batchMode],
  () => void loadLevel("pods"),
  { immediate: true }
);
onBeforeUnmount(() => {
  for (const controller of controllers.values()) controller.abort();
  controllers.clear();
});
</script>

<template>
  <div class="scope-panel">
    <div class="scope-controls">
      <label class="scope-field field-short field-cluster">
        <span>K8S</span>
        <el-select
          :model-value="multiple ? selected : modelValue.env"
          :multiple="multiple"
          :collapse-tags="multiple"
          :collapse-tags-tooltip="multiple"
          :disabled="disabled"
          filterable
          placeholder="选择集群"
          @change="changeCluster"
        >
          <!-- 全选放进下拉的第一项，不再在输入框旁边单独占一个按钮 -->
          <template v-if="multiple" #header>
            <el-checkbox
              class="cluster-check-all"
              :model-value="allSelected"
              :indeterminate="someSelected"
              :disabled="disabled"
              @change="toggleAll"
              >全选</el-checkbox
            >
          </template>
          <el-option
            v-for="cluster in clusters"
            :key="cluster.env"
            :value="cluster.env"
            :label="cluster.env"
          >
            <span>{{ cluster.env }}</span>
            <small class="cluster-state">{{
              cluster.online
                ? "Agent 在线"
                : cluster.configured
                  ? "已配置直连"
                  : "仅指标 / 历史"
            }}</small>
          </el-option>
        </el-select>
      </label>
      <template v-if="batchMode">
        <label class="scope-field field-execution">
          <span>执行模式</span>
          <el-select
            :model-value="executionMode ?? 'shared'"
            :disabled="disabled || executionModeLocked"
            aria-label="执行模式"
            @change="emit('update:executionMode', $event)"
          >
            <el-option label="单一会话" value="shared" />
            <el-option label="独立会话" value="independent" />
          </el-select>
        </label>
        <label
          v-if="executionMode === 'independent'"
          class="scope-field field-concurrency"
        >
          <span>任务并发数</span>
          <el-input-number
            :model-value="concurrency ?? AI_BATCH_DEFAULT_CONCURRENCY"
            :min="1"
            :max="AI_BATCH_MAX_CONCURRENCY"
            :precision="0"
            :value-on-clear="AI_BATCH_DEFAULT_CONCURRENCY"
            :disabled="disabled"
            controls-position="right"
            aria-label="任务并发数"
            @change="
              emit('update:concurrency', $event ?? AI_BATCH_DEFAULT_CONCURRENCY)
            "
          />
        </label>
      </template>
      <template v-else>
        <label class="scope-field field-short">
          <span>空间</span>
          <el-select
            :model-value="namespace"
            :empty-values="[null, undefined]"
            :disabled="disabled || !modelValue.env"
            :loading="loading.namespaces"
            filterable
            @change="changeNamespace"
          >
            <el-option label="全部" value="" />
            <el-option
              v-for="item in namespaces"
              :key="item.name"
              :label="item.name"
              :value="item.name"
            />
          </el-select>
        </label>
        <label class="scope-field field-long">
          <span>服务</span>
          <el-select
            :model-value="deployment"
            :empty-values="[null, undefined]"
            :disabled="disabled || !modelValue.env || !modelValue.namespace"
            :loading="loading.deployments"
            filterable
            @change="changeDeployment"
          >
            <template #label="{ label, value }">
              {{ parseResourceKey(value)?.name || label || value }}
            </template>
            <el-option label="全部" value="" />
            <el-option
              v-for="item in deployments"
              :key="resourceKey(item)"
              :label="item.name"
              :value="resourceKey(item)"
            />
          </el-select>
        </label>
        <label class="scope-field field-long field-pod">
          <span>Pod</span>
          <el-select
            :model-value="pod"
            :empty-values="[null, undefined]"
            :disabled="
              disabled ||
              !modelValue.env ||
              !modelValue.namespace ||
              !modelValue.deployment
            "
            :loading="loading.pods"
            filterable
            @change="changePod"
          >
            <template #label="{ label, value }">
              {{ parseResourceKey(value)?.name || label || value }}
            </template>
            <el-option label="全部" value="" />
            <el-option
              v-for="item in pods"
              :key="resourceKey(item)"
              :label="item.name"
              :value="resourceKey(item)"
            />
          </el-select>
        </label>
      </template>
      <!-- 调用方追加的选择（AI 对话框放 Skills），和资源选择排在同一行 -->
      <slot />
    </div>
    <div v-if="batchMode" class="batch-hint">
      已选 {{ selected.length }} 个集群<span
        v-if="executionMode === 'independent'"
      >
        · 每个集群单独运行，待审批的任务也占用并发名额</span
      ><span v-else> · 复用同一操作逐集群执行，结果汇总到当前会话</span>
    </div>
    <div v-else-if="error" class="scope-error">
      <span>部分资源列表不可用：{{ error }}</span>
      <el-button
        link
        type="primary"
        :disabled="Object.values(loading).some(Boolean) || disabled"
        @click="retry"
        >重试</el-button
      >
    </div>
  </div>
</template>

<style scoped lang="scss">
// 桌面端固定一行，字段按需分配宽度并允许收缩；手机端才换成两列
.scope-controls {
  display: flex;
  flex-wrap: nowrap;
  gap: 10px 12px;
  align-items: center;
}

// 字段名和下拉框同一行，省掉原来单独一行的字段名高度
.scope-field {
  display: flex;
  gap: 8px;
  align-items: center;
  min-width: 0;

  > span {
    flex: 0 0 auto;
    font-size: 12px;
    color: var(--el-text-color-regular);
    white-space: nowrap;
  }

  .el-select {
    flex: 1;
    width: auto;
    min-width: 0;
  }
}

.cluster-check-all {
  display: flex;
  align-items: center;
  height: 100%;
}

.batch-hint {
  margin-top: 8px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-secondary);
}

.field-execution {
  flex: 1 1 180px;
}

.field-concurrency {
  flex: 1 1 180px;

  .el-input-number {
    width: 100%;
  }
}

// 按可用空间自适应分配：K8S 给足宽度保证集群名完整，服务 / Pod / Skills 分享剩余空间
.field-short {
  flex: 1 1 120px;
}

.field-cluster {
  flex: 1.2 1 220px;
}

.field-long {
  flex: 1.5 1 180px;
}

.cluster-state {
  float: right;
  margin-left: 16px;
  color: var(--el-text-color-secondary);
}

.scope-error {
  display: flex;
  gap: 12px;
  align-items: center;
  margin-top: 8px;
  font-size: 12px;
  color: var(--el-color-danger);
}

@media (width <= 860px) {
  .scope-controls {
    flex-wrap: wrap;
    gap: 8px;
  }

  // 手机上两列
  .scope-field {
    flex: 1 1 calc(50% - 4px);
    max-width: none;
  }
}
</style>
