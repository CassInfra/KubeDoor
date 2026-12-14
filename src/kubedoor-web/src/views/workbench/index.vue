<template>
  <div>
    <div class="agent-management-container">
      <!-- 搜索表单 -->
      <div class="search-section">
        <el-form :model="searchForm" inline style="margin-bottom: -18px">
          <el-form-item label="K8S">
            <el-input
              v-model="searchForm.keyword"
              placeholder="请输入K8S"
              clearable
            />
          </el-form-item>

          <el-form-item>
            <el-button type="primary" @click="handleSearch">刷新</el-button>
            <el-button @click="handleReset">重置</el-button>
            <el-button
              :loading="componentLoadingAll || componentRevalidating"
              @click="loadAllComponents(true)"
            >
              检查组件
            </el-button>
            <el-button v-if="isAdmin" type="success" @click="openAgentInstall">
              安装 Agent
            </el-button>
          </el-form-item>
          <el-form-item>
            <el-checkbox
              v-model="onlyComponentIssues"
              label="仅看组件异常"
              :disabled="componentLoadingAll"
            />
            <el-tooltip
              content="只显示在非 kubedoor 命名空间里存在 Prometheus / vmagent / kube-state-metrics / node-exporter 的集群"
              placement="top"
            >
              <el-checkbox
                v-model="onlyForeignComponents"
                label="仅看非 kubedoor 组件"
                :disabled="componentLoadingAll"
              />
            </el-tooltip>
          </el-form-item>

          <!-- 勾选后出现:批量更新 / 批量重启选中的 agent -->
          <el-form-item v-if="selectedRows.length > 0">
            <el-button type="primary" plain @click="handleBatchUpdate">
              批量更新 ({{ selectedRows.length }})
            </el-button>
            <el-button type="warning" plain @click="handleBatchRestart">
              批量重启 ({{ selectedRows.length }})
            </el-button>
            <el-button
              v-if="isAdmin"
              type="danger"
              plain
              :disabled="!aiAvailable || aiPermission !== 'admin'"
              @click="openBatchRepair"
            >
              批量修复 ({{ selectedRows.length }})
            </el-button>
            <el-tooltip
              v-if="isAdmin"
              :disabled="!dedupeDisabledReason"
              :content="dedupeDisabledReason"
              placement="bottom"
            >
              <!-- 按钮禁用时收不到鼠标事件，悬停提示挂在外层 span 上 -->
              <span class="batch-dedupe">
                <el-button
                  type="danger"
                  plain
                  :disabled="!!dedupeDisabledReason"
                  @click="openDedupe"
                >
                  清理重复组件 ({{ selectedRows.length }})
                </el-button>
              </span>
            </el-tooltip>
            <el-tooltip
              v-if="isAdmin"
              :disabled="!foreignCleanupDisabledReason"
              :content="foreignCleanupDisabledReason"
              placement="bottom"
            >
              <span class="batch-dedupe">
                <el-button
                  type="danger"
                  plain
                  :disabled="!!foreignCleanupDisabledReason"
                  @click="openForeignCleanup(selectedRows)"
                >
                  清理非 kubedoor 组件 ({{ selectedRows.length }})
                </el-button>
              </span>
            </el-tooltip>
          </el-form-item>
        </el-form>
      </div>

      <!-- 表格数据 -->
      <div class="mt-2">
        <el-card v-loading="loading">
          <el-table
            ref="tableRef"
            :data="filteredTableData"
            class="agent-table"
            style="width: 100%"
            stripe
            :default-sort="{ prop: 'key', order: 'ascending' }"
            @selection-change="handleSelectionChange"
          >
            <!-- 列宽都是最小宽度（表头一行放得下，内容较长的列按内容算），屏幕宽时按比例加宽；
                 屏幕窄时横向滚动，勾选列和 K8S 列固定在左边 -->
            <el-table-column
              type="selection"
              width="46"
              align="center"
              fixed="left"
              :selectable="isSelectable"
            />
            <!-- K8S 和别名合并成一列：名字一行，别名小标签在下面 -->
            <el-table-column
              prop="key"
              label="K8S"
              :min-width="columnWidth.name"
              fixed="left"
              sortable
            >
              <template #default="scope">
                <div class="k8s-cell">
                  <div class="k8s-cell__name" :title="scope.row.key">
                    {{ scope.row.key }}
                  </div>
                  <div class="k8s-cell__aliases">
                    <el-tag
                      v-for="alias in scope.row.aliases"
                      :key="alias"
                      size="small"
                      effect="plain"
                      disable-transitions
                    >
                      {{ alias }}
                    </el-tag>
                    <span v-if="!scope.row.aliases.length" class="muted">
                      暂无别名
                    </span>
                    <el-button
                      v-if="isAdmin"
                      size="small"
                      link
                      type="primary"
                      @click="handleEditAliases(scope.row)"
                    >
                      编辑
                    </el-button>
                  </div>
                </div>
              </template>
            </el-table-column>
            <!-- 状态和心跳合并：在线标签 + 最后心跳 -->
            <el-table-column
              prop="online"
              label="状态"
              :min-width="columnWidth.online"
              align="center"
              sortable
            >
              <template #default="scope">
                <div class="status-cell">
                  <el-tag
                    size="small"
                    :type="scope.row.online == true ? 'success' : 'danger'"
                    disable-transitions
                  >
                    {{ scope.row.online == true ? "在线" : "离线" }}
                  </el-tag>
                  <span
                    class="status-cell__heartbeat"
                    :title="scope.row.last_heartbeat"
                  >
                    {{ scope.row.last_heartbeat || "暂无心跳" }}
                  </span>
                </div>
              </template>
            </el-table-column>
            <!-- 版本号就是操作菜单：点开有更新、重启、修复 -->
            <el-table-column
              prop="ver"
              label="版本"
              :min-width="columnWidth.ver"
              align="center"
              sortable
            >
              <template #default="scope">
                <!-- 每行一个下拉 / 弹层:不预渲染内容(persistent 默认 true 时行多了很卡),点开时才渲染 -->
                <el-dropdown
                  trigger="click"
                  :persistent="false"
                  @command="command => handleAgentCommand(command, scope.row)"
                >
                  <el-button link type="primary" class="version-trigger">
                    {{ scope.row.ver || "未知" }}
                    <el-icon class="el-icon--right"><ArrowDown /></el-icon>
                  </el-button>
                  <template #dropdown>
                    <el-dropdown-menu>
                      <el-dropdown-item
                        command="update"
                        :icon="Upload"
                        :disabled="!scope.row.online"
                      >
                        更新
                      </el-dropdown-item>
                      <el-dropdown-item
                        command="restart"
                        :icon="RefreshRight"
                        :disabled="!scope.row.online"
                      >
                        重启
                      </el-dropdown-item>
                      <!-- 检查各组件，按需用 kubeconfig 覆盖安装；Agent 离线时也能用 -->
                      <el-dropdown-item
                        command="repair"
                        :icon="FirstAidKit"
                        divided
                      >
                        修复
                      </el-dropdown-item>
                      <!-- 只删控制端的安装记录，不碰集群里正在运行的 Agent -->
                      <el-dropdown-item
                        v-if="isAdmin"
                        command="delete-record"
                        :icon="Delete"
                        divided
                      >
                        删除安装记录
                      </el-dropdown-item>
                    </el-dropdown-menu>
                  </template>
                </el-dropdown>
              </template>
            </el-table-column>
            <!-- 组件：每个集群的 agent / vmagent / ksm / node-exporter 是否就绪、有没有装多套 -->
            <el-table-column
              label="组件"
              :min-width="columnWidth.components"
              align="left"
            >
              <template #header>
                <span class="component-header">
                  组件
                  <el-tooltip v-if="componentIssueCount" placement="top">
                    <template #content>
                      <div class="component-tip">
                        <div v-for="issue in componentIssues" :key="issue.env">
                          {{ issue.env }}：{{ issue.summary || "检查异常" }}
                        </div>
                      </div>
                    </template>
                    <el-tag size="small" type="danger" effect="plain" round>
                      {{ componentIssueCount }} 异常
                    </el-tag>
                  </el-tooltip>
                  <el-tooltip placement="top">
                    <template #content>
                      <div class="component-tip">
                        检查每个集群的
                        kubedoor-agent、vmagent、kube-state-metrics、node-exporter：
                        Pod 是否就绪、是否装了多套。重复的 vmagent /
                        kube-state-metrics 会让指标翻倍，查询还会报 422。
                      </div>
                    </template>
                    <el-icon class="component-header__hint">
                      <QuestionFilled />
                    </el-icon>
                  </el-tooltip>
                </span>
              </template>
              <template #default="scope">
                <el-popover
                  placement="bottom"
                  :width="430"
                  trigger="click"
                  :persistent="false"
                  @show="loadComponents(scope.row.key)"
                >
                  <template #reference>
                    <div
                      class="component-cell"
                      :class="`is-${componentStatus(scope.row.key)}`"
                    >
                      <el-icon
                        v-if="componentLoading(scope.row.key)"
                        class="is-loading"
                      >
                        <Loading />
                      </el-icon>
                      <span class="component-cell__summary">
                        {{ componentSummary(scope.row.key) }}
                      </span>
                      <span class="component-cell__chips">
                        <span
                          v-for="chip in componentChips(
                            componentData[scope.row.key]
                          )"
                          :key="chip.name"
                          class="component-chip"
                          :class="`is-${chip.status}`"
                        >
                          {{ chip.label
                          }}<b v-if="chip.workloads > 1"
                            >×{{ chip.workloads }}</b
                          >
                        </span>
                      </span>
                    </div>
                  </template>
                  <div class="component-popover">
                    <div class="component-popover__head">
                      <span>组件检查</span>
                      <el-button
                        link
                        type="primary"
                        size="small"
                        :loading="componentLoading(scope.row.key)"
                        @click="loadComponents(scope.row.key, true)"
                      >
                        重新检查
                      </el-button>
                    </div>
                    <div
                      v-if="componentLoading(scope.row.key)"
                      class="component-popover__empty"
                    >
                      正在检查…
                    </div>
                    <template
                      v-else-if="
                        componentData[scope.row.key]?.components?.length
                      "
                    >
                      <div
                        v-for="row in componentData[scope.row.key].components"
                        :key="row.name"
                        class="component-row"
                      >
                        <div class="component-row__title">
                          <el-tag
                            :type="healthTagType(row.status)"
                            size="small"
                            disable-transitions
                          >
                            {{ componentStatusText(row.status) }}
                          </el-tag>
                          <span class="component-row__name">
                            {{ componentLabel(row.name) }}
                          </span>
                          <span class="component-row__meta">
                            {{ row.workloads }} 套 · {{ row.ready }}/{{
                              row.total
                            }}
                            就绪
                          </span>
                          <el-button
                            v-if="isAdmin && cleanableComponent(row)"
                            class="component-row__clean"
                            link
                            type="danger"
                            size="small"
                            :title="cleanupHint(row)"
                            :loading="
                              cleaning === `${scope.row.key}/${row.name}`
                            "
                            @click="cleanComponent(scope.row.key, row)"
                          >
                            清理 kubedoor 里的
                          </el-button>
                        </div>
                        <div class="component-row__message">
                          {{ row.message }}
                        </div>
                      </div>
                      <div class="component-popover__footer">
                        <span class="muted">
                          {{ componentCheckedAt(scope.row.key) }}
                        </span>
                        <el-button
                          v-if="isAdmin && hasForeignComponents(componentData[scope.row.key])"
                          link
                          type="danger"
                          size="small"
                          :disabled="
                            componentLoadingAll ||
                            !aiAvailable ||
                            aiPermission !== 'admin'
                          "
                          :title="foreignSummary(componentData[scope.row.key])"
                          @click="openForeignCleanup([scope.row])"
                        >
                          清理非 kubedoor 组件
                        </el-button>
                        <el-button
                          v-if="isAdmin"
                          link
                          type="primary"
                          size="small"
                          @click="openHealth(scope.row.key)"
                        >
                          深度检查 / 修复
                        </el-button>
                      </div>
                    </template>
                    <div v-else class="component-popover__empty">
                      {{
                        componentData[scope.row.key]?.summary ||
                        "还没有检查结果"
                      }}
                    </div>
                  </div>
                </el-popover>
              </template>
            </el-table-column>
            <el-table-column
              label="AI Kubeconfig"
              :min-width="columnWidth.aiConnection"
              align="center"
            >
              <template #header>
                <span class="ai-connection-header">
                  AI Kubeconfig
                  <el-tooltip placement="top">
                    <template #content>
                      <div class="ai-connection-tip">
                        AI 优先经在线 Agent 执行；Agent
                        离线或版本不支持时，用这里的 kubeconfig
                        直连集群。网页安装 Agent 时会用 Agent
                        的服务账号自动配置，也可以手动上传替换（自动配置不会覆盖手动上传的）。kubeconfig
                        加密存储，仅供 AI 助手使用。
                      </div>
                    </template>
                    <el-icon class="ai-connection-header__hint">
                      <QuestionFilled />
                    </el-icon>
                  </el-tooltip>
                </span>
              </template>
              <template #default="scope">
                <div class="ai-connection-cell">
                  <el-tooltip
                    :content="connectionSummary(scope.row.key)"
                    placement="top"
                  >
                    <el-tag
                      size="small"
                      :type="
                        connections[scope.row.key]?.configured
                          ? 'success'
                          : 'info'
                      "
                      effect="plain"
                      disable-transitions
                    >
                      {{ connectionLabel(scope.row.key) }}
                    </el-tag>
                  </el-tooltip>
                  <el-button
                    size="small"
                    link
                    type="primary"
                    :disabled="!aiAvailable || aiPermission !== 'admin'"
                    @click="manageConnection(scope.row.key)"
                  >
                    {{
                      connections[scope.row.key]?.configured ? "管理" : "上传"
                    }}
                  </el-button>
                </div>
              </template>
            </el-table-column>
            <!-- 自动采集 + 高峰时段 + 历史采集合并成一列 -->
            <el-table-column
              prop="collect"
              label="采集"
              :min-width="COLUMN_WIDTH.collect"
              align="left"
              sortable
            >
              <template #default="scope">
                <div class="collect-cell">
                  <div class="collect-cell__line">
                    <el-switch
                      v-model="scope.row.collect"
                      :active-value="true"
                      :inactive-value="false"
                      @change="val => handleCollectChange(val, scope.row)"
                    />
                    <span class="collect-cell__state">
                      {{ scope.row.collect ? "自动" : "关闭" }}
                    </span>
                  </div>
                  <div class="collect-cell__meta">
                    <span :title="scope.row.peak_hours">
                      {{
                        scope.row.collect
                          ? scope.row.peak_hours || "未设置高峰时段"
                          : "未开启自动采集"
                      }}
                    </span>
                    <el-button
                      type="primary"
                      size="small"
                      link
                      :disabled="
                        !scope.row.collect ||
                        !can('control.edit', scope.row.key)
                      "
                      @click="handleCollectHistory(scope.row)"
                    >
                      历史
                    </el-button>
                  </div>
                </div>
              </template>
            </el-table-column>
            <!-- 准入控制 + 管控命名空间 + 新服务免确认合并成一列 -->
            <el-table-column
              prop="admission"
              label="管控"
              :min-width="COLUMN_WIDTH.admission"
              align="left"
              sortable
            >
              <template #default="scope">
                <div class="admission-cell">
                  <div class="admission-cell__line">
                    <el-switch
                      v-model="scope.row.admission"
                      :active-value="true"
                      :inactive-value="false"
                      @change="val => handleAdmissionChange(!!val, scope.row)"
                    />
                    <span class="admission-cell__state">
                      {{ scope.row.admission ? "已开启" : "未开启" }}
                    </span>
                  </div>
                  <div class="admission-cell__meta">
                    <span :title="admissionSummary(scope.row)">
                      {{ admissionSummary(scope.row) }}
                    </span>
                    <el-button
                      type="primary"
                      size="small"
                      link
                      @click="openAdmissionConfig(scope.row)"
                    >
                      配置
                    </el-button>
                  </div>
                </div>
              </template>
            </el-table-column>
          </el-table>
        </el-card>
      </div>

      <!-- repair-env 有值时是修复这个集群的 Agent（覆盖安装），否则是安装新集群 -->
      <AgentInstallDialog
        v-if="installDialogMounted && isAdmin"
        v-model="installDialogVisible"
        :repair-env="repairEnv"
        :repair-connection="repairEnv ? connections[repairEnv] : null"
        @changed="getAgentData"
      />
      <AgentHealthDialog
        v-if="healthDialogMounted && isAdmin"
        v-model="healthDialogVisible"
        :env="healthEnv"
        @repair="openRepair"
      />
      <AgentBatchRepairDialog
        v-if="batchRepairDialogMounted && isAdmin"
        v-model="batchRepairDialogVisible"
        :rows="batchRepairTargets"
        @changed="batchRepairChanged"
      />
      <AgentDedupeDialog
        v-if="dedupeDialogMounted && isAdmin"
        v-model="dedupeDialogVisible"
        :rows="dedupeTargets"
        :components="componentData"
        :initial-scope="dedupeInitialScope"
        @changed="dedupeChanged"
      />

      <!-- 采集历史数据对话框 -->
      <el-dialog
        v-model="collectDialogVisible"
        title="采集历史数据"
        width="500px"
      >
        <el-form :model="collectForm" label-width="100px">
          <el-form-item label="K8S环境">
            <el-input v-model="collectForm.env" disabled />
          </el-form-item>
          <el-form-item label="采集天数">
            <el-input-number
              v-model="collectForm.days"
              :min="1"
              :max="90"
              controls-position="right"
            />
          </el-form-item>
          <div class="warning-box">
            <p>
              ⚠️默认会从时序数据库采集近10天(建议采集1个月)的每日高峰时段监控数据，并将10天内最大资源消耗日的数据写入到管控表，如果耗时较长，请等待采集完成或缩短采集时长。
            </p>
            <p>
              ⚠️重复执行采集并更新不会导致重复写入数据，请放心使用，每次采集并更新后都会自动将10天内最大资源消耗日的数据更新到管控表。
            </p>
          </div>
        </el-form>
        <template #footer>
          <span class="dialog-footer">
            <el-button @click="collectDialogVisible = false">取消</el-button>
            <el-button
              type="primary"
              :loading="collectLoading"
              @click="submitCollectHistory"
            >
              确认
            </el-button>
          </span>
        </template>
      </el-dialog>
      <KubeconfigDialog
        v-if="connectionDialogMounted"
        v-model="connectionDialogVisible"
        :env="connectionEnv"
        :connection="connections[connectionEnv]"
        @changed="refreshConnections"
      />

      <!-- 自动采集配置对话框 -->
      <el-dialog
        v-model="collectConfigDialogVisible"
        :title="collectConfigForm.collect ? '开启自动采集' : '关闭自动采集'"
        width="500px"
      >
        <el-form
          v-if="collectConfigForm.collect"
          :model="collectConfigForm"
          label-width="100px"
        >
          <el-form-item label="K8S环境">
            <el-input v-model="collectConfigForm.env" disabled />
          </el-form-item>
          <el-form-item label="高峰时段">
            <el-input
              v-model="collectConfigForm.peak_hours"
              placeholder="请输入高峰时段"
            />
          </el-form-item>
          <div class="warning-box">
            <p>请按格式填写高峰时段。</p>
            <p>
              开启后，每日凌晨1点会自动采集前一天的数据，并将10天内最大资源消耗日的数据更新到管控表，可在KubeDoor-master所在K8S的CronJobs中修改。
            </p>
          </div>
        </el-form>
        <div v-else>
          <p>
            确认关闭
            <strong>{{ collectConfigForm.env }}</strong> 的自动采集功能吗？
          </p>
        </div>
        <template #footer>
          <span class="dialog-footer">
            <el-button @click="handleCancelCollectConfig">取消</el-button>
            <el-button
              type="primary"
              :loading="collectConfigLoading"
              @click="submitCollectConfig"
            >
              确认
            </el-button>
          </span>
        </template>
      </el-dialog>

      <!-- 准入控制对话框 -->
      <el-dialog
        v-model="admissionDialogVisible"
        title="准入控制"
        width="500px"
      >
        <el-form :model="admissionForm" label-width="100px">
          <el-form-item label="K8S环境">
            <el-input v-model="admissionForm.env" disabled />
          </el-form-item>
          <el-form-item label="命名空间">
            <el-select
              v-model="admissionForm.namespace"
              multiple
              filterable
              collapse-tags-tooltip
              placeholder="请选择命名空间"
              style="width: 100%"
            >
              <el-option
                v-for="item in namespaceOptions"
                :key="item"
                :label="item"
                :value="item"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="新服务免确认">
            <el-switch
              v-model="admissionForm.nms_not_confirm"
              :disabled="!admissionForm.admission"
            />
            <span class="form-tip">开启后，新服务首次部署不再需要确认</span>
          </el-form-item>
        </el-form>
        <template #footer>
          <span class="dialog-footer">
            <el-button @click="handleCancelAdmission">取消</el-button>
            <el-button
              type="primary"
              :loading="admissionLoading"
              @click="submitAdmission"
            >
              确认
            </el-button>
          </span>
        </template>
      </el-dialog>

      <!-- 编辑别名对话框 -->
      <el-dialog v-model="aliasDialogVisible" title="编辑别名" width="500px">
        <el-form :model="aliasForm" label-width="80px" @submit.prevent>
          <el-form-item label="K8S环境">
            <el-input v-model="aliasForm.env" disabled />
          </el-form-item>
          <el-form-item label="别名">
            <el-input-tag
              v-model="aliasForm.aliases"
              :max="ALIAS_MAX_COUNT"
              :maxlength="ALIAS_MAX_LENGTH"
              clearable
              placeholder="输入别名后按回车添加"
            />
          </el-form-item>
          <div class="alias-tip">
            <p>{{ ALIAS_TIP }}</p>
            <p>{{ ALIAS_RULE_TIP }}</p>
          </div>
        </el-form>
        <template #footer>
          <span class="dialog-footer">
            <el-button @click="aliasDialogVisible = false">取消</el-button>
            <el-button
              type="primary"
              :loading="aliasLoading"
              @click="submitAliases"
            >
              确认
            </el-button>
          </span>
        </template>
      </el-dialog>

      <!-- 更新对话框 -->
      <el-dialog
        v-model="updateDialogVisible"
        :title="`更新镜像：${updateForm.env}`"
        width="500px"
      >
        <el-form :model="updateForm" label-width="80px">
          <el-form-item label="镜像标签">
            <el-input
              v-model="updateForm.image_tag"
              placeholder="请输入镜像标签"
            />
          </el-form-item>
        </el-form>
        <template #footer>
          <span class="dialog-footer">
            <el-button @click="updateDialogVisible = false">取消</el-button>
            <el-button
              type="primary"
              :loading="updateLoading"
              @click="submitUpdate"
            >
              确认
            </el-button>
          </span>
        </template>
      </el-dialog>

      <!-- 批量更新对话框 -->
      <el-dialog
        v-model="batchUpdateDialogVisible"
        title="批量更新镜像"
        width="500px"
      >
        <el-form :model="batchUpdateForm" label-width="80px" @submit.prevent>
          <el-form-item :label="`K8S (${batchTargets.length})`">
            <div class="batch-targets">
              <el-tag v-for="row in batchTargets" :key="row.key" size="small">
                {{ row.key }}
              </el-tag>
            </div>
          </el-form-item>
          <el-form-item label="镜像标签">
            <el-input
              v-model="batchUpdateForm.image_tag"
              placeholder="请输入镜像标签（版本号），如 2.7.0"
              clearable
              @keyup.enter="submitBatchUpdate"
            />
          </el-form-item>
        </el-form>
        <template #footer>
          <span class="dialog-footer">
            <el-button @click="batchUpdateDialogVisible = false">
              取消
            </el-button>
            <el-button
              type="primary"
              :loading="batchUpdateLoading"
              @click="submitBatchUpdate"
            >
              确认
            </el-button>
          </span>
        </template>
      </el-dialog>
    </div>
  </div>
