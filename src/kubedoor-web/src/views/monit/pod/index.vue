<template>
  <div class="pod-manager-container">
    <div class="search-section">
      <el-form
        :model="searchForm"
        inline
        class="query-form"
        style="margin-bottom: -18px"
      >
        <el-form-item label="K8S">
          <el-select
            v-model="searchForm.env"
            placeholder="请选择K8S环境"
            class="!w-[220px]"
            filterable
            @change="handleEnvChange"
          >
            <el-option
              v-for="item in envOptions"
              :key="item"
              :label="item"
              :value="item"
            />
          </el-select>
          <ClusterPermTag :env="searchForm.env" />
        </el-form-item>

        <el-form-item label="节点">
          <el-select
            v-model="searchForm.nodeName"
            placeholder="全部节点"
            class="!w-[180px]"
            filterable
            clearable
            :disabled="!searchForm.env"
            @change="handleNodeChange"
          >
            <el-option
              v-for="item in nodeOptions"
              :key="item"
              :label="item"
              :value="item"
            />
          </el-select>
        </el-form-item>

        <el-form-item label="命名空间">
          <div class="namespace-select-wrapper">
            <el-select
              v-model="searchForm.namespaces"
              placeholder="全部命名空间"
              class="!w-[220px]"
              filterable
              clearable
              multiple
              collapse-tags
              collapse-tags-tooltip
              :max-collapse-tags="2"
              :disabled="!envOptions.length"
              @change="handleNamespaceChange"
            >
              <el-option
                v-for="item in nsOptions"
                :key="item"
                :label="item"
                :value="item"
              />
            </el-select>
            <el-icon
              :class="[
                'namespace-refresh-icon',
                {
                  disabled: !searchForm.env || nsRefreshing,
                  'is-loading': nsRefreshing
                }
              ]"
              title="刷新命名空间"
              @click="handleNamespaceRefresh"
            >
              <Refresh />
            </el-icon>
          </div>
        </el-form-item>

        <el-form-item label="关键字">
          <el-input
            v-model="searchForm.keyword"
            placeholder="请输入关键字搜索"
            style="width: 200px"
            clearable
          />
        </el-form-item>

        <el-form-item>
          <el-button type="primary" :loading="loading" @click="handleQuery">
            查询
          </el-button>
        </el-form-item>

        <el-form-item>
          <el-button
            type="primary"
            plain
            :icon="Refresh"
            :loading="loading"
            @click="handleRefresh"
          >
            刷新
          </el-button>
        </el-form-item>

        <el-form-item class="right-auto">
          <el-button
            type="danger"
            plain
            :disabled="
              !selectedPods.length || !can('pod.delete', searchForm.env)
            "
            :loading="batchDeleting"
            @click="handleBatchDelete"
          >
            批量删除
          </el-button>
          <el-button
            type="success"
            :disabled="!can('resource.apply', searchForm.env)"
            @click="handleCreate"
            >新建</el-button
          >
        </el-form-item>
      </el-form>
    </div>

    <div class="mt-2">
      <el-card v-loading="loading" element-loading-text="加载中...">
        <!-- 虚拟表格:只渲染看得到的行,翻页、排序不用重建整张表。列宽规则见 table-layout.ts -->
        <div
          ref="tableWrapRef"
          class="pod-table-wrap"
          @mouseover="onTableMouseOver"
          @mouseleave="hideTip"
        >
          <el-table-v2
            v-if="tableWidth > 0"
            ref="tableV2Ref"
            class="pod-table"
            fixed
            row-key="podKey"
            :columns="tableColumns"
            :data="paginatedTableData"
            :width="tableWidth"
            :height="tableHeight"
            :row-height="ROW_HEIGHT"
            :header-height="ROW_HEIGHT"
            :v-scrollbar-size="0"
            :row-class="rowClass"
            :sort-by="tableSortBy"
            @column-sort="onColumnSort"
            @scroll="onTableScroll"
          >
            <template #header-cell="{ column }">
              <el-checkbox
                v-if="column.key === 'selection'"
                :model-value="allSelected"
                :indeterminate="partSelected"
                :disabled="!paginatedTableData.length"
                @change="toggleAll"
              />
              <template v-else>
                <span>{{ column.title }}</span>
                <span
                  v-if="column.sortable"
                  :class="[
                    'caret-wrapper',
                    sortField === column.key ? sortOrder : ''
                  ]"
                >
                  <i
                    class="sort-caret ascending"
                    @click.stop="sortByCaret(column.key, 'ascending')"
                  />
                  <i
                    class="sort-caret descending"
                    @click.stop="sortByCaret(column.key, 'descending')"
                  />
                </span>
              </template>
            </template>
            <template #cell="{ column, rowData, rowIndex }">
              <el-checkbox
                v-if="column.key === 'selection'"
                :model-value="selectedKeys.has(rowData.podKey)"
                @change="toggleRow(rowData, $event)"
              />
              <span
                v-else-if="column.key === 'namespace'"
                class="pod-cell-ellipsis"
                data-tip="overflow"
              >
                <el-tag
                  v-if="rowData.namespace"
                  type="primary"
                  effect="plain"
                  size="small"
                  disable-transitions
                >
                  {{ rowData.namespace }}
                </el-tag>
                <template v-else>-</template>
              </span>
              <div
                v-else-if="column.key === 'name'"
                class="pod-name-cell"
                data-tip="overflow"
              >
                {{ rowData.name }}
              </div>
              <template v-else-if="column.key === 'status'">
                <el-tag
                  v-if="rowData.status"
                  size="small"
                  effect="plain"
                  :type="getStatusTagType(rowData.status)"
                  disable-transitions
                  :data-tip="
                    NORMAL_STATUS.has(rowData.status) ? undefined : 'status'
                  "
                  :data-row="rowIndex"
                >
                  {{ rowData.status }}
                </el-tag>
                <span v-else>-</span>
              </template>
              <span
                v-else-if="column.key === 'pod_ip'"
                class="pod-cell-ellipsis"
                data-tip="overflow"
              >
                {{ rowData.pod_ip || "-" }}
              </span>
              <span
                v-else-if="column.key === 'restart_count'"
                :class="[
                  'numeric-cell',
                  getRestartClass(rowData.restart_count)
                ]"
              >
                {{ rowData.restart_count }}
              </span>
              <div
                v-else-if="column.key === 'containers'"
                class="containers-cell"
              >
                <template v-if="rowData.sortedContainers.length">
                  <span
                    v-for="(container, index) in rowData.sortedContainers"
                    :key="container.name"
                    class="container-status-emoji"
                    data-tip="container"
                    :data-row="rowIndex"
                    :data-index="index"
                  >
                    {{ getContainerEmoji(container) }}
                  </span>
                </template>
                <span v-else class="text-disabled">-</span>
              </div>
              <span
                v-else-if="column.key === 'current_cpu_cores'"
                :class="[
                  'numeric-cell',
                  getCpuClass(rowData.current_cpu_cores)
                ]"
              >
                {{ formatCpu(rowData.current_cpu_cores) }}
              </span>
              <span
                v-else-if="column.key === 'current_memory_mb'"
                :class="[
                  'numeric-cell',
                  getMemoryClass(rowData.current_memory_mb)
                ]"
              >
                {{ formatMemory(rowData.current_memory_mb) }}
              </span>
              <span
                v-else-if="column.key === 'node_name'"
                class="pod-cell-ellipsis"
                data-tip="overflow"
              >
                {{ rowData.node_name }}
              </span>
              <span
                v-else-if="column.key === 'controlled_by'"
                class="pod-cell-ellipsis"
                data-tip="overflow"
              >
                <el-tag
                  v-if="rowData.controlled_by"
                  size="small"
                  effect="plain"
                  disable-transitions
                >
                  {{ rowData.controlled_by }}
                </el-tag>
                <template v-else>-</template>
              </span>
              <span
                v-else-if="column.key === 'creation_timestamp'"
                class="pod-cell-ellipsis"
                data-tip="overflow"
              >
                {{ rowData.creationText }}
              </span>
              <div
                v-else-if="column.key === 'operation'"
                class="operation-cell"
              >
                <el-button
                  type="warning"
                  size="small"
                  :disabled="!searchForm.env"
                  plain
                  @click="handleViewEvents(rowData)"
                >
                  事件
                </el-button>
                <el-button
                  type="danger"
                  size="small"
                  :disabled="!searchForm.env"
                  plain
                  @click="handleViewAlarmDetail(rowData)"
                >
                  告警
                </el-button>
                <!-- 下拉菜单全表共用一个(见 openRowMenu) -->
                <el-button
                  type="primary"
                  size="small"
                  data-menu
                  :data-row="rowIndex"
                  @click="onRowMenuClick"
                >
                  操作
                </el-button>
              </div>
            </template>
            <template #empty>
              <div class="pod-table-empty">请先选择查询条件并点击查询</div>
            </template>
          </el-table-v2>
        </div>
        <div class="table-pagination">
          <el-pagination
            background
            layout="total, sizes, prev, pager, next, jumper"
            :total="filteredTableData.length"
            :page-sizes="pageSizeOptions"
            :page-size="pageSize"
            :current-page="currentPage"
            @size-change="handlePageSizeChange"
            @current-change="handlePageChange"
          />
        </div>
      </el-card>
    </div>

    <!-- 表格里共用的一个提示框:被截断的文字、异常状态的原因、容器详情(见 onTableMouseOver) -->
    <el-tooltip
      :visible="tip.visible"
      :virtual-ref="tipTarget"
      virtual-triggering
      placement="top"
      effect="dark"
      :persistent="false"
    >
      <template #content>
        <div @mouseenter="keepTip" @mouseleave="hideTip">
          <div v-if="tip.kind === 'status'" class="status-tooltip">
            <div>status_reason: {{ tip.row?.status_reason || "-" }}</div>
            <div>status_message: {{ tip.row?.status_message || "-" }}</div>
          </div>
          <pre v-else-if="tip.kind === 'container'" class="container-tooltip">{{
            tip.text
          }}</pre>
          <template v-else>{{ tip.text }}</template>
        </div>
      </template>
    </el-tooltip>

    <!-- 各行「操作」共用的下拉菜单:每行一个 el-dropdown 时滚动表格明显掉帧(见 openRowMenu) -->
    <el-dropdown
      ref="rowMenuRef"
      class="pod-row-menu"
      virtual-triggering
      :virtual-ref="rowMenuTarget"
      :persistent="false"
      @command="runRowAction"
      @visible-change="rowMenuVisible = $event"
    >
      <template #dropdown>
        <el-dropdown-menu>
          <el-dropdown-item command="ai">问 AI</el-dropdown-item>
          <el-dropdown-item
            command="shell"
            :disabled="!can('pod.shell', searchForm.env)"
            >终端</el-dropdown-item
          >
          <el-dropdown-item command="edit">编辑</el-dropdown-item>
          <el-dropdown-item command="logs">日志</el-dropdown-item>
          <el-dropdown-item
            command="isolate"
            :disabled="!can('pod.isolate', searchForm.env)"
            >隔离</el-dropdown-item
          >
          <el-dropdown-item
            command="delete"
            :disabled="!can('pod.delete', searchForm.env)"
            >删除</el-dropdown-item
          >
          <el-dropdown-item
            command="dump"
            :disabled="!can('pod.jvm', searchForm.env)"
            >Dump</el-dropdown-item
          >
          <el-dropdown-item
            command="jstack"
            :disabled="!can('pod.jvm', searchForm.env)"
            >Jstack</el-dropdown-item
          >
          <el-dropdown-item
            command="jfr"
            :disabled="!can('pod.jvm', searchForm.env)"
            >JFR</el-dropdown-item
          >
          <el-dropdown-item
            command="jvm"
            :disabled="!can('pod.jvm', searchForm.env)"
            >JVM</el-dropdown-item
          >
          <el-dropdown-item
            command="config"
            :disabled="!can('config.view', searchForm.env)"
            >获取运行配置</el-dropdown-item
          >
        </el-dropdown-menu>
      </template>
    </el-dropdown>

    <el-dialog
      v-model="createDialogVisible"
      title="新建Pod"
      fullscreen
      :close-on-click-modal="false"
      destroy-on-close
    >
      <div class="edit-container">
        <div class="yaml-editor-container">
          <div class="editor-header">
            <span class="editor-title">Pod YAML配置</span>
            <el-button
              type="primary"
              :loading="createSaveLoading"
              :disabled="!can('resource.apply', searchForm.env)"
              @click="handleCreateSave"
            >
              提交
            </el-button>
          </div>
          <div
            ref="createYamlEditorRef"
            v-loading="createYamlEditorLoading"
            class="yaml-editor create-yaml-editor"
          />
        </div>
      </div>
    </el-dialog>

    <el-dialog
      v-model="createUpdateMethodDialogVisible"
      title="选择更新方式"
      width="600px"
      :close-on-click-modal="false"
    >
      <div class="update-method-container">
        <div class="method-radio-row">
          <el-radio-group v-model="selectedCreateUpdateMethod">
            <el-radio value="create">Create - 新建</el-radio>
            <el-radio value="apply">Apply - 应用（推荐）</el-radio>
            <el-radio value="replace">Replace - 替换</el-radio>
          </el-radio-group>
        </div>
        <div class="method-description">
          <p v-if="selectedCreateUpdateMethod === 'create'">
            Create方式会按照提供的YAML直接创建Pod。
          </p>
          <p v-if="selectedCreateUpdateMethod === 'apply'">
            Apply方式会智能合并已有字段，推荐用于大多数更新场景。
          </p>
          <p v-if="selectedCreateUpdateMethod === 'replace'">
            Replace方式会完全替换配置，请确保YAML内容完整准确。
          </p>
        </div>
      </div>
      <template #footer>
        <span class="dialog-footer">
          <el-button @click="createUpdateMethodDialogVisible = false">
            取消
          </el-button>
          <el-button
            type="primary"
            :loading="createSaveLoading"
            @click="confirmCreateUpdate"
          >
            确认提交
          </el-button>
        </span>
      </template>
    </el-dialog>

    <!-- Pod编辑对话框 -->
    <el-dialog
      v-model="editDialogVisible"
      title="编辑Pod"
      width="95%"
      top="2.5vh"
      :close-on-click-modal="false"
      destroy-on-close
    >
      <div class="edit-container">
        <div class="yaml-editor-container">
          <div class="editor-header">
            <span class="editor-title">Pod YAML配置</span>
            <el-button
              type="primary"
              :loading="editSaveLoading"
              :disabled="!can('resource.apply', searchForm.env)"
              @click="handleEditSave"
            >
              提交
            </el-button>
          </div>
          <div
            ref="editYamlEditorRef"
            v-loading="editYamlEditorLoading"
            class="yaml-editor"
          />
        </div>
      </div>
    </el-dialog>

    <!-- 编辑更新方式选择弹框 -->
    <el-dialog
      v-model="editUpdateMethodDialogVisible"
      title="选择更新方式"
      width="400px"
      :close-on-click-modal="false"
    >
      <div class="update-method-container">
        <el-radio-group v-model="selectedEditUpdateMethod">
          <el-radio value="apply">Apply - 应用配置（推荐）</el-radio>
          <el-radio value="replace">Replace - 替换配置</el-radio>
        </el-radio-group>
        <div class="method-description">
          <p v-if="selectedEditUpdateMethod === 'apply'">
            Apply方式会智能合并配置，保留现有的其他字段，适用于大部分场景。
          </p>
          <p v-if="selectedEditUpdateMethod === 'replace'">
            Replace方式会完全替换现有配置，请确保YAML包含所有必要字段。
          </p>
        </div>
      </div>
      <template #footer>
        <span class="dialog-footer">
          <el-button @click="editUpdateMethodDialogVisible = false"
            >取消</el-button
          >
          <el-button
            type="primary"
            :loading="editSaveLoading"
            @click="confirmEditUpdate"
          >
            确认更新
          </el-button>
        </span>
      </template>
    </el-dialog>

    <PodLogViewer ref="logViewerRef" />

    <!-- 获取运行配置:master 调「系统管理 → 获取运行配置接口」配置的接口 -->
    <RuntimeConfigDialog ref="runtimeConfigRef" />

    <el-dialog
      v-model="resultDialogVisible"
      class="result-dialog"
      :width="
        currentOperation === 'jstack' || currentOperation === 'dump'
          ? '95%'
          : '700px'
      "
      :top="
        currentOperation === 'jstack' || currentOperation === 'dump'
          ? '2.5vh'
          : '15vh'
      "
      destroy-on-close
    >
      <pre
        class="result-content"
        :style="
          currentOperation === 'jstack' || currentOperation === 'dump'
            ? { 'max-height': '82vh', 'overflow-y': 'auto' }
            : { 'max-height': '600px', 'overflow-y': 'auto' }
        "
        v-html="resultMessage"
      />
      <template #footer>
        <el-button type="primary" @click="handleCopyAndClose">关闭</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import {
  computed,
  h,
  nextTick,
  onBeforeUnmount,
  onMounted,
  reactive,
  ref,
  shallowRef,
  watch
} from "vue";
import {
  ElMessage,
  ElMessageBox,
  ElTableV2,
  TableV2FixedDir,
  TableV2SortOrder
} from "element-plus";
import type { CheckboxValueType } from "element-plus";
import { useEventListener, useResizeObserver } from "@vueuse/core";
import { Refresh } from "@element-plus/icons-vue";
import dayjs from "dayjs";
import { getAgentNames } from "@/api/istio";
import {
  getPromNamespace,
  showAddLabel,
  getNodeResourceRank
} from "@/api/monit";
import { getNodesList } from "@/api/node";
import {
  getPodList,
  deletePodsBatch,
  type PodContainerStatus,
  type PodItem,
  type DeletePodsPayload
} from "@/api/pod";
import {
  modifyPod,
  deletePod,
  autoDump,
  autoJstack,
  autoJfr,
  autoJvmMem
} from "@/api/alarm";
import { updateServiceContent, getServiceContent } from "@/api/service";
import { useSearchStoreHook } from "@/store/modules/search";
import { usePermission } from "@/utils/usePermission";
import { openPodShell } from "@/utils/podShell";
import { deploymentOfPod, podQuestion } from "@/utils/ai";
import { useAskAI } from "@/utils/useAskAI";
import PodLogViewer from "@/views/monit/components/PodLogViewer.vue";
import RuntimeConfigDialog from "@/views/monit/components/RuntimeConfigDialog.vue";
import type * as Monaco from "monaco-editor";
import { useMonacoLoader } from "../utils/useMonacoLoader";
import { usePageKeepAlive } from "../utils/usePageKeepAlive";
import { layoutColumns, type PodColumnSpec } from "./table-layout";
import * as yaml from "js-yaml";
import { YAMLException } from "js-yaml";