</template>

<script setup lang="ts">
import {
  ref,
  reactive,
  computed,
  onMounted,
  defineAsyncComponent,
  h
} from "vue";
import {
  ElInputTag,
  ElMessage,
  ElMessageBox,
  type TableInstance
} from "element-plus";
import {
  ArrowDown,
  Delete,
  FirstAidKit,
  Loading,
  QuestionFilled,
  RefreshRight,
  Upload
} from "@element-plus/icons-vue";
import {
  getAgentStatus,
  initPeakData,
  updateAgentCollect,
  admisSwitch,
  updateAdmission,
  updateNmsNotConfirm,
  updateScheduler,
  updateAgentAliases,
  updateAgentImage,
  restartAgent,
  getAgentComponents,
  type AgentComponentRow,
  type AgentComponentSummary,
  type AgentOpResult
} from "@/api/workbench";
import { agentInstallApi, type DedupeScope } from "@/api/agent-install";

import { getPromNamespace } from "@/api/monit";

import { message } from "@/utils/message";
import { usePermission } from "@/utils/usePermission";
import { transformI18n } from "@/plugins/i18n";
import { aiApi, type AIConnection } from "@/api/ai";
import { estimateTextWidth, fitColumnWidth, headerWidth } from "./table-layout";
import { healthTagType } from "./health-utils";
import {
  CLEANUP_NAMESPACE,
  cleanableComponent,
  cleanupHint,
  componentChips,
  componentIssueCount as countComponentIssues,
  componentLabel,
  foreignSummary,
  hasComponentIssue,
  hasDuplicateComponents,
  hasForeignComponents
} from "./component-utils";
import {
  cachedComponents,
  rememberComponents,
  staleComponentEnvs
} from "./component-cache";

const KubeconfigDialog = defineAsyncComponent(
  () => import("@/components/AI/KubeconfigDialog.vue")
);
const AgentInstallDialog = defineAsyncComponent(
  () => import("./AgentInstallDialog.vue")
);
const AgentHealthDialog = defineAsyncComponent(
  () => import("./AgentHealthDialog.vue")
);
const AgentBatchRepairDialog = defineAsyncComponent(
  () => import("./AgentBatchRepairDialog.vue")
);
const AgentDedupeDialog = defineAsyncComponent(
  () => import("./AgentDedupeDialog.vue")
);
const installDialogMounted = ref(false);
const installDialogVisible = ref(false);
/** 修复哪个集群的 Agent；空 = 安装新集群 */
const repairEnv = ref("");
function openAgentInstall() {
  repairEnv.value = "";
  installDialogMounted.value = true;
  installDialogVisible.value = true;
}
// 版本号菜单「修复」：先打开检查弹框，在里面点「修复（覆盖安装）」再打开修复模式的安装对话框
const healthDialogMounted = ref(false);
const healthDialogVisible = ref(false);
const healthEnv = ref("");
function openHealth(env: string) {
  healthEnv.value = env;
  healthDialogMounted.value = true;
  healthDialogVisible.value = true;
}
function openRepair(env: string, configured = false) {
  healthDialogVisible.value = false;
  // 有 AI Kubeconfig 时直接在批量修复弹框里执行并显示结果，不再跳到安装 Agent 对话框；
  // 没有时仍打开安装对话框，让用户上传 kubeconfig
  const row = tableData.value.find(item => item.key === env);
  if (configured && row) {
    batchRepairTargets.value = [row];
    batchRepairDialogMounted.value = true;
    batchRepairDialogVisible.value = true;
    return;
  }
  repairEnv.value = env;
  installDialogMounted.value = true;
  installDialogVisible.value = true;
}
// 勾选后批量修复（覆盖安装）：用每个集群保存的 AI Kubeconfig 建修复任务，没有的跳过
const batchRepairDialogMounted = ref(false);
const batchRepairDialogVisible = ref(false);
const batchRepairTargets = ref<AgentData[]>([]);
function openBatchRepair() {
  if (!selectedRows.value.length) return;
  batchRepairTargets.value = [...selectedRows.value];
  batchRepairDialogMounted.value = true;
  batchRepairDialogVisible.value = true;
}
async function batchRepairChanged() {
  tableRef.value?.clearSelection();
  await getAgentData();
}
// 勾选后清理重复组件：先检查列出要删的资源，核对确认后再删；目标在打开时固定下来，避免表格刷新后勾选变化
const dedupeDialogMounted = ref(false);
const dedupeDialogVisible = ref(false);
const dedupeTargets = ref<AgentData[]>([]);
const dedupeInitialScope = ref<DedupeScope | "">("");
/** 「清理重复组件」按钮为什么不能点；空串表示能点 */
const dedupeDisabledReason = computed(() => {
  if (!aiAvailable.value)
    return "AI 服务未启用或无法连接：清理要用各集群保存的 AI Kubeconfig 连接集群";
  if (aiPermission.value !== "admin") return "没有管理 AI Kubeconfig 的权限";
  if (componentLoadingAll.value) return "正在检查组件，稍后再试";
  if (
    !selectedRows.value.some(row =>
      hasDuplicateComponents(componentData.value[row.key])
    )
  )
    return "勾选的集群里没有重复组件（按「组件」列的检查结果）";
  return "";
});
function openDedupe() {
  if (!selectedRows.value.length || dedupeDisabledReason.value) return;
  dedupeTargets.value = [...selectedRows.value];
  dedupeInitialScope.value = "";
  dedupeDialogMounted.value = true;
  dedupeDialogVisible.value = true;
}
/** 「清理非 kubedoor 组件」按钮为什么不能点；空串表示能点 */
const foreignCleanupDisabledReason = computed(() => {
  if (!aiAvailable.value)
    return "AI 服务未启用或无法连接：清理要用各集群保存的 AI Kubeconfig 连接集群";
  if (aiPermission.value !== "admin") return "没有管理 AI Kubeconfig 的权限";
  if (componentLoadingAll.value) return "正在检查组件，稍后再试";
  if (
    !selectedRows.value.some(row =>
      hasForeignComponents(componentData.value[row.key])
    )
  )
    return "勾选的集群里没有非 kubedoor 命名空间的采集组件（按「组件」列的检查结果）";
  return "";
});
/** 打开清理非 kubedoor 组件的弹框；rows 传勾选的集群，组件弹层里传单个集群 */
function openForeignCleanup(rows: AgentData[]) {
  if (!aiAvailable.value || aiPermission.value !== "admin") return;
  if (componentLoadingAll.value) return;
  if (!rows.some(row => hasForeignComponents(componentData.value[row.key])))
    return;
  dedupeTargets.value = [...rows];
  dedupeInitialScope.value = "foreign";
  dedupeDialogMounted.value = true;
  dedupeDialogVisible.value = true;
}
/** 清理过的集群：强制重新检查组件列 */
async function dedupeChanged(envs: string[]) {
  await Promise.all(envs.map(env => loadComponents(env, true)));
}
const aiAvailable = ref(false);
const aiPermission = ref("");
const connections = ref<Record<string, AIConnection>>({});
const connectionDialogMounted = ref(false);
const connectionDialogVisible = ref(false);
const connectionEnv = ref("");