defineOptions({
  name: "PodManager"
});

interface SearchForm {
  env: string;
  nodeName: string;
  namespaces: string[];
  keyword: string;
}

// 载入时算好的派生字段:排序用的创建时间戳、显示用的创建时间、排好序的容器,
// 不在比较函数 / 模板里每次重新 new Date、排序
interface PodRow extends PodItem {
  /** 表格的行 key:命名空间/名称 */
  podKey: string;
  creationTime: number;
  creationText: string;
  sortedContainers: PodContainerStatus[];
}

const searchStore = useSearchStoreHook();
const askAI = useAskAI();
// 没有权限的操作置灰(按「权限与审批」的配置,后端同样校验)
const { can } = usePermission();

const searchForm = reactive<SearchForm>({
  env: searchStore.env || "",
  nodeName: "",
  namespaces: searchStore.namespace ? [searchStore.namespace] : [],
  keyword: ""
});

const envOptions = ref<string[]>([]);
const nodeOptions = ref<string[]>([]);
const nsOptions = ref<string[]>([]);
const nsRefreshing = ref(false);
// 列表只整体替换、不改行里的字段:不做深层响应式(几千个 Pod 时过滤、排序都要逐个访问)
const tableData = shallowRef<PodRow[]>([]);
const batchDeleting = ref(false);
const loading = ref(false);
const appliedKeyword = ref("");
const lastFetchedEnv = ref<string | null>(null);
const lastFetchedNamespace = ref<string | null>(null);
// 每页最多 200 行:行多了表格渲染会卡住页面
const pageSizeOptions = [50, 100, 200];
const pageSize = ref<number>(pageSizeOptions[0]);
const currentPage = ref(1);
const resetPagination = () => {
  currentPage.value = 1;
};
const createDialogVisible = ref(false);
const createSaveLoading = ref(false);
const createYamlEditorRef = ref<HTMLElement | null>(null);
let createYamlEditor: Monaco.editor.IStandaloneCodeEditor | null = null;
const { loading: createYamlEditorLoading, load: loadCreateYamlEditorMonaco } =
  useMonacoLoader();