async function refreshConnections() {
  try {
    const bootstrap = await aiApi.bootstrap();
    aiAvailable.value = bootstrap.enabled;
    aiPermission.value = bootstrap.permission;
    if (!bootstrap.enabled) return;
    const response = await aiApi.connections();
    connections.value = Object.fromEntries(
      (response.connections || []).map(item => [item.env, item])
    );
  } catch {
    aiAvailable.value = false;
    aiPermission.value = "";
  }
}
function manageConnection(env: string) {
  // kubeconfig 直连属于集群接入配置,只有系统管理员能改(后端同样校验)
  if (aiPermission.value !== "admin") return;
  connectionEnv.value = env;
  connectionDialogMounted.value = true;
  connectionDialogVisible.value = true;
}
/** 「AI Kubeconfig」列标签上的文字 */
function connectionLabel(env: string) {
  const connection = connections.value[env];
  if (!connection?.configured)
    return aiAvailable.value ? "未配置" : "AI 未启用";
  return connection.origin === "agent-install"
    ? "自动配置"
    : connection.context || "已配置";
}
function connectionSummary(env: string) {
  const connection = connections.value[env];
  if (!aiAvailable.value) return "AI 服务未启用或无法连接";
  if (!connection?.configured)
    return aiPermission.value === "admin"
      ? "AI 经在线 Agent 执行；上传 kubeconfig 后，Agent 离线时 AI 也能直连集群"
      : "AI 经在线 Agent 执行；只有系统管理员可以管理共享配置";
  const origin =
    connection.origin === "agent-install"
      ? "安装 Agent 时用 Agent 服务账号自动配置"
      : `手动上传，context: ${connection.context || ""}`;
  return `${origin}；测试: ${connection.test_status || "未测试"} ${connection.tested_at || ""}`;
}

// 定义Agent数据类型
interface AgentData {
  key: string;
  aliases: string[];
  online: boolean;
  last_heartbeat: string;
  ver: string;
  collect: boolean;
  peak_hours: string;
  admission: boolean;
  admission_namespace: string;
  nms_not_confirm: boolean;
  scheduler: boolean;
}

// 搜索表单
const searchForm = reactive({
  keyword: ""
});

// 表格数据
const tableData = ref<AgentData[]>([]);
const loading = ref(false);
const onlyComponentIssues = ref(false);
const onlyForeignComponents = ref(false);

// ---- 组件列：表格加载后批量检查，弹层里可以单独重新检查 ----
const componentData = ref<Record<string, AgentComponentSummary>>({});
const componentLoadingAll = ref(false);
const componentLoadingKeys = ref<Record<string, boolean>>({});
/** 进页面时在后台重新检查过期的集群:已有上次结果的照常显示,没有的显示「检查中」 */
const componentRevalidating = ref(false);
const componentIssueCount = computed(() =>
  countComponentIssues(componentData.value)
);
// 表头「N 异常」悬浮时列出具体集群和原因，不用逐行点开看
const componentIssues = computed(() =>
  Object.values(componentData.value).filter(hasComponentIssue)
);

const namespaceOptions = ref<string[]>([]);

// 根据关键字和「仅看组件异常」过滤表格数据
const filteredTableData = computed(() => {
  let rows = tableData.value;
  if (searchForm.keyword) {
    const keyword = searchForm.keyword.toLowerCase();
    rows = rows.filter(item => item.key.toLowerCase().includes(keyword));
  }
  if (onlyComponentIssues.value) {
    rows = rows.filter(item =>
      hasComponentIssue(componentData.value[item.key])
    );
  }
  if (onlyForeignComponents.value) {
    rows = rows.filter(item =>
      hasForeignComponents(componentData.value[item.key])
    );
  }
  return rows;
});

function componentLoading(env: string) {
  return (
    componentLoadingAll.value ||
    !!componentLoadingKeys.value[env] ||
    (componentRevalidating.value && !componentData.value[env])
  );
}

/** 合并检查结果,并记进缓存(下次进页面先显示) */
function applyComponents(data: Record<string, AgentComponentSummary>) {
  componentData.value = { ...componentData.value, ...data };
  rememberComponents(data);
}

function componentStatus(env: string) {
  if (componentLoading(env)) return "loading";
  return componentData.value[env]?.status || "unknown";
}

function componentSummary(env: string) {
  if (componentLoading(env)) return "检查中…";
  const data = componentData.value[env];
  if (!data) return "未检查";
  if (data.status === "skipped") return "Agent 离线";
  return data.summary || componentStatusText(data.status);
}

function componentStatusText(status: string) {
  return (
    { success: "正常", warning: "注意", error: "异常", skipped: "未检查" }[
      status
    ] || status
  );
}

function componentCheckedAt(env: string) {
  const at = componentData.value[env]?.checked_at;
  return at ? `检查于 ${new Date(at).toLocaleString()}` : "";
}

async function loadAllComponents(force = false) {
  const envs = tableData.value.map(row => row.key);
  if (!envs.length || componentLoadingAll.value) return;
  componentLoadingAll.value = true;
  try {
    const res = await getAgentComponents(envs, force);
    if (res.data) applyComponents(res.data);
  } catch (error) {
    console.error("检查 Agent 组件失败:", error);
    ElMessage.error("检查 Agent 组件失败");
  } finally {
    componentLoadingAll.value = false;
  }
}

/**
 * 进页面时:上次的检查结果先显示出来,60 秒内检查过的集群不再检查;没检查过的、超过 60 秒的在后台检查,
 * 期间已有结果的照常显示。第一次打开(没有上次的结果)和原来一样全部检查。
 * 手动「刷新」「重置」「检查组件」、操作后的刷新都不走这里,照旧全部重新检查
 */
async function revalidateComponents() {
  const envs = tableData.value.map(row => row.key);
  const cached = cachedComponents(envs);
  if (!Object.keys(cached).length) return loadAllComponents();
  componentData.value = { ...cached, ...componentData.value };
  const stale = staleComponentEnvs(envs);
  if (
    !stale.length ||
    componentLoadingAll.value ||
    componentRevalidating.value
  ) {
    return;
  }
  componentRevalidating.value = true;
  try {
    const res = await getAgentComponents(stale);
    if (res.data) applyComponents(res.data);
  } catch (error) {
    console.error("检查 Agent 组件失败:", error);
    ElMessage.error("检查 Agent 组件失败");
  } finally {
    componentRevalidating.value = false;
  }
}

// 组件弹层里的「清理」：只删 kubedoor 命名空间里安装器自己装的 vmagent / kube-state-metrics。
// 先预检拿到要删的清单给用户确认，再真删；vmagent-config 服务端会先备份
const cleaning = ref("");
async function cleanComponent(env: string, row: AgentComponentRow) {
  const key = `${env}/${row.name}`;
  if (cleaning.value) return;
  cleaning.value = key;
  try {
    const plan = await agentInstallApi.cleanupComponents(env, [row.name], true);
    if (!plan.items.length) {
      ElMessage.info(plan.summary);
      return;
    }
    const label = componentLabel(row.name);
    const others = row.namespaces.filter(ns => ns !== CLEANUP_NAMESPACE);
    await ElMessageBox.confirm(
      h("div", { style: "line-height: 1.7; word-break: break-all" }, [
        h("p", `将在集群 ${env} 的 ${plan.namespace} 命名空间删除：`),
        h(
          "ul",
          { style: "margin: 4px 0; padding-left: 20px" },
          plan.items.map(item =>
            h(
              "li",
              `${item.kind} ${item.name}${item.kind === "ConfigMap" ? "（先备份）" : ""}`
            )
          )
        ),
        h(
          "p",
          { style: "margin-top: 6px; color: var(--el-color-warning)" },
          others.length
            ? `kubedoor 里的这套清理后，指标由 ${others.join("、")} 里的 ${label} 继续采集。`
            : `kubedoor 里只有这一套 ${label}，清理后这个集群不再由 KubeDoor 采集指标；要恢复请用「修复」重新安装。`
        )
      ]),
      `清理 ${label}`,
      {
        type: "warning",
        confirmButtonText: "确认清理",
        cancelButtonText: "取消"
      }
    );
    const result = await agentInstallApi.cleanupComponents(
      env,
      [row.name],
      false
    );
    ElMessage({
      type: result.items.some(item => item.state === "failed")
        ? "warning"
        : "success",
      message: result.summary
    });
    await loadComponents(env, true);
  } catch (error) {
    if (error === "cancel" || error === "close") return;
    ElMessage.error(
      error instanceof Error ? error.message : "清理失败，请重试"
    );
  } finally {
    cleaning.value = "";
  }
}

async function loadComponents(env: string, force = false) {
  if (componentData.value[env] && !force) return;
  componentLoadingKeys.value = { ...componentLoadingKeys.value, [env]: true };
  try {
    const res = await getAgentComponents([env], force);
    if (res.data?.[env]) {
      applyComponents({ [env]: res.data[env] });
    }
  } catch (error) {
    console.error(`检查 ${env} 的组件失败:`, error);
    ElMessage.error(`检查 ${env} 的组件失败`);
  } finally {
    componentLoadingKeys.value = {
      ...componentLoadingKeys.value,
      [env]: false
    };
  }
}

// ---- 列宽:表头文字不换行(样式里 nowrap),每列的最小宽度至少放得下表头 ----
// 固定节点均衡还在内部开发测试,先隐藏这一列(开放时改成 true)
const SCHEDULER_VISIBLE = false;
// 内容长度固定或可以换行的列
const COLUMN_WIDTH = {
  online: headerWidth("状态", { sortable: true }),
  // 采集：开关 + 高峰时段 + 历史按钮
  collect: Math.max(headerWidth("采集", { sortable: true }), 180),
  // 管控：准入开关 + 命名空间/免确认汇总 + 配置按钮
  admission: Math.max(headerWidth("管控", { sortable: true }), 220),
  // 组件：汇总 + 四个组件的小标签
  components: Math.max(headerWidth("组件", { hint: true }), 250)
};
/** 按表格实际字体量文字宽度(表格字号 14px);浏览器量不了时用估算 */
function textMeasurer(): (text: string) => number {
  const context = document.createElement("canvas").getContext("2d");
  if (!context) return estimateTextWidth;
  context.font = `14px ${getComputedStyle(document.body).fontFamily}`;
  return text => Math.ceil(context.measureText(text).width);
}
// 内容长度不定的列按最长的一项算:集群名完整显示;心跳、版本、高峰时段一般也能完整显示,太长的截断(悬停看全文)
const columnWidth = computed(() => {
  const rows = tableData.value;
  const measure = textMeasurer();
  return {
    // 状态标签下面一行是最后心跳（12px 小字），按最长的一条留够宽度，太长的仍截断
    online: fitColumnWidth(
      rows.map(row => row.last_heartbeat || "暂无心跳"),
      COLUMN_WIDTH.online,
      text => Math.ceil((measure(text) * 12) / 14),
      190
    ),
    // K8S 名 + 下面一行别名小标签
    name: Math.max(
      220,
      fitColumnWidth(
        rows.map(row => row.key),
        headerWidth("K8S", { sortable: true }),
        measure,
        320
      )
    ),
    // 版本号后面还有下拉箭头(图标 14 + 间距 6)和链接按钮的内边距,留足 32
    ver: fitColumnWidth(
      rows.map(row => row.ver || "未知"),
      headerWidth("版本", { sortable: true }),
      text => measure(text) + 32,
      180
    ),
    // 状态标签(小号字,左右留白)+ 间距 + 「管理 / 上传」按钮;手动上传的显示 context 名,太长的省略(悬停看全文)
    aiConnection: fitColumnWidth(
      rows.map(row => connectionLabel(row.key)),
      headerWidth("AI Kubeconfig", { hint: true }),
      text => Math.ceil((measure(text) * 12) / 14) + 60,
      220
    ),
    components: COLUMN_WIDTH.components
  };
});