const createUpdateMethodDialogVisible = ref(false);
const selectedCreateUpdateMethod = ref<"create" | "apply" | "replace">(
  "create"
);

// 编辑对话框相关
const editDialogVisible = ref(false);
const editSaveLoading = ref(false);
const editYamlEditorRef = ref<HTMLElement | null>(null);
let editYamlEditor: Monaco.editor.IStandaloneCodeEditor | null = null;
const { loading: editYamlEditorLoading, load: loadEditYamlEditorMonaco } =
  useMonacoLoader();
const editUpdateMethodDialogVisible = ref(false);
const selectedEditUpdateMethod = ref<"apply" | "replace">("apply");
const currentEditPod = ref<{
  env: string;
  namespace: string;
  name: string;
} | null>(null);

// 日志查看：统一使用 PodLogViewer 组件
const logViewerRef = ref<InstanceType<typeof PodLogViewer> | null>(null);
// 获取运行配置弹窗(按 Pod 取)
const runtimeConfigRef = ref<InstanceType<typeof RuntimeConfigDialog> | null>(
  null
);

const resultDialogVisible = ref(false);
const resultMessage = ref("");
const currentOperation = ref("");

const filteredTableData = computed(() => {
  const keyword = appliedKeyword.value.trim().toLowerCase();
  if (!keyword) {
    return tableData.value;
  }
  return tableData.value.filter(item => {
    const includesKeyword = (value?: string | null) =>
      value ? value.toLowerCase().includes(keyword) : false;

    if (
      includesKeyword(item.name) ||
      includesKeyword(item.namespace) ||
      includesKeyword(item.controlled_by) ||
      includesKeyword(item.status) ||
      includesKeyword(item.node_name) ||
      includesKeyword(item.pod_ip)
    ) {
      return true;
    }

    return item.containers?.some(
      container =>
        includesKeyword(container.name) ||
        includesKeyword(container.state) ||
        includesKeyword(container.reason) ||
        includesKeyword(container.message)
    );
  });
});

const handleViewEvents = (pod: PodItem) => {
  if (!searchForm.env) {
    ElMessage.warning("请先选择K8S环境");
    return;
  }
  const endDate = dayjs();
  const startDate = endDate.subtract(7, "day");
  const params = new URLSearchParams({
    start_time: startDate.format("YYYY-MM-DD"),
    end_time: endDate.format("YYYY-MM-DD"),
    k8s: searchForm.env,
    limit: "50",
    namespace: pod.namespace,
    kind: "Pod",
    name: pod.name
  });
  window.open(`/#/alarm/events?${params.toString()}`, "_blank");
};

const handleViewAlarmDetail = (pod: PodItem) => {
  if (!searchForm.env) {
    ElMessage.warning("请先选择K8S环境");
    return;
  }
  const params = new URLSearchParams({
    timeRange: "7",
    env: searchForm.env,
    status: "firing",
    namespace: pod.namespace,
    pod: pod.name
  });
  window.open(`/#/alarm/detail?${params.toString()}`, "_blank");
};

const formatCreationTime = (timestamp: string | null) => {
  if (!timestamp) return "-";
  try {
    const date = new Date(timestamp);
    if (Number.isNaN(date.getTime())) return timestamp;

    const formatPart = (value: number) => value.toString().padStart(2, "0");
    const year = formatPart(date.getFullYear() % 100);
    const month = formatPart(date.getMonth() + 1);
    const day = formatPart(date.getDate());
    const hours = formatPart(date.getHours());
    const minutes = formatPart(date.getMinutes());

    return `${year}/${month}/${day} ${hours}:${minutes}`;
  } catch (error) {
    return timestamp;
  }
};

const formatCpu = (value: number | null) => {
  if (value === null || value === undefined) {
    return "-";
  }
  const num = Number(value);
  return Number.isFinite(num) ? num.toFixed(3) : "-";
};

const formatMemory = (value: number | null) => {
  if (value === null || value === undefined) {
    return "-";
  }
  const num = Number(value);
  if (!Number.isFinite(num)) return "-";
  if (Number.isInteger(num)) return String(num);
  return Math.round(num).toString();
};

const getContainerEmoji = (container: PodContainerStatus) => {
  if (container.state === "Running" && container.ready) {
    return "🟢";
  }
  if (container.state === "Terminated") {
    return "⚫";
  }
  return "🟠";
};

const formatContainerInfo = (container: PodContainerStatus) => {
  try {
    return JSON.stringify(container, null, 2);
  } catch (error) {
    return String(container);
  }
};

const getSortedContainers = (containers: PodContainerStatus[] = []) => {
  return [...containers].sort((a, b) => {
    const aInit = a?.is_init ? 1 : 0;
    const bInit = b?.is_init ? 1 : 0;
    if (aInit !== bInit) {
      return aInit - bInit;
    }
    return (a?.name || "").localeCompare(b?.name || "");
  });
};

const toPodRow = (pod: PodItem): PodRow =>
  Object.assign(pod, {
    podKey: `${pod.namespace}/${pod.name}`,
    creationTime: pod.creation_timestamp
      ? new Date(pod.creation_timestamp).getTime()
      : 0,
    creationText: formatCreationTime(pod.creation_timestamp),
    sortedContainers: getSortedContainers(pod.containers ?? [])
  });

const getContainerCount = (containers: PodContainerStatus[] | undefined) => {
  return containers ? containers.length : 0;
};

const sortByCpu = (a: PodItem, b: PodItem) => {
  const cpuA = a.current_cpu_cores ?? 0;
  const cpuB = b.current_cpu_cores ?? 0;
  return cpuA - cpuB;
};

const sortByMemory = (a: PodItem, b: PodItem) => {
  const memA = a.current_memory_mb ?? 0;
  const memB = b.current_memory_mb ?? 0;
  return memA - memB;
};

const sortByRestart = (a: PodItem, b: PodItem) => {
  const restartA = a.restart_count ?? 0;
  const restartB = b.restart_count ?? 0;
  return restartA - restartB;
};

const sortByContainerCount = (a: PodItem, b: PodItem) => {
  return getContainerCount(a.containers) - getContainerCount(b.containers);
};

const sortByCreation = (a: PodRow, b: PodRow) =>
  a.creationTime - b.creationTime;

type SortOrder = "ascending" | "descending" | null;

const DEFAULT_SORT_FIELD = "creation_timestamp";
const DEFAULT_SORT_ORDER: Exclude<SortOrder, null> = "descending";

const sortField = ref<string>(DEFAULT_SORT_FIELD);
const sortOrder = ref<SortOrder>(DEFAULT_SORT_ORDER);

const columnComparators: Record<string, (a: PodRow, b: PodRow) => number> = {
  current_cpu_cores: sortByCpu,
  current_memory_mb: sortByMemory,
  restart_count: sortByRestart,
  containers: sortByContainerCount,
  creation_timestamp: sortByCreation
};

const defaultComparator = (aValue: unknown, bValue: unknown) => {
  if (aValue === bValue) return 0;
  if (aValue === undefined || aValue === null) return -1;
  if (bValue === undefined || bValue === null) return 1;

  if (typeof aValue === "number" && typeof bValue === "number") {
    return aValue - bValue;
  }

  const numA = Number(aValue);
  const numB = Number(bValue);
  if (!Number.isNaN(numA) && !Number.isNaN(numB)) {
    return numA - numB;
  }

  return String(aValue).localeCompare(String(bValue));
};

const sortedTableData = computed(() => {
  const data = [...filteredTableData.value];
  if (!sortField.value || !sortOrder.value) {
    return data;
  }

  const comparator = columnComparators[sortField.value]
    ? columnComparators[sortField.value]
    : (a: PodRow, b: PodRow) =>
        defaultComparator(
          (a as unknown as Record<string, unknown>)[sortField.value],
          (b as unknown as Record<string, unknown>)[sortField.value]
        );

  const direction = sortOrder.value === "ascending" ? 1 : -1;
  return data.sort((a, b) => comparator(a, b) * direction);
});

const paginatedTableData = computed(() => {
  const start = (currentPage.value - 1) * pageSize.value;
  const end = start + pageSize.value;
  return sortedTableData.value.slice(start, end);
});

// ---------------------------------------------------------------- 勾选
// 只在当前页内有效:翻页、换每页条数、重新查询时清空(同原来的 el-table)
const selectedKeys = shallowRef<Set<string>>(new Set());
const selectedPods = computed(() =>
  paginatedTableData.value.filter(row => selectedKeys.value.has(row.podKey))
);
const allSelected = computed(
  () =>
    paginatedTableData.value.length > 0 &&
    selectedPods.value.length === paginatedTableData.value.length
);
const partSelected = computed(
  () => selectedPods.value.length > 0 && !allSelected.value
);

const clearTableSelection = () => {
  if (selectedKeys.value.size) selectedKeys.value = new Set();
};

const toggleRow = (row: PodRow, checked: CheckboxValueType) => {
  const next = new Set(selectedKeys.value);
  if (checked) next.add(row.podKey);
  else next.delete(row.podKey);
  selectedKeys.value = next;
};