// 版本号的下拉菜单
function handleAgentCommand(command: unknown, row: AgentData) {
  if (command === "update") handleUpdate(row);
  else if (command === "restart") void handleRestart(row);
  else if (command === "repair") openHealth(row.key);
  else if (command === "delete-record") void handleDeleteInstallRecord(row);
}

const loadNamespaceOptions = async (env: string) => {
  try {
    const { data } = await getPromNamespace(env);
    if (data && Array.isArray(data)) {
      namespaceOptions.value = data.filter(
        ns => ns !== "kube-system" && ns !== "kubedoor"
      );
    } else {
      namespaceOptions.value = [];
    }
  } catch (error) {
    console.error("获取命名空间列表失败:", error);
    ElMessage.error("获取命名空间列表失败");
    namespaceOptions.value = [];
  }
};

/** 进页面的第一次加载:组件列先用上次的检查结果(见 revalidateComponents) */
let firstLoad = true;

// 获取Agent状态数据
const getAgentData = async () => {
  const useComponentCache = firstLoad;
  firstLoad = false;
  loading.value = true;
  void refreshConnections();
  try {
    const { data } = await getAgentStatus();
    if (data) {
      tableData.value = Object.keys(data).map(key => ({
        key,
        aliases: Array.isArray(data[key].aliases) ? data[key].aliases : [],
        online: data[key].online || false,
        last_heartbeat: data[key].last_heartbeat || "",
        ver: data[key].ver || "",
        collect: !!data[key].collect || false,
        peak_hours: data[key].peak_hours || "",
        admission: !!data[key].admission || false,
        admission_namespace: data[key].admission_namespace || "",
        nms_not_confirm: !!data[key].nms_not_confirm || false,
        scheduler: !!data[key].scheduler || false
      }));
    } else {
      tableData.value = [];
    }
    void (useComponentCache ? revalidateComponents() : loadAllComponents());
  } catch (error) {
    console.error("获取Agent状态数据失败:", error);
    ElMessage.error("获取Agent状态数据失败");
    tableData.value = [];
  } finally {
    loading.value = false;
  }
};

// 处理搜索
const handleSearch = () => {
  getAgentData();
};

// 处理重置
const handleReset = () => {
  searchForm.keyword = "";
  getAgentData();
};

// 采集历史数据对话框
const collectDialogVisible = ref(false);
const collectForm = reactive({
  env: "",
  days: 10,
  peak_hours: ""
});
const collectLoading = ref(false);

// 处理采集历史数据
const handleCollectHistory = (row: AgentData) => {
  collectDialogVisible.value = true;
  collectForm.env = row.key;
  collectForm.peak_hours = row.peak_hours || "";
};

// 提交采集历史数据
const submitCollectHistory = async () => {
  collectLoading.value = true;
  try {
    const result = await initPeakData(
      collectForm.env,
      collectForm.days,
      collectForm.peak_hours
    );
    ElMessage.success(
      `K8S: ${collectForm.env} 采集 ${collectForm.days} 天历史数据完成`
    );
    if (Array.isArray(result.warnings) && result.warnings.length > 0) {
      ElMessage.warning(result.warnings.join("；"));
    }
    collectDialogVisible.value = false;
  } catch (error) {
    console.error("采集历史数据失败:", error);
    ElMessage.error("采集历史数据失败");
  } finally {
    collectLoading.value = false;
  }
};

// 自动采集配置对话框
const collectConfigDialogVisible = ref(false);
const collectConfigForm = reactive({
  env: "",
  collect: false,
  peak_hours: ""
});
const collectConfigLoading = ref(false);

// 取消自动采集配置
const handleCancelCollectConfig = () => {
  collectConfigDialogVisible.value = false;
};

// 处理采集切换
const handleCollectChange = async (val: any, row: AgentData) => {
  // 恢复原始状态，等待用户确认
  row.collect = !val;

  // 打开配置对话框
  collectConfigForm.env = row.key;
  collectConfigForm.collect = val;
  collectConfigForm.peak_hours = val
    ? row.peak_hours || "10:00:00-11:30:00"
    : "";
  collectConfigDialogVisible.value = true;
};

// 提交自动采集配置
const submitCollectConfig = async () => {
  collectConfigLoading.value = true;
  try {
    await updateAgentCollect(
      collectConfigForm.env,
      collectConfigForm.collect,
      collectConfigForm.peak_hours
    );

    // 等待1秒后显示成功消息
    // await new Promise(resolve => setTimeout(resolve, 1000));

    // 更新表格中对应行的数据
    const rowIndex = tableData.value.findIndex(
      item => item.key === collectConfigForm.env
    );
    if (rowIndex !== -1) {
      tableData.value[rowIndex].collect = collectConfigForm.collect;
      tableData.value[rowIndex].peak_hours = collectConfigForm.peak_hours;
    }

    ElMessage.success(
      `已${collectConfigForm.collect ? "开启" : "关闭"} ${collectConfigForm.env} 的自动采集功能`
    );
    collectConfigDialogVisible.value = false;
  } catch (error) {
    console.error("配置自动采集失败:", error);
    ElMessage.error("配置自动采集失败");
  } finally {
    collectConfigLoading.value = false;
  }
};

// 准入控制对话框
const admissionDialogVisible = ref(false);
const admissionForm = reactive({
  env: "",
  admission: false,
  namespace: [],
  nms_not_confirm: false
});
const admissionLoading = ref(false);

// 处理准入控制状态变更
const handleAdmissionChange = async (val: boolean, row: AgentData) => {
  row.admission = !val;

  if (val) {
    // 开启准入控制，弹出选择命名空间的对话框
    await loadNamespaceOptions(row.key);
    admissionForm.env = row.key;
    admissionForm.admission = true;
    admissionForm.namespace = admissionNamespaces(row);
    admissionForm.nms_not_confirm = row.nms_not_confirm;
    admissionDialogVisible.value = true;
  } else {
    // 关闭准入控制，弹出确认对话框
    ElMessageBox.confirm(`确认关闭 ${row.key} 的准入控制功能吗？`, "警告", {
      confirmButtonText: "确认",
      cancelButtonText: "取消",
      type: "warning"
    }).then(async () => {
      try {
        const res = await admisSwitch("off", row.key);
        if (res.success) {
          ElMessage.success(res.message);
          updateAdmission(row.key, false, "");
          row.admission = false;
          row.admission_namespace = "";
        } else {
          ElMessage.error(res.message);
        }
      } catch (error) {
        console.error("关闭准入控制失败:", error);
      }
    });
  }
};

function admissionNamespaces(row: AgentData): string[] {
  if (!row.admission_namespace) return [];
  try {
    const parsed = JSON.parse(row.admission_namespace);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function admissionSummary(row: AgentData): string {
  if (!row.admission) return "未开启准入控制";
  const namespaces = admissionNamespaces(row);
  const scope = namespaces.length
    ? `命名空间 ${namespaces.length} 个`
    : "未选择命名空间";
  return `${scope} · 免确认${row.nms_not_confirm ? "开" : "关"}`;
}

// 点「配置」：已开启的改命名空间 / 新服务免确认；没开启的打开同一个表单，确认后开启
async function openAdmissionConfig(row: AgentData) {
  await loadNamespaceOptions(row.key);
  admissionForm.env = row.key;
  admissionForm.admission = true;
  admissionForm.namespace = admissionNamespaces(row);
  admissionForm.nms_not_confirm = row.nms_not_confirm;
  admissionDialogVisible.value = true;
}

// 提交准入控制配置
const submitAdmission = async () => {
  if (!admissionForm.namespace.length) {
    ElMessage.warning("请输入命名空间");
    return;
  }

  admissionLoading.value = true;
  try {
    const res = await admisSwitch("on", admissionForm.env);
    if (res.success) {
      await updateAdmission(
        admissionForm.env,
        true,
        JSON.stringify(admissionForm.namespace)
      );
      await updateNmsNotConfirm(
        admissionForm.env,
        admissionForm.nms_not_confirm ? 1 : 0
      );
      // 更新当前行的 admission_namespace / 新服务免确认
      const currentRow = tableData.value.find(
        row => row.key === admissionForm.env
      );
      if (currentRow) {
        currentRow.admission = true;
        currentRow.admission_namespace = JSON.stringify(
          admissionForm.namespace
        );
        currentRow.nms_not_confirm = admissionForm.nms_not_confirm;
      }
      ElMessage.success(res.message);
    } else {
      ElMessage.error(res.message);
    }
    admissionDialogVisible.value = false;
  } catch (error) {
    console.error("更新准入控制状态失败:", error);
  } finally {
    admissionLoading.value = false;
  }
};

// 取消准入控制配置
const handleCancelAdmission = () => {
  admissionDialogVisible.value = false;
  getAgentData(); // 刷新数据，恢复原状态
};

// 固定节点均衡对话框
const handleSchedulerChange = async (val: boolean, row: AgentData) => {
  row.scheduler = !val;

  ElMessageBox.confirm(
    `确认${val ? "开启" : "关闭"} ${row.key} 的固定节点均衡功能吗？`,
    "警告",
    {
      confirmButtonText: "确认",
      cancelButtonText: "取消",
      type: "warning"
    }
  ).then(async () => {
    try {
      await updateScheduler(row.key, val ? 1 : 0);
      row.scheduler = val;
      ElMessage.success("修改成功");
    } catch (error) {
      console.error("关闭准入控制失败:", error);
    }
  });
};

// ---- 集群别名(AI 助手按别名识别集群)----
// 只有系统管理员能编辑(属于 Agent 管理,后端同样校验);按登录账号判断,不依赖 AI 服务是否启用
const { isAdmin, can } = usePermission();
// 和 master func_manager/db_api.py 的校验保持一致
const ALIAS_MAX_COUNT = 20;
const ALIAS_MAX_LENGTH = 64;
const ALIAS_TIP =
  "企业微信 AI 助手按别名识别用户说的是哪个集群（例如「beta 昆仑」），一个集群可以有多个别名，不能和其它集群的名称或别名重复。";
const ALIAS_RULE_TIP = `比较时忽略大小写、空格和 - _ . 符号，例如「beta 昆仑」和「Beta-昆仑」算同一个别名；最多 ${ALIAS_MAX_COUNT} 个，每个不超过 ${ALIAS_MAX_LENGTH} 个字符。中文别名在提问里原样出现就算提到了这个集群，不要用「测试」「生产」这类日常用词。`;
const aliasDialogVisible = ref(false);
const aliasLoading = ref(false);
// el-input-tag 点清空后给的是 undefined
const aliasForm = reactive<{ env: string; aliases?: string[] }>({
  env: "",
  aliases: []
});

const handleEditAliases = (row: AgentData) => {
  aliasForm.env = row.key;
  aliasForm.aliases = [...row.aliases];
  aliasDialogVisible.value = true;
};

const submitAliases = async () => {
  const aliases = aliasForm.aliases ?? [];
  aliasLoading.value = true;
  try {
    const res = await updateAgentAliases(aliasForm.env, aliases);
    const dropped = aliases.length - res.aliases.length;
    ElMessage.success(
      dropped > 0
        ? `更新成功，已忽略 ${dropped} 个重复或与集群名相同的别名`
        : "更新成功"
    );
    aliasDialogVisible.value = false;
    await getAgentData();
  } catch (error) {
    // 失败原因(比如和其它集群重复)已由请求拦截器提示,弹窗保留方便修改
    console.error("更新别名失败:", error);
  } finally {
    aliasLoading.value = false;
  }
};

// 更新对话框
const updateDialogVisible = ref(false);
const updateForm = reactive({
  env: "",
  image_tag: ""
});
const updateLoading = ref(false);

// 处理更新操作
const handleUpdate = (row: AgentData) => {
  updateForm.env = row.key;
  updateForm.image_tag = "";
  updateDialogVisible.value = true;
};

// 提交更新
const submitUpdate = async () => {
  if (!updateForm.image_tag) {
    ElMessage.warning("请输入镜像标签");
    return;
  }

  updateLoading.value = true;
  try {
    const res = await updateAgentImage(updateForm.env, updateForm.image_tag);
    if (res.success) {
      message(transformI18n(res.message), {
        type: "success"
      });
      updateDialogVisible.value = false;
      await getAgentData();
    } else {
      message(res.message || res.error || "更新失败", {
        type: "error"
      });
    }
  } finally {
    updateLoading.value = false;
  }
};

// 重启失败的原因,没有则返回空串(重启接口 200 也可能带逐个 Deployment 的失败原因)
const restartFailure = (res: AgentOpResult) =>
  res.error_list?.[0]?.reason ||
  (res.success === false ? res.message || res.error || "重启失败" : "");

// 删除安装记录：只删控制端历史，不影响集群里正在运行的 Agent；正在执行的安装任务不会被删除
const handleDeleteInstallRecord = async (row: AgentData) => {
  try {
    await ElMessageBox.confirm(
      h("div", [
        h("p", `将删除集群 ${row.key} 在控制端的安装记录。`),
        h(
          "p",
          row.online
            ? "这个集群的 Agent 当前在线：删除安装记录不会删除它，但之后「修复」会按新安装处理。"
            : "只删除控制端的历史记录，不会删除集群里正在运行的 Agent；正在执行的安装任务不会被删除。"
        ),
        h("p", "删除后，这个集群的「修复」会按新安装处理。")
      ]),
      "删除安装记录",
      { confirmButtonText: "删除", cancelButtonText: "取消", type: "warning" }
    );
  } catch {
    return; // 取消
  }
  try {
    const result = await agentInstallApi.deleteEnv(row.key);
    if (result.deleted.length) {
      message(`已删除 ${result.deleted.length} 条安装记录`, {
        type: "success"
      });
    } else {
      message("没有可删除的安装记录", { type: "info" });
    }
    if (result.running.length) {
      message(`${result.running.length} 条安装任务正在执行，未删除`, {
        type: "warning"
      });
    }
  } catch (error) {
    message((error as Error).message || "删除安装记录失败", {
      type: "error"
    });
  }
};

// 重启 agent
const handleRestart = async (row: AgentData) => {
  try {
    await ElMessageBox.confirm(
      `确认重启 ${row.key} 的 agent 吗？重启期间该集群的 agent 会短暂离线。`,
      "重启 agent",
      { confirmButtonText: "重启", cancelButtonText: "取消", type: "warning" }
    );
  } catch {
    return; // 取消
  }
  let res: AgentOpResult;
  try {
    res = await restartAgent(row.key);
  } catch {
    return; // 接口出错的提示已由请求拦截器弹出
  }
  const reason = restartFailure(res);
  if (reason) {
    message(reason, { type: "error" });
    return;
  }
  message(`已发起 ${row.key} 的 agent 重启`, { type: "success" });
  await getAgentData();
};

// ---- 勾选与批量操作 ----
const tableRef = ref<TableInstance>();
const selectedRows = ref<AgentData[]>([]);
// 离线的 agent 收不到指令(master 会直接拒绝),不能勾选
const isSelectable = (row: AgentData) => row.online;
const handleSelectionChange = (rows: AgentData[]) => {
  selectedRows.value = rows;
};

type BatchFailure = { env: string; reason: string };

// 接口出错时的原因:master 拒绝返回 { error },网络异常取 message
const errorReason = (error: any): string =>
  error?.response?.data?.error ||
  error?.response?.data?.message ||
  error?.message ||
  "未知错误";

// 并发执行并收集失败项:task 返回失败原因,返回空表示成功
const runBatch = async (
  rows: AgentData[],
  task: (row: AgentData) => Promise<string | undefined>
) => {
  const results = await Promise.all(
    rows.map(async row => {
      try {
        return { env: row.key, reason: (await task(row)) || "" };
      } catch (error) {
        return { env: row.key, reason: errorReason(error) };
      }
    })
  );
  const failures: BatchFailure[] = results.filter(item => item.reason);
  return { total: rows.length, failures };
};

// 汇总提示:全部成功弹一条消息,有失败的列出每个集群的原因
const reportBatch = (
  title: string,
  total: number,
  failures: BatchFailure[]
) => {
  if (!failures.length) {
    message(`${title}：${total} 个 agent 已全部提交`, { type: "success" });
    return;
  }
  ElMessageBox.alert(
    h("div", [
      h(
        "p",
        `${title}：成功 ${total - failures.length} 个，失败 ${failures.length} 个`
      ),
      ...failures.map(item =>
        h(
          "p",
          { style: "margin-top: 6px; color: var(--el-color-danger)" },
          `${item.env}：${item.reason}`
        )
      )
    ]),
    "部分 agent 操作失败",
    { type: "warning", confirmButtonText: "知道了" }
  ).catch(() => {});
};

// 批量更新对话框:目标在打开时固定下来,避免表格刷新后勾选变化
const batchTargets = ref<AgentData[]>([]);
const batchUpdateDialogVisible = ref(false);
const batchUpdateForm = reactive({ image_tag: "" });
const batchUpdateLoading = ref(false);

const handleBatchUpdate = () => {
  if (!selectedRows.value.length) return;
  batchTargets.value = [...selectedRows.value];
  batchUpdateForm.image_tag = "";
  batchUpdateDialogVisible.value = true;
};

const submitBatchUpdate = async () => {
  const imageTag = batchUpdateForm.image_tag.trim();
  if (!imageTag) {
    ElMessage.warning("请输入镜像标签");
    return;
  }

  batchUpdateLoading.value = true;
  try {
    const { total, failures } = await runBatch(
      batchTargets.value,
      async row => {
        const res = await updateAgentImage(row.key, imageTag, { silent: true });
        return res.success === false
          ? res.message || res.error || "更新失败"
          : undefined;
      }
    );
    batchUpdateDialogVisible.value = false;
    reportBatch(`批量更新镜像（${imageTag}）`, total, failures);
    tableRef.value?.clearSelection();
    await getAgentData();
  } finally {
    batchUpdateLoading.value = false;
  }
};

// 批量重启
const handleBatchRestart = async () => {
  const targets = [...selectedRows.value];
  if (!targets.length) return;
  try {
    await ElMessageBox.confirm(
      h("div", [
        h(
          "p",
          `确认重启以下 ${targets.length} 个 agent 吗？重启期间这些集群的 agent 会短暂离线。`
        ),
        h(
          "div",
          {
            style:
              "max-height: 160px; margin-top: 8px; overflow-y: auto; line-height: 1.8"
          },
          targets.map(row => row.key).join("、")
        )
      ]),
      "批量重启 agent",
      { confirmButtonText: "重启", cancelButtonText: "取消", type: "warning" }
    );
  } catch {
    return; // 取消
  }

  const { total, failures } = await runBatch(targets, async row => {
    const res = await restartAgent(row.key, { silent: true });
    return restartFailure(res) || undefined;
  });
  reportBatch("批量重启", total, failures);
  tableRef.value?.clearSelection();
  await getAgentData();
};

// 页面加载时获取数据
onMounted(() => {
  getAgentData();
});
</script>

<style scoped>
/* .search-section {
  margin-bottom: 16px;
} */

.search-section {
  padding: 16px;
  border-radius: 8px;
}

/* 「清理重复组件」外面包了一层 span（禁用时也能显示原因），间距照相邻按钮 */
.batch-dedupe {
  display: inline-block;
  margin-left: 12px;
}

/* 表头不换行：各列的最小宽度都按表头文字算过（table-layout.ts） */
.agent-table :deep(th.el-table__cell > .cell) {
  white-space: nowrap;
}

/* 版本号：点开是更新、重启菜单 */
.version-trigger {
  font-variant-numeric: tabular-nums;
}

.warning-box {
  padding: 10px 15px;
  margin: 10px 0;
  font-size: 14px;
  color: #5f5f5f;
  background-color: #fff9ed;
  border-left: 4px solid #e6a23c;
  border-radius: 4px;
}

.warning-box p {
  margin: 8px 0;
  line-height: 1.5;
}

.ai-connection-cell {
  display: flex;
  gap: 10px;
  align-items: center;
  justify-content: center;
}

/* 手动上传的 kubeconfig 显示 context 名：列宽有上限，太长的省略（悬停提示里有全名） */
.ai-connection-cell .el-tag {
  min-width: 0;
}

.ai-connection-cell :deep(.el-tag__content) {
  overflow: hidden;
  text-overflow: ellipsis;
}

.ai-connection-cell .el-button {
  flex-shrink: 0;
}

.ai-connection-header {
  display: inline-flex;
  gap: 4px;
  align-items: center;
}

.ai-connection-header__hint {
  cursor: help;
}

.ai-connection-tip {
  max-width: 280px;
  line-height: 1.6;
}

.muted {
  color: var(--el-text-color-secondary);
}

/* K8S + 别名 */
.k8s-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.k8s-cell__name {
  overflow: hidden;
  font-weight: 500;
  line-height: 1.4;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.k8s-cell__aliases {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  align-items: center;
  min-width: 0;
}

/* 状态 + 心跳 */
.status-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  align-items: center;
}

.status-cell__heartbeat {
  max-width: 100%;
  overflow: hidden;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 组件列 */
.component-header {
  display: inline-flex;
  gap: 6px;
  align-items: center;
}

.component-header__hint {
  cursor: help;
}

.component-tip {
  max-width: 280px;
  line-height: 1.6;
}

.component-cell {
  padding-left: 8px;
  border-left: 3px solid transparent;
  cursor: pointer;
}

.component-cell.is-success {
  border-left-color: var(--el-color-success);
}

.component-cell.is-warning {
  border-left-color: var(--el-color-warning);
}

.component-cell.is-error {
  border-left-color: var(--el-color-danger);
}

.component-cell__summary {
  font-size: 12px;
  font-weight: 500;
  color: var(--el-text-color-regular);
}

.component-cell__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 4px;
}

.component-chip {
  padding: 0 5px;
  font-size: 11px;
  line-height: 18px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-light);
  border-radius: 8px;
}

.component-chip b {
  font-weight: 600;
}

.component-chip.is-success {
  color: var(--el-color-success);
  background: var(--el-color-success-light-9);
}

.component-chip.is-warning {
  color: var(--el-color-warning);
  background: var(--el-color-warning-light-9);
}

.component-chip.is-error {
  color: var(--el-color-danger);
  background: var(--el-color-danger-light-9);
}

.component-chip.is-skipped {
  color: var(--el-color-info);
  background: var(--el-color-info-light-9);
}

.component-popover {
  max-height: 420px;
  overflow-y: auto;
}

.component-popover__head {
  display: flex;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 4px;
  font-weight: 600;
}

.component-popover__empty {
  padding: 16px 0;
  color: var(--el-text-color-secondary);
}

.component-popover__footer {
  display: flex;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
  padding-top: 8px;
  margin-top: 4px;
  border-top: 1px solid var(--el-border-color-lighter);
}

.component-row {
  padding: 8px 0;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.component-row:last-of-type {
  border-bottom: 0;
}

.component-row__title {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

.component-row__name {
  font-size: 13px;
  font-weight: 600;
}

.component-row__clean {
  margin-left: auto;
}

.component-row__meta {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.component-row__message {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--el-text-color-secondary);
  word-break: break-word;
}

/* 采集 + 管控：开关一行，说明一行 */
.collect-cell,
.admission-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
  align-items: flex-start;
  min-width: 0;
}

.collect-cell__line,
.admission-cell__line {
  display: flex;
  gap: 8px;
  align-items: center;
}

.collect-cell__state,
.admission-cell__state {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.collect-cell__meta,
.admission-cell__meta {
  display: flex;
  gap: 6px;
  align-items: center;
  max-width: 100%;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.collect-cell__meta > span,
.admission-cell__meta > span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.form-tip {
  margin-left: 8px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.alias-cell {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  align-items: center;
}

.alias-tip {
  font-size: 13px;
  line-height: 1.6;
  color: var(--el-text-color-secondary);
}

.alias-tip p {
  margin: 4px 0;
}

.batch-targets {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  max-height: 120px;
  overflow-y: auto;
}
</style>