const toggleAll = (checked: CheckboxValueType) => {
  selectedKeys.value = checked
    ? new Set(paginatedTableData.value.map(row => row.podKey))
    : new Set();
};

// ---------------------------------------------------------------- 虚拟表格的列和宽高
// 虚拟滚动按固定行高算位置:单元格内容都排成一行,列宽给创建时间、三个操作按钮留够
const ROW_HEIGHT = 42;
// 没有数据时提示文字那一栏的高度(同 el-table 的空状态)
const EMPTY_HEIGHT = 60;
// 横向滚动条的高度(table-v2 的 hScrollbarSize 默认值),要横向滚动时给它留出来
const H_SCROLLBAR_SIZE = 6;
// 表格下沿到窗口底部留的高度:分页(32)+ 分页上边距(12)+ 卡片下内边距(20)+ 页面底部留白
const TABLE_BOTTOM_GAP = 80;
// 窗口很矮时表格至少这么高
const MIN_TABLE_HEIGHT = 300;

const NORMAL_STATUS = new Set(["Pending", "Running", "Succeeded"]);

// 1600 宽的屏幕上各列刚好排下(不用横向滚动);屏幕更宽时多出来的宽度大部分给 Pod 名称
const POD_COLUMNS: (PodColumnSpec & {
  title: string;
  align?: "left" | "center";
  sortable?: boolean;
})[] = [
  { key: "selection", title: "", width: 48 },
  {
    key: "namespace",
    title: "命名空间",
    minWidth: 100,
    grow: 1,
    sortable: true
  },
  { key: "name", title: "Pod名称", minWidth: 180, grow: 3, sortable: true },
  { key: "status", title: "状态", width: 100, sortable: true },
  { key: "pod_ip", title: "Pod IP", minWidth: 100, grow: 1, sortable: true },
  { key: "restart_count", title: "重启", width: 80, sortable: true },
  {
    key: "containers",
    title: "容器状态",
    width: 110,
    align: "left",
    sortable: true
  },
  { key: "current_cpu_cores", title: "CPU(核)", width: 100, sortable: true },
  { key: "current_memory_mb", title: "内存(MB)", width: 100, sortable: true },
  { key: "node_name", title: "节点IP", minWidth: 100, grow: 1, sortable: true },
  {
    key: "controlled_by",
    title: "控制器",
    minWidth: 100,
    grow: 1,
    sortable: true
  },
  { key: "creation_timestamp", title: "创建时间", width: 125, sortable: true },
  { key: "operation", title: "操作", width: 184 }
];

const tableWrapRef = ref<HTMLElement>();
const tableV2Ref = ref<{ scrollToTop: (scrollTop: number) => void }>();
const tableWidth = ref(0);
const viewportHeight = ref(window.innerHeight);
const tableTop = ref(0);

// keep-alive 停用时页面是 display: none,量到的宽度是 0:不更新,回来时宽度没变就不用重排
useResizeObserver(tableWrapRef, entries => {
  const width = Math.floor(entries[0].contentRect.width);
  if (width > 0) tableWidth.value = width;
});

/** 表格顶部在页面里的位置(按页面没有滚动时算),用来算表格最多能多高 */
const measureTableTop = () => {
  const el = tableWrapRef.value;
  if (!el?.offsetParent) return;
  const scroller = el.closest(".el-scrollbar__wrap");
  tableTop.value = Math.round(
    el.getBoundingClientRect().top + (scroller?.scrollTop ?? 0)
  );
};

useEventListener(window, "resize", () => {
  viewportHeight.value = window.innerHeight;
  measureTableTop();
});
onMounted(() => nextTick(measureTableTop));

const columnLayout = computed(() =>
  layoutColumns(POD_COLUMNS, tableWidth.value)
);

const tableColumns = computed(() => {
  const { widths, overflow } = columnLayout.value;
  return POD_COLUMNS.map(column => ({
    key: column.key,
    title: column.title,
    width: widths[column.key],
    align: column.align ?? "center",
    sortable: column.sortable,
    // 要横向滚动时把操作列固定在右边
    fixed:
      overflow && column.key === "operation" ? TableV2FixedDir.RIGHT : undefined
  }));
});

// 行少时按内容的高度;行多时最高到窗口底部,在表格里滚动
const tableHeight = computed(() => {
  const rows = paginatedTableData.value.length;
  const content =
    ROW_HEIGHT +
    (rows ? rows * ROW_HEIGHT : EMPTY_HEIGHT) +
    (columnLayout.value.overflow ? H_SCROLLBAR_SIZE : 0);
  const max = Math.max(
    MIN_TABLE_HEIGHT,
    viewportHeight.value - tableTop.value - TABLE_BOTTOM_GAP
  );
  return Math.min(content, max);
});

// 斑马纹;最后一行去掉下边框(和表格外框重叠)
const rowClass = ({ rowIndex }: { rowIndex: number }) => {
  const striped = rowIndex % 2 ? "is-striped" : "";
  return rowIndex === paginatedTableData.value.length - 1
    ? `${striped} is-last`
    : striped;
};

// 换页、换每页条数、排序、过滤后回到表格顶部(重新查询、刷新时停在原处)
watch([currentPage, pageSize, sortField, sortOrder, appliedKeyword], () => {
  tableV2Ref.value?.scrollToTop(0);
});

// ---------------------------------------------------------------- 表格里共用的提示框
// 原来每个异常状态、每个容器、每个可能被截断的单元格各挂一个 el-tooltip;
// 改成表格上的一个事件委托:鼠标移到带 data-tip 的元素上时,把这一个提示框指过去
type TipKind = "text" | "status" | "container";
const tipTarget = shallowRef<HTMLElement>();
const tip = reactive({
  visible: false,
  kind: "text" as TipKind,
  text: "",
  row: null as PodRow | null
});
let tipHideTimer: ReturnType<typeof setTimeout> | undefined;

const showTip = (
  el: HTMLElement,
  kind: TipKind,
  text: string,
  row: PodRow | null = null
) => {
  clearTimeout(tipHideTimer);
  tip.kind = kind;
  tip.text = text;
  tip.row = row;
  tipTarget.value = el;
  tip.visible = true;
};

const hideTipNow = () => {
  clearTimeout(tipHideTimer);
  if (tip.visible) tip.visible = false;
};

/** 稍等再收起:鼠标从单元格移到提示框上时不收(可以选中里面的文字) */
const hideTip = () => {
  clearTimeout(tipHideTimer);
  if (tip.visible) tipHideTimer = setTimeout(hideTipNow, 100);
};

const keepTip = () => clearTimeout(tipHideTimer);

// ---------------------------------------------------------------- 「操作」下拉菜单(全表共用一个)
// 每行一个 el-dropdown 时,滚动表格要不停地创建、销毁这些组件,掉帧明显;改成一个 virtual-triggering
// 的 el-dropdown:鼠标移到(或点)哪一行的「操作」上,就指到那个按钮打开
const rowMenuRef = ref<{ handleOpen: () => void; handleClose: () => void }>();
const rowMenuTarget = shallowRef<HTMLElement>();
const rowMenuRow = shallowRef<PodRow | null>(null);
const rowMenuVisible = ref(false);

/**
 * 把菜单指到这个「操作」按钮上打开(和原来一样等 show-timeout 才出来)。
 * 指过去之后 el-dropdown 会在按钮上挂 mouseenter / mouseleave,之后的移入移出它自己处理
 */
const openRowMenu = (el: HTMLElement) => {
  if (el !== rowMenuTarget.value) {
    rowMenuRow.value = paginatedTableData.value[Number(el.dataset.row)] ?? null;
    rowMenuTarget.value = el;
  }
  nextTick(() => rowMenuRef.value?.handleOpen());
};

const onRowMenuClick = (event: MouseEvent) => {
  openRowMenu(event.currentTarget as HTMLElement);
};

const closeRowMenu = () => {
  if (rowMenuVisible.value) rowMenuRef.value?.handleClose();
};

const runRowAction = (command: string | number | object) => {
  const row = rowMenuRow.value;
  if (!row) return;
  const env = searchForm.env;
  const deployment = deploymentOfPod(row.name, row.controlled_by);
  switch (command) {
    case "ai":
      askAI(podQuestion(env, row.namespace, row.name, deployment));
      break;
    case "shell":
      openPodShell({ env, namespace: row.namespace, pod: row.name });
      break;
    case "edit":
      handleEditPod(env, row.namespace, row.name);
      break;
    case "logs":
      handleViewLogs(env, row.namespace, row.name, deployment, row.containers);
      break;
    case "isolate":
      handleModifyPod(
        env,
        row.namespace,
        row.name,
        deployment,
        row.controlled_by
      );
      break;
    case "delete":
      handleDeletePod(env, row.namespace, row.name);
      break;
    case "dump":
      handleAutoDump(env, row.namespace, row.name);
      break;
    case "jstack":
      handleAutoJstack(env, row.namespace, row.name);
      break;
    case "jfr":
      handleAutoJfr(env, row.namespace, row.name);
      break;
    case "jvm":
      handleAutoJvmMem(env, row.namespace, row.name);
      break;
    case "config":
      runtimeConfigRef.value?.open({
        env,
        namespace: row.namespace,
        pod: row.name,
        containers: row.containers
      });
      break;
  }
};

// 滚动时行会被回收重建:提示框、菜单都收起来
const onTableScroll = () => {
  hideTipNow();
  closeRowMenu();
};

const onTableMouseOver = (event: MouseEvent) => {
  const menuEl = (event.target as Element | null)?.closest<HTMLElement>(
    "[data-menu]"
  );
  if (menuEl && menuEl !== rowMenuTarget.value) openRowMenu(menuEl);
  const el = (event.target as Element | null)?.closest<HTMLElement>(
    "[data-tip]"
  );
  if (!el) {
    hideTip();
    return;
  }
  if (el === tipTarget.value && tip.visible) {
    keepTip();
    return;
  }
  const row = paginatedTableData.value[Number(el.dataset.row)] ?? null;
  if (el.dataset.tip === "status") {
    showTip(el, "status", "", row);
  } else if (el.dataset.tip === "container") {
    const container = row?.sortedContainers[Number(el.dataset.index)];
    if (container) showTip(el, "container", formatContainerInfo(container));
    else hideTip();
  } else if (el.scrollWidth > el.clientWidth) {
    // 同原来的 show-overflow-tooltip:内容被截断时才提示
    showTip(el, "text", el.textContent?.trim() ?? "");
  } else {
    hideTip();
  }
};

// 换了数据:不在当前页的行不再算勾选(原来的 el-table 换数据时也会去掉),提示框收起
watch(paginatedTableData, rows => {
  hideTipNow();
  closeRowMenu();
  if (!selectedKeys.value.size) return;
  const keys = new Set(rows.map(row => row.podKey));
  const kept = [...selectedKeys.value].filter(key => keys.has(key));
  if (kept.length !== selectedKeys.value.size)
    selectedKeys.value = new Set(kept);
});

watch(pageSize, () => {
  resetPagination();
  clearTableSelection();
});

watch(
  () => filteredTableData.value.length,
  total => {
    const maxPage = total > 0 ? Math.ceil(total / pageSize.value) : 1;
    if (currentPage.value > maxPage) {
      currentPage.value = maxPage;
    }
  }
);

const handlePageSizeChange = (value: number) => {
  pageSize.value = value;
};

const handlePageChange = (value: number) => {
  currentPage.value = value;
  clearTableSelection();
};

const handleSortChange = ({
  prop,
  order
}: {
  prop?: string;
  order: SortOrder;
}) => {
  sortOrder.value = order;
  sortField.value = order ? prop || "" : "";
  resetPagination();
};

const clearSortState = () => {
  sortField.value = DEFAULT_SORT_FIELD;
  sortOrder.value = DEFAULT_SORT_ORDER;
};

// 表头的排序标记(箭头由表头插槽自己画,和原来 el-table 的上下双箭头一样)
const tableSortBy = computed(() => ({
  key: sortOrder.value ? sortField.value : "",
  order:
    sortOrder.value === "ascending"
      ? TableV2SortOrder.ASC
      : TableV2SortOrder.DESC
}));

/** 点表头:换一列从升序开始;同一列 升序 → 降序 → 不排序(同 el-table) */
const onColumnSort = ({ key }: { key: string | number | symbol }) => {
  const prop = String(key);
  let order: SortOrder = "ascending";
  if (sortField.value === prop) {
    if (sortOrder.value === "ascending") order = "descending";
    else if (sortOrder.value === "descending") order = null;
  }
  handleSortChange({ prop, order });
};

/** 点表头里的上 / 下箭头:按这个方向排,已经是这个方向时取消排序(同 el-table) */
const sortByCaret = (
  key: string | number | symbol,
  order: Exclude<SortOrder, null>
) => {
  const prop = String(key);
  handleSortChange({
    prop,
    order: sortField.value === prop && sortOrder.value === order ? null : order
  });
};

const getCpuClass = (value: number | null) => {
  if (value === null || value === undefined) return "";
  if (value >= 1.6) return "cpu-high";
  if (value >= 0.8) return "cpu-mid";
  return "cpu-low";
};

const getMemoryClass = (value: number | null) => {
  if (value === null || value === undefined) return "";
  if (value >= 2500) return "memory-high";
  if (value >= 1500) return "memory-mid";
  return "memory-low";
};

const getRestartClass = (value: number | null) => {
  if (!value) return "";
  return "restart-warning";
};

const deriveSchedulerDeploymentName = (
  podName: string,
  controlledBy: string | undefined | null
) => {
  if (!podName) return "";
  const segments = podName.split("-");
  const controllerType = controlledBy
    ? controlledBy.split("/")[0]?.toLowerCase()
    : "";

  if (controllerType === "replicaset") {
    return segments.length >= 3 ? segments.slice(0, -2).join("-") : podName;
  }

  return segments.length >= 2 ? segments.slice(0, -1).join("-") : podName;
};

const refreshPods = async (targetNamespace?: string) => {
  // 如果指定了目标命名空间，且当前是"全部命名空间"模式，则切换到目标命名空间
  if (targetNamespace && searchForm.namespaces.length === 0) {
    searchForm.namespaces = [targetNamespace];
    searchStore.setNamespace(targetNamespace);
  }
  lastFetchedEnv.value = null;
  lastFetchedNamespace.value = null;
  await fetchPods();
};

const showResultDialog = (message: string, operation: string = "") => {
  resultMessage.value = `<div style="white-space: pre-wrap; word-break: break-all;">${message}</div>`;
  currentOperation.value = operation;
  resultDialogVisible.value = true;
};

const handleCopyAndClose = () => {
  resultDialogVisible.value = false;
};

// 失败时显示服务端给的原因（例如控制端没有配置对象存储上传地址），没有原因才显示「操作失败」
const failText = (res: { message?: unknown }) =>
  typeof res.message === "string" && res.message.trim()
    ? res.message
    : "操作失败";

const handleModifyPod = async (
  env: string,
  namespace: string,
  pod: string,
  deployment: string,
  controlledBy?: string | null
) => {
  try {
    const derivedDeployment = deriveSchedulerDeploymentName(pod, controlledBy);
    const effectiveDeployment = derivedDeployment || deployment || "";

    const scalePodRef = ref(false);
    const addLabelRef = ref(false);
    const shouldShowAddLabel = ref(false);
    const scaleStrategyRef = ref("cpu");
    const schedulerRef = ref(false);
    const resourceTypeRef = ref("cpu");
    const nodeListRef = ref([]);
    const selectedNodesRef = ref([]);

    try {
      const labelResult = await showAddLabel(env, namespace);
      shouldShowAddLabel.value =
        labelResult.data && labelResult.data.length > 0;
      if (shouldShowAddLabel.value) {
        addLabelRef.value = true;
      }
    } catch (error) {
      console.error("检查固定节点均衡模式失败:", error);
      shouldShowAddLabel.value = false;
    }

    const fetchNodeResources = async (
      resourceType: string,
      namespace: string,
      deployment: string
    ) => {
      try {
        const result = await getNodeResourceRank(
          env,
          resourceType,
          namespace,
          deployment
        );
        if (result.success && result.data) {
          nodeListRef.value = result.data;
          selectedNodesRef.value = [];
          const nodeListContainer =
            document.getElementById("nodeListContainer");
          if (nodeListContainer) {
            nodeListContainer.style.display = "block";
            renderNodeList();
          }
        }
      } catch (error) {
        console.error("获取节点资源信息失败:", error);
        ElMessage.error("获取节点资源信息失败");
      }
    };

    const renderNodeList = () => {
      const nodeListContainer = document.getElementById("nodeListContainer");
      if (!nodeListContainer) return;

      nodeListContainer.innerHTML = "";

      nodeListRef.value.forEach((node: any) => {
        const nodeItem = document.createElement("div");
        nodeItem.style.cssText =
          "display: flex; align-items: center; margin-bottom: 8px; padding: 8px; border: 1px solid #e4e7ed; border-radius: 4px;";

        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.style.marginRight = "8px";
        checkbox.addEventListener("change", e => {
          const target = e.target as HTMLInputElement;
          if (target.checked) {
            if (!selectedNodesRef.value.includes(node.name)) {
              selectedNodesRef.value.push(node.name);
            }
          } else {
            const index = selectedNodesRef.value.indexOf(node.name);
            if (index > -1) {
              selectedNodesRef.value.splice(index, 1);
            }
          }
        });

        const label = document.createElement("span");
        const percentText =
          resourceTypeRef.value === "pod" ? node.percent : `${node.percent}%`;
        const cpodNumColor = node.cpod_num !== 0 ? "color: red;" : "";
        label.innerHTML = `${node.name} (<span style="color: blue;">${percentText}</span>，<span style="${cpodNumColor}">${node.cpod_num}Pod</span>)`;

        nodeItem.appendChild(checkbox);
        nodeItem.appendChild(label);
        nodeListContainer.appendChild(nodeItem);
      });
    };

    const schedulerContainer = h(
      "div",
      {
        id: "schedulerContainer",
        style:
          "display: none; margin-left: 24px; flex-direction: column; margin-bottom: 12px;"
      },
      [
        h(
          "div",
          { style: "margin-bottom: 8px; font-size: 14px; color: #606266;" },
          "资源类型:"
        ),
        h(
          "div",
          {
            style:
              "display: flex; gap: 12px; margin-bottom: 12px; flex-wrap: wrap;"
          },
          [
            h(
              "label",
              {
                style:
                  "display: flex; align-items: center; cursor: pointer; font-size: 12px;"
              },
              [
                h("input", {
                  type: "radio",
                  name: "resourceType",
                  value: "cpu",
                  style: "margin-right: 4px;",
                  onChange: () => {
                    resourceTypeRef.value = "cpu";
                    fetchNodeResources("cpu", namespace, effectiveDeployment);
                  }
                }),
                h("span", "当前CPU")
              ]
            ),
            h(
              "label",
              {
                style:
                  "display: flex; align-items: center; cursor: pointer; font-size: 12px;"
              },
              [
                h("input", {
                  type: "radio",
                  name: "resourceType",
                  value: "mem",
                  style: "margin-right: 4px;",
                  onChange: () => {
                    resourceTypeRef.value = "mem";
                    fetchNodeResources("mem", namespace, effectiveDeployment);
                  }
                }),
                h("span", "当前内存")
              ]
            ),
            h(
              "label",
              {
                style:
                  "display: flex; align-items: center; cursor: pointer; font-size: 12px;"
              },
              [
                h("input", {
                  type: "radio",
                  name: "resourceType",
                  value: "peak_cpu",
                  style: "margin-right: 4px;",
                  onChange: () => {
                    resourceTypeRef.value = "peak_cpu";
                    fetchNodeResources(
                      "peak_cpu",
                      namespace,
                      effectiveDeployment
                    );
                  }
                }),
                h("span", "峰值CPU")
              ]
            ),
            h(
              "label",
              {
                style:
                  "display: flex; align-items: center; cursor: pointer; font-size: 12px;"
              },
              [
                h("input", {
                  type: "radio",
                  name: "resourceType",
                  value: "peak_mem",
                  style: "margin-right: 4px;",
                  onChange: () => {
                    resourceTypeRef.value = "peak_mem";
                    fetchNodeResources(
                      "peak_mem",
                      namespace,
                      effectiveDeployment
                    );
                  }
                }),
                h("span", "峰值内存")
              ]
            ),
            h(
              "label",
              {
                style:
                  "display: flex; align-items: center; cursor: pointer; font-size: 12px;"
              },
              [
                h("input", {
                  type: "radio",
                  name: "resourceType",
                  value: "pod",
                  style: "margin-right: 4px;",
                  onChange: () => {
                    resourceTypeRef.value = "pod";
                    fetchNodeResources("pod", namespace, effectiveDeployment);
                  }
                }),
                h("span", "Pod数")
              ]
            )
          ]
        ),
        h("div", {
          id: "nodeListContainer",
          style:
            "display: none; max-height: 200px; overflow-y: auto; border: 1px solid #e4e7ed; border-radius: 4px; padding: 8px;"
        })
      ]
    );

    const addLabelContainer = h(
      "div",
      {
        id: "addLabelContainer",
        style: "display: none; margin-left: 24px; flex-direction: column;"
      },
      [
        h(
          "div",
          { style: "margin-bottom: 8px; display: flex; align-items: center;" },
          [
            h("input", {
              type: "checkbox",
              id: "addLabelCheckbox",
              checked: true,
              style: "margin-right: 8px;",
              onChange: (e: Event) => {
                addLabelRef.value = (e.target as HTMLInputElement).checked;
                const strategyContainer =
                  document.getElementById("strategyContainer");
                if (strategyContainer) {
                  strategyContainer.style.display = addLabelRef.value
                    ? "block"
                    : "none";
                }
              }
            }),
            h(
              "label",
              { for: "addLabelCheckbox", style: "color: #f56c6c;" },
              "已开启固定节点均衡模式"
            )
          ]
        ),
        h(
          "div",
          {
            id: "strategyContainer",
            style: "margin-left: 0px; margin-top: 8px; display: block;"
          },
          [
            h(
              "div",
              { style: "margin-bottom: 4px; font-size: 14px; color: #606266;" },
              "扩缩容策略:"
            ),
            h("div", { style: "display: flex; gap: 16px;" }, [
              h(
                "label",
                {
                  style: "display: flex; align-items: center; cursor: pointer;"
                },
                [
                  h("input", {
                    type: "radio",
                    name: "scaleStrategy",
                    value: "cpu",
                    checked: true,
                    style: "margin-right: 4px;",
                    onChange: () => {
                      scaleStrategyRef.value = "cpu";
                    }
                  }),
                  h("span", "节点CPU")
                ]
              ),
              h(
                "label",
                {
                  style: "display: flex; align-items: center; cursor: pointer;"
                },
                [
                  h("input", {
                    type: "radio",
                    name: "scaleStrategy",
                    value: "mem",
                    style: "margin-right: 4px;",
                    onChange: () => {
                      scaleStrategyRef.value = "mem";
                    }
                  }),
                  h("span", "节点内存")
                ]
              )
            ])
          ]
        )
      ]
    );

    const messageElements = [
      h(
        "p",
        { style: "margin-bottom: 16px; margin-left: 24px;" },
        "确认要隔离该Pod吗？"
      ),
      h(
        "div",
        {
          style:
            "display: flex; align-items: center; margin-bottom: 12px; gap: 20px; margin-left: 24px;"
        },
        [
          h("div", { style: "display: flex; align-items: center;" }, [
            h("input", {
              type: "checkbox",
              id: "schedulerCheckbox",
              style: "margin-right: 8px;",
              onChange: (e: Event) => {
                schedulerRef.value = (e.target as HTMLInputElement).checked;
                resourceTypeRef.value = "";
                nodeListRef.value = [];
                selectedNodesRef.value = [];
                const radioButtons = document.querySelectorAll(
                  'input[name="resourceType"]'
                );
                radioButtons.forEach((radio: any) => {
                  radio.checked = false;
                });
                const nodeListContainer =
                  document.getElementById("nodeListContainer");
                if (nodeListContainer) {
                  nodeListContainer.style.display = "none";
                }
                const container = document.getElementById("schedulerContainer");
                if (container) {
                  container.style.display = schedulerRef.value
                    ? "flex"
                    : "none";
                }
              }
            }),
            h("label", { for: "schedulerCheckbox" }, "调度到指定节点")
          ])
        ]
      ),
      schedulerContainer,
      addLabelContainer
    ];

    await ElMessageBox({
      title: "提示",
      message: h("div", messageElements),
      confirmButtonText: "确定",
      cancelButtonText: "取消",
      showCancelButton: true,
      customStyle: {
        width: "600px"
      }
    });

    const params: any = {
      env: env,
      ns: namespace,
      pod_name: pod
    };

    if (schedulerRef.value) {
      params.scheduler = true;
    }

    if (scalePodRef.value) {
      params.scale_pod = true;
      if (shouldShowAddLabel.value && addLabelRef.value) {
        params.add_label = true;
        params.type = scaleStrategyRef.value;
      }
    }

    const bodyData: any = {};
    if (schedulerRef.value && selectedNodesRef.value.length > 0) {
      bodyData.node_scheduler = selectedNodesRef.value;
    }

    const res = await modifyPod(params, bodyData);
    if (res.success) {
      ElMessage.success("操作成功");
      showResultDialog(res.message, "modify");
      await refreshPods(namespace);
    } else {
      ElMessage.error(failText(res));
    }
  } catch (error) {
    console.error(error);
  }
};

const handleBatchDelete = async () => {
  if (!searchForm.env) {
    ElMessage.warning("请选择K8S环境");
    return;
  }

  if (!selectedPods.value.length) {
    ElMessage.warning("请先选择需要删除的Pod");
    return;
  }

  const podsToDelete = selectedPods.value.map(item => ({
    pod_name: item.name,
    ns: item.namespace
  }));

  try {
    await ElMessageBox.confirm(
      `确认要删除选中的 ${podsToDelete.length} 个Pod吗？`,
      "提示",
      {
        confirmButtonText: "确定",
        cancelButtonText: "取消",
        type: "warning"
      }
    );
  } catch {
    return;
  }

  batchDeleting.value = true;
  try {
    const payload: DeletePodsPayload = {
      pods: podsToDelete
    };
    const res = await deletePodsBatch(searchForm.env, payload);
    if (res.success) {
      ElMessage.success(res.message || "批量删除Pod成功");
      // 取第一个被删除Pod的命名空间作为目标命名空间
      const targetNs = podsToDelete.length > 0 ? podsToDelete[0].ns : undefined;
      clearTableSelection();
      await refreshPods(targetNs);
    } else {
      ElMessage.error(res.message || "批量删除Pod失败");
    }
  } catch (error) {
    console.error("批量删除Pod失败:", error);
    ElMessage.error("批量删除Pod失败");
  } finally {
    batchDeleting.value = false;
  }
};

const handleDeletePod = async (env: string, namespace: string, pod: string) => {
  try {
    await ElMessageBox.confirm("确认要删除该Pod吗？", "提示", {
      confirmButtonText: "确定",
      cancelButtonText: "取消",
      type: "warning"
    });
    const res = await deletePod({
      env: env,
      ns: namespace,
      pod_name: pod
    });
    if (res.success) {
      ElMessage.success("操作成功");
      await refreshPods(namespace);
    } else {
      ElMessage.error(failText(res));
    }
  } catch (error) {
    console.error(error);
  }
};

const handleAutoDump = async (env: string, namespace: string, pod: string) => {
  try {
    await ElMessageBox.confirm("确认要对该Pod执行Dump吗？", "提示", {
      confirmButtonText: "确定",
      cancelButtonText: "取消",
      type: "warning"
    });
    const res = await autoDump({
      env: env,
      ns: namespace,
      pod_name: pod
    });
    if (res.success) {
      showResultDialog(res.message, "dump");
      ElMessage.success("操作成功");
    } else {
      ElMessage.error(failText(res));
    }
  } catch (error) {
    console.error(error);
  }
};

const handleAutoJstack = async (
  env: string,
  namespace: string,
  pod: string
) => {
  try {
    await ElMessageBox.confirm("确认要对该Pod执行Jstack吗？", "提示", {
      confirmButtonText: "确定",
      cancelButtonText: "取消",
      type: "warning"
    });
    const res = await autoJstack({
      env: env,
      ns: namespace,
      pod_name: pod
    });
    if (res.success) {
      showResultDialog(res.message, "jstack");
      ElMessage.success("操作成功");
    } else {
      ElMessage.error(failText(res));
    }
  } catch (error) {
    console.error(error);
  }
};

const handleAutoJfr = async (env: string, namespace: string, pod: string) => {
  try {
    await ElMessageBox.confirm("确认要对该Pod执行JFR吗？", "提示", {
      confirmButtonText: "确定",
      cancelButtonText: "取消",
      type: "warning"
    });
    const res = await autoJfr({
      env: env,
      ns: namespace,
      pod_name: pod
    });
    if (res.success) {
      showResultDialog(res.message, "jfr");
      ElMessage.success("操作成功");
    } else {
      ElMessage.error(failText(res));
    }
  } catch (error) {
    console.error(error);
  }
};

const handleAutoJvmMem = async (
  env: string,
  namespace: string,
  pod: string
) => {
  try {
    await ElMessageBox.confirm("确认要对该Pod执行JVM吗？", "提示", {
      confirmButtonText: "确定",
      cancelButtonText: "取消",
      type: "warning"
    });
    const res = await autoJvmMem({
      env: env,
      ns: namespace,
      pod_name: pod
    });
    if (res.success) {
      showResultDialog(res.message, "jvm");
      ElMessage.success("操作成功");
    } else {
      ElMessage.error(failText(res));
    }
  } catch (error) {
    console.error(error);
  }
};

const handleViewLogs = (
  env: string,
  namespace: string,
  pod: string,
  deployment: string,
  containers?: PodContainerStatus[]
) => {
  logViewerRef.value?.openForPod({
    env,
    namespace,
    deployment,
    pod,
    containers
  });
};

const getStatusTagType = (status: string) => {
  const normalized = status?.toLowerCase();
  if (normalized === "running" || normalized === "succeeded") return "success";
  if (normalized === "pending" || normalized === "unknown") return "warning";
  return "danger";
};

const initCreateYamlEditor = async (): Promise<boolean> => {
  const el = createYamlEditorRef.value;
  if (!el) return false;
  const monaco = await loadCreateYamlEditorMonaco();
  // 等待下载期间弹窗已关闭,或容器已换成新的(关了又开):不再创建
  if (
    !monaco ||
    !createDialogVisible.value ||
    createYamlEditorRef.value !== el
  ) {
    return false;
  }
  if (createYamlEditor) {
    createYamlEditor.dispose();
  }
  createYamlEditor = monaco.editor.create(el, {
    value: "",
    language: "yaml",
    theme: "vs-dark",
    automaticLayout: true,
    minimap: { enabled: false },
    scrollBeyondLastLine: false,
    wordWrap: "on",
    fontSize: 14,
    lineNumbers: "on",
    folding: true,
    selectOnLineNumbers: true,
    roundedSelection: false,
    readOnly: false,
    cursorStyle: "line"
  });
  return true;
};

const handleCreate = async () => {
  if (!searchForm.env) {
    ElMessage.warning("请选择K8S环境");
    return;
  }
  createSaveLoading.value = false;
  createUpdateMethodDialogVisible.value = false;
  selectedCreateUpdateMethod.value = "create";
  createDialogVisible.value = true;
  await nextTick();
  if (!(await initCreateYamlEditor())) return;
  if (createYamlEditor) {
    createYamlEditor.setValue("");
  }
};

const handleCreateSave = async () => {
  if (!createYamlEditor) {
    ElMessage.error("编辑器未初始化");
    return;
  }

  const yamlContent = createYamlEditor.getValue();
  if (!yamlContent.trim()) {
    ElMessage.error("YAML内容不能为空");
    return;
  }

  try {
    yaml.load(yamlContent);
    selectedCreateUpdateMethod.value = "create";
    createUpdateMethodDialogVisible.value = true;
  } catch (error) {
    console.error("YAML格式验证失败:", error);
    if (error instanceof YAMLException) {
      ElMessage.error(`YAML格式错误: ${error.message}`);
    } else {
      ElMessage.error("YAML格式验证失败");
    }
  }
};

const confirmCreateUpdate = async () => {
  if (!createYamlEditor) {
    ElMessage.error("编辑器未初始化");
    return;
  }
  if (!searchForm.env) {
    ElMessage.warning("请选择K8S环境");
    return;
  }

  const yamlContent = createYamlEditor.getValue();

  try {
    createSaveLoading.value = true;
    const res = await updateServiceContent(
      searchForm.env,
      selectedCreateUpdateMethod.value,
      yamlContent
    );

    if (res.success) {
      ElMessage.success(`Pod ${selectedCreateUpdateMethod.value} 提交成功`);
      createUpdateMethodDialogVisible.value = false;
      createDialogVisible.value = false;
      await fetchPods();
    } else {
      ElMessage.error(
        res.message || `Pod ${selectedCreateUpdateMethod.value} 提交失败`
      );
    }
  } catch (error) {
    console.error("提交Pod失败:", error);
    ElMessage.error("提交Pod失败");
  } finally {
    createSaveLoading.value = false;
  }
};

// 初始化编辑YAML编辑器
const initEditYamlEditor = async (): Promise<boolean> => {
  const el = editYamlEditorRef.value;
  if (!el) return false;
  const monaco = await loadEditYamlEditorMonaco();
  // 等待下载期间弹窗已关闭,或容器已换成新的(关了又开):不再创建
  if (!monaco || !editDialogVisible.value || editYamlEditorRef.value !== el) {
    return false;
  }
  if (editYamlEditor) {
    editYamlEditor.dispose();
  }
  editYamlEditor = monaco.editor.create(el, {
    value: "",
    language: "yaml",
    theme: "vs-dark",
    automaticLayout: true,
    minimap: { enabled: false },
    scrollBeyondLastLine: false,
    wordWrap: "on",
    fontSize: 14,
    lineNumbers: "on",
    folding: true,
    selectOnLineNumbers: true,
    roundedSelection: false,
    readOnly: false,
    cursorStyle: "line"
  });
  return true;
};

// 处理编辑Pod
const handleEditPod = async (env: string, namespace: string, name: string) => {
  if (!env || !namespace || !name) {
    ElMessage.error("缺少编辑Pod所需信息");
    return;
  }
  currentEditPod.value = { env, namespace, name };
  editDialogVisible.value = true;

  await nextTick();
  // 编辑器没建出来(等待 Monaco 期间弹窗关了、又点了一次)就不再取内容
  if (!(await initEditYamlEditor())) return;

  try {
    const res = await getServiceContent(env, namespace, name, "pod");
    if (res.success && res.data) {
      if (editYamlEditor) {
        editYamlEditor.setValue(res.data);
      }
    }
  } catch (error) {
    console.error("获取Pod内容失败:", error);
    ElMessage.error("获取Pod内容失败");
  }
};

// 处理编辑保存 - 显示更新方式选择弹框
const handleEditSave = async () => {
  if (!editYamlEditor || !currentEditPod.value) {
    ElMessage.error("编辑器未初始化或未选择Pod");
    return;
  }

  const yamlContent = editYamlEditor.getValue();
  if (!yamlContent.trim()) {
    ElMessage.error("YAML内容不能为空");
    return;
  }

  try {
    yaml.load(yamlContent);
    selectedEditUpdateMethod.value = "apply";
    editUpdateMethodDialogVisible.value = true;
  } catch (error) {
    console.error("YAML格式验证失败:", error);
    if (error instanceof YAMLException) {
      ElMessage.error(`YAML格式错误: ${error.message}`);
    } else {
      ElMessage.error("YAML格式验证失败");
    }
  }
};

// 确认编辑更新
const confirmEditUpdate = async () => {
  if (!editYamlEditor || !currentEditPod.value) {
    ElMessage.error("编辑器未初始化或未选择Pod");
    return;
  }

  const yamlContent = editYamlEditor.getValue();

  try {
    editSaveLoading.value = true;
    const res = await updateServiceContent(
      currentEditPod.value.env,
      selectedEditUpdateMethod.value,
      yamlContent
    );

    if (res.success) {
      ElMessage.success(`Pod ${selectedEditUpdateMethod.value} 更新成功`);
      editUpdateMethodDialogVisible.value = false;
      editDialogVisible.value = false;
      await fetchPods();
    } else {
      ElMessage.error(
        res.message || `Pod ${selectedEditUpdateMethod.value} 更新失败`
      );
    }
  } catch (error) {
    console.error("更新Pod失败:", error);
    ElMessage.error("更新Pod失败");
  } finally {
    editSaveLoading.value = false;
  }
};

const handleEnvChange = async (value: string) => {
  searchForm.env = value;
  searchStore.setEnv(value || "");
  searchForm.nodeName = "";
  tableData.value = [];
  lastFetchedEnv.value = null;
  lastFetchedNamespace.value = null;
  resetPagination();
  clearSortState();
  clearTableSelection();
  await Promise.all([fetchNodeOptions(value), fetchNamespaceOptions(value)]);
};

const handleNodeChange = () => {
  tableData.value = [];
  resetPagination();
  clearSortState();
  clearTableSelection();
};

const handleNamespaceChange = (value: string[]) => {
  searchForm.namespaces = value || [];
  // 存储第一个选中的命名空间到 store（兼容其他页面）
  searchStore.setNamespace(value.length > 0 ? value[0] : "");
  tableData.value = [];
  lastFetchedNamespace.value = null;
  resetPagination();
  clearSortState();
  clearTableSelection();
};

const handleNamespaceRefresh = async () => {
  if (!searchForm.env || nsRefreshing.value) {
    return;
  }

  nsRefreshing.value = true;
  try {
    const refreshed = await fetchNamespaceOptions(searchForm.env, true);
    if (refreshed) {
      ElMessage.success("命名空间已刷新");
    }
  } catch (error) {
    console.error("刷新命名空间列表失败:", error);
  } finally {
    nsRefreshing.value = false;
  }
};

const handleQuery = async () => {
  appliedKeyword.value = searchForm.keyword.trim();
  resetPagination();
  const normalizedNamespaces = searchForm.namespaces.join(",");
  const shouldFetch =
    lastFetchedEnv.value !== searchForm.env ||
    lastFetchedNamespace.value !== normalizedNamespaces ||
    tableData.value.length === 0;

  if (shouldFetch) {
    await fetchPods();
  }
};

const handleRefresh = async () => {
  appliedKeyword.value = searchForm.keyword.trim();
  await fetchPods();
};

const fetchNodeOptions = async (env: string) => {
  if (!env) {
    nodeOptions.value = [];
    searchForm.nodeName = "";
    return;
  }
  try {
    const res = await getNodesList(env, true);
    nodeOptions.value = res.data || [];
  } catch (error) {
    console.error("获取节点列表失败:", error);
    nodeOptions.value = [];
  }
};

const fetchEnvOptions = async () => {
  try {
    const res = await getAgentNames();
    const options = res.data || [];
    envOptions.value = options;
    if (!options.length) {
      searchForm.env = "";
      searchStore.setEnv("");
      nodeOptions.value = [];
      nsOptions.value = [];
      searchForm.namespaces = [];
      searchStore.setNamespace("");
      return;
    }

    if (!options.includes(searchForm.env)) {
      searchForm.env = options[0];
      searchStore.setEnv(searchForm.env);
    }

    await Promise.all([
      fetchNodeOptions(searchForm.env),
      fetchNamespaceOptions(searchForm.env)
    ]);
  } catch (error) {
    console.error("获取K8S环境列表失败:", error);
    ElMessage.error("获取K8S环境列表失败");
  }
};

const fetchNamespaceOptions = async (
  env: string,
  flush = false
): Promise<boolean> => {
  if (!env) {
    nsOptions.value = [];
    searchForm.namespaces = [];
    searchStore.setNamespace("");
    return false;
  }
  try {
    const res = await getPromNamespace(env, flush);
    const options = res.data || [];
    nsOptions.value = options;

    if (!options.length) {
      searchForm.namespaces = [];
      searchStore.setNamespace("");
      return true;
    }

    // 过滤掉不存在的命名空间
    const validNamespaces = searchForm.namespaces.filter(ns =>
      options.includes(ns)
    );
    if (
      validNamespaces.length === 0 &&
      searchStore.namespace &&
      options.includes(searchStore.namespace)
    ) {
      searchForm.namespaces = [searchStore.namespace];
    } else {
      searchForm.namespaces = validNamespaces;
    }

    searchStore.setNamespace(
      searchForm.namespaces.length > 0 ? searchForm.namespaces[0] : ""
    );
    return true;
  } catch (error) {
    console.error("获取命名空间列表失败:", error);
    ElMessage.error("获取命名空间列表失败");
    nsOptions.value = [];
    searchForm.namespaces = [];
    searchStore.setNamespace("");
    return false;
  }
};

const fetchPods = async () => {
  if (!searchForm.env) {
    ElMessage.warning("请选择K8S环境");
    return;
  }
  loading.value = true;
  try {
    const res = await getPodList(
      searchForm.env,
      searchForm.namespaces.length > 0 ? searchForm.namespaces : undefined,
      searchForm.nodeName || undefined
    );
    tableData.value = (res.data || []).map(toPodRow);
    lastFetchedEnv.value = searchForm.env;
    lastFetchedNamespace.value = searchForm.namespaces.join(",");
    clearTableSelection();
  } catch (error) {
    console.error("获取Pod列表失败:", error);
    ElMessage.error("获取Pod列表失败");
  } finally {
    loading.value = false;
  }
};

onMounted(async () => {
  await fetchEnvOptions();
});

// 回到页面时,全局的集群 / 命名空间在别的页面换过就跟过来,原来有查询结果的按新条件重查一次。
// 本页的命名空间可以多选,全局只记第一个:第一个和全局的一样就算没变
const syncSearchFromStore = async () => {
  const env = searchStore.env;
  const storeNs = searchStore.namespace || "";
  if (!env || !envOptions.value.includes(env)) return;
  const hadResult = tableData.value.length > 0;
  if (env !== searchForm.env) {
    // fetchNamespaceOptions 按新集群过滤已选的命名空间:先换成全局的
    searchForm.namespaces = storeNs ? [storeNs] : [];
    await handleEnvChange(env);
  } else if (storeNs !== (searchForm.namespaces[0] ?? "")) {
    // 全局为空 = 全部命名空间(和第一次打开本页时一样)
    if (storeNs && !nsOptions.value.includes(storeNs)) return;
    handleNamespaceChange(storeNs ? [storeNs] : []);
  } else {
    return;
  }
  if (hadResult) await handleQuery();
};

// 页面开了 keep-alive:离开时关掉弹窗(日志、运行配置弹窗由子组件自己关),回来时同步集群 / 命名空间
usePageKeepAlive({
  onLeave() {
    hideTipNow();
    closeRowMenu();
    createDialogVisible.value = false;
    createUpdateMethodDialogVisible.value = false;
    editDialogVisible.value = false;
    editUpdateMethodDialogVisible.value = false;
    resultDialogVisible.value = false;
  },
  onReturn() {
    measureTableTop();
    syncSearchFromStore();
  }
});

watch(createDialogVisible, visible => {
  if (!visible && createYamlEditor) {
    createYamlEditor.dispose();
    createYamlEditor = null;
  }
  if (!visible) {
    createSaveLoading.value = false;
    createUpdateMethodDialogVisible.value = false;
  }
});

watch(editDialogVisible, visible => {
  if (!visible && editYamlEditor) {
    editYamlEditor.dispose();
    editYamlEditor = null;
  }
  if (!visible) {
    editSaveLoading.value = false;
    editUpdateMethodDialogVisible.value = false;
    currentEditPod.value = null;
  }
});
</script>

<style scoped>
.pod-manager-container {
  padding: 1px;
}

.search-section {
  margin-bottom: 2px;
}

.query-form {
  display: flex;
  flex-wrap: nowrap;
  align-items: center;
  width: 100%;
}

.query-form .el-form-item.right-auto {
  margin-left: auto;
}

.mt-2 {
  margin-top: 8px;
}

.containers-cell {
  display: flex;
  gap: 4px;
  align-items: center;
  overflow: hidden;
}

.text-disabled {
  color: #c0c4cc;
}

.container-status-emoji {
  display: inline-flex;
  align-items: center;
  font-size: 14px;
  line-height: 1;
  cursor: default;
}

.container-tooltip {
  max-width: 360px;
  margin: 0;
  font-size: 12px;
  line-height: 1.4;
  white-space: pre-wrap;
}

.numeric-cell {
  font-weight: 600;
  color: #303133;
}

.cpu-low {
  color: #409eff;
}

.cpu-mid {
  color: #e6a23c;
}

.cpu-high {
  color: #f56c6c;
}

.memory-low {
  color: #409eff;
}

.memory-mid {
  color: #e6a23c;
}

.memory-high {
  color: #f56c6c;
}

.restart-warning {
  color: #f56c6c;
}

.status-tooltip {
  font-size: 12px;
  line-height: 1.4;
}

.edit-container {
  display: flex;
  flex-direction: column;
  height: 82vh;
}

.yaml-editor-container {
  display: flex;
  flex: 1;
  flex-direction: column;
  overflow: hidden;
  border: 1px solid #dcdfe6;
  border-radius: 4px;
}

.editor-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 16px;
  background-color: #f5f7fa;
  border-bottom: 1px solid #dcdfe6;
}

.editor-title {
  font-size: 16px;
  font-weight: bold;
  color: #303133;
}

.yaml-editor {
  flex: 1;
  min-height: 0;
}

.create-yaml-editor {
  height: calc(100vh - 120px);
}

.update-method-container {
  padding: 20px 0;
}

.method-radio-row {
  display: flex;
  flex-direction: row;
  gap: 24px;
}

.method-description {
  padding: 12px;
  margin-top: 20px;
  background-color: #f5f7fa;
  border-left: 4px solid #409eff;
  border-radius: 4px;
}

.method-description p {
  margin: 0;
  font-size: 14px;
  line-height: 1.5;
  color: #606266;
}

.result-content {
  font-size: 13px;
  word-break: break-all;
  white-space: pre-wrap;
}

.table-pagination {
  display: flex;
  justify-content: flex-end;
  margin-top: 12px;
}

.operation-cell {
  display: flex;
  flex-wrap: nowrap;
  gap: 8px;
  align-items: center;
  justify-content: center;
}

.operation-cell > .el-button + .el-button {
  margin-left: 0;
}

/* 共用下拉菜单:菜单挂在 body 上,组件自己的根元素(空的)不占位置 */
.pod-row-menu {
  position: absolute;
  width: 0;
  height: 0;
  overflow: hidden;
}

/* 虚拟表格:按原来 el-table 的 border + stripe 外观画外框、竖线、斑马纹、表头 */
.pod-table-wrap {
  min-height: 1px;
  color: var(--el-table-text-color, var(--el-text-color-regular));
  border: 1px solid var(--el-border-color-lighter);
}

.pod-table-wrap :deep(.el-table-v2__header-cell) {
  padding: 0 12px;
  font-weight: 600;
  white-space: nowrap;
  border-right: var(--el-table-border);
}

.pod-table-wrap :deep(.el-table-v2__row-cell) {
  padding: 0 12px;
  border-right: var(--el-table-border);
}

.pod-table-wrap :deep(.el-table-v2__header-cell:last-child),
.pod-table-wrap :deep(.el-table-v2__row-cell:last-child) {
  border-right: none;
}

.pod-table-wrap :deep(.el-table-v2__row.is-last) {
  border-bottom: none;
}

.pod-table-wrap :deep(.el-table-v2__row.is-striped) {
  background-color: var(--el-fill-color-lighter);
}

.pod-table-wrap :deep(.el-table-v2__row.is-hovered),
.pod-table-wrap :deep(.el-table-v2__row:hover) {
  background-color: var(--el-table-row-hover-bg-color);
}

/* 排序箭头由表头插槽画(同 el-table 的上下双箭头),隐藏 table-v2 自带的单箭头 */
.pod-table-wrap :deep(.el-table-v2__sort-icon) {
  display: none !important;
}

.caret-wrapper {
  position: relative;
  display: inline-flex;
  flex-shrink: 0;
  flex-direction: column;
  align-items: center;
  width: 24px;
  height: 14px;
  overflow: initial;
  vertical-align: middle;
  cursor: pointer;
}

.sort-caret {
  position: absolute;
  left: 7px;
  width: 0;
  height: 0;
  border: 5px solid transparent;
}

.sort-caret.ascending {
  top: -5px;
  border-bottom-color: var(--el-text-color-placeholder);
}

.sort-caret.descending {
  bottom: -3px;
  border-top-color: var(--el-text-color-placeholder);
}

.caret-wrapper.ascending .sort-caret.ascending {
  border-bottom-color: var(--el-color-primary);
}

.caret-wrapper.descending .sort-caret.descending {
  border-top-color: var(--el-color-primary);
}

.pod-cell-ellipsis {
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* Pod 名称太长时省略前面的部分(后缀更好区分) */
.pod-name-cell {
  width: 100%;
  overflow: hidden;
  text-align: left;
  text-overflow: ellipsis;
  white-space: nowrap;
  direction: rtl;
}

.pod-table-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 60px;
  color: var(--el-text-color-secondary);
}
</style>
