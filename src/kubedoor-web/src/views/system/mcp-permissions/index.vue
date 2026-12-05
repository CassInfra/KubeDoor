<template>
  <div class="system-mcp-permissions">
    <el-alert type="info" :closable="false" class="mb-3">
      <template #title>
        <ul class="intro">
          <li>
            这张表只管外部 MCP(Claude Desktop、Cursor
            等)的调用,和「人员和AI权限与审批」互不影响。先看账号在该集群的权限:没有集群权限的账号,MCP
            连集群都看不到;有权限再看这一行的勾选。
          </li>
          <li>
            三列保持「只读 ⊆ 读写 ⊆
            管理员」,勾选时自动联动;取消「管理员」列等于关闭这个类别,所有人(包括系统管理员)都不能用。
          </li>
          <li>
            「审批」勾上后,MCP 调用会返回待批准动作和浏览器链接,用同一个账号在
            Web 里批准后才执行;不勾就直接执行。
          </li>
          <li>Skill 按账号的全局角色查表(技能不绑定集群)。</li>
        </ul>
      </template>
    </el-alert>

    <el-card v-loading="loading" class="mb-3">
      <template #header>
        <div class="card-header">
          <div>
            <span class="card-title">MCP 工具权限与审批</span>
            <span v-if="data" class="sub-text ml-2">{{ updatedText }}</span>
          </div>
          <div>
            <el-button :disabled="!data || isDefault" @click="restoreDefaults">
              恢复默认
            </el-button>
            <el-button
              type="primary"
              :disabled="!dirty"
              :loading="saving"
              @click="save"
            >
              保存
            </el-button>
          </div>
        </div>
      </template>

      <el-table
        :data="rows"
        row-key="key"
        border
        :span-method="spanMethod"
        class="policy-table"
      >
        <el-table-column
          label="大类"
          prop="categoryName"
          width="110"
          align="center"
        />
        <el-table-column label="工具类别" min-width="320">
          <template #default="{ row }">
            <div class="op-name">{{ row.name }}</div>
            <div class="sub-text">{{ row.desc }}</div>
          </template>
        </el-table-column>
        <el-table-column
          v-for="level in PERMISSION_LEVELS"
          :key="level"
          :label="PERM_LABELS[level]"
          width="80"
          align="center"
        >
          <template #default="{ row }">
            <el-checkbox
              v-if="form.tools[row.key]"
              :model-value="form.tools[row.key][level]"
              @update:model-value="value => onLevelChange(row, level, !!value)"
            />
          </template>
        </el-table-column>
        <el-table-column width="90" align="center">
          <template #header>
            <span>审批</span>
            <el-tooltip
              content="MCP 调用这一类工具前,是否要同一个账号在浏览器里批准"
              placement="top"
              popper-class="permission-hint"
            >
              <el-icon class="hint-icon"><QuestionFilled /></el-icon>
            </el-tooltip>
          </template>
          <template #default="{ row }">
            <el-checkbox
              v-if="form.tools[row.key]"
              v-model="form.tools[row.key].approval"
            />
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-card v-loading="loading" class="mb-3">
      <template #header>
        <div class="card-header">
          <div>
            <span class="card-title">MCP Skill 权限</span>
            <span class="sub-text ml-2">
              按账号的全局角色查表;取消后该角色在 MCP 里读不到这个 Skill。
            </span>
          </div>
        </div>
      </template>

      <el-table :data="data?.definitions.skills ?? []" row-key="key" border>
        <el-table-column label="Skill" min-width="240">
          <template #default="{ row }">
            <div class="op-name">{{ row.name }}</div>
            <div class="sub-text">{{ row.desc }}</div>
          </template>
        </el-table-column>
        <el-table-column
          v-for="level in PERMISSION_LEVELS"
          :key="level"
          :label="PERM_LABELS[level]"
          width="90"
          align="center"
        >
          <template #default="{ row }">
            <el-checkbox
              v-if="form.skills[row.key]"
              :model-value="form.skills[row.key][level]"
              @update:model-value="
                value => onSkillLevelChange(row, level, !!value)
              "
            />
          </template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { ElMessageBox } from "element-plus";
import { QuestionFilled } from "@element-plus/icons-vue";
import dayjs from "dayjs";
import { message } from "@/utils/message";
import {
  type McpPermissionPolicyData,
  type McpPermissionSkill,
  type McpPermissionTool,
  type McpPolicyValue,
  getMcpPermissionPolicy,
  saveMcpPermissionPolicy
} from "@/api/system";
import {
  PERMISSION_LEVELS,
  PERM_LABELS,
  type PermissionLevel,
  linkLevels
} from "@/utils/permission";

defineOptions({ name: "SystemMcpPermissions" });

const loading = ref(false);
const saving = ref(false);
const data = ref<McpPermissionPolicyData | null>(null);
const form = ref<McpPolicyValue>({ tools: {}, skills: {} });

const clone = (value: McpPolicyValue): McpPolicyValue =>
  JSON.parse(JSON.stringify(value));

const categoryName = computed(() => {
  const map = new Map(
    (data.value?.definitions.categories ?? []).map(item => [
      item.key,
      item.name
    ])
  );
  return (key: string) => map.get(key) ?? key;
});

/** 按后端给的顺序展示;大类相同的行排在一起 */
const rows = computed(() =>
  (data.value?.definitions.tools ?? []).map(item => ({
    ...item,
    categoryName: categoryName.value(item.category)
  }))
);

/** 分组列合并同一大类的单元格 */
function spanMethod({
  row,
  rowIndex,
  columnIndex
}: {
  row: McpPermissionTool;
  rowIndex: number;
  columnIndex: number;
}) {
  if (columnIndex !== 0) return;
  const list = rows.value;
  if (rowIndex > 0 && list[rowIndex - 1].category === row.category) {
    return { rowspan: 0, colspan: 0 };
  }
  let span = 1;
  while (list[rowIndex + span]?.category === row.category) span++;
  return { rowspan: span, colspan: 1 };
}

const dirty = computed(
  () => !!data.value && !sameMcpPolicy(form.value, data.value.policy)
);
const isDefault = computed(
  () => !!data.value && sameMcpPolicy(form.value, data.value.defaults)
);
const updatedText = computed(() => {
  const value = data.value;
  if (!value?.updated_at) return "还没修改过,当前是出厂默认值";
  const at = dayjs(value.updated_at).format("YYYY-MM-DD HH:mm:ss");
  return `最后修改:${value.updated_by || "-"} · ${at}`;
});

function sameMcpPolicy(a: McpPolicyValue, b: McpPolicyValue) {
  const toolKeys = new Set([...Object.keys(a.tools), ...Object.keys(b.tools)]);
  for (const key of toolKeys) {
    const x = a.tools[key];
    const y = b.tools[key];
    if (!x || !y) return false;
    if (
      x.read !== y.read ||
      x.rw !== y.rw ||
      x.admin !== y.admin ||
      x.approval !== y.approval
    )
      return false;
  }
  const skillKeys = new Set([
    ...Object.keys(a.skills),
    ...Object.keys(b.skills)
  ]);
  for (const key of skillKeys) {
    const x = a.skills[key];
    const y = b.skills[key];
    if (!x || !y) return false;
    if (x.read !== y.read || x.rw !== y.rw || x.admin !== y.admin) return false;
  }
  return true;
}

function apply(value: McpPermissionPolicyData) {
  data.value = value;
  form.value = clone(value.policy);
}

async function load() {
  loading.value = true;
  try {
    const res = await getMcpPermissionPolicy();
    if (res?.success) apply(res.data);
  } catch {
    // 错误提示由 http 统一弹出
  } finally {
    loading.value = false;
  }
}

/** 勾选联动;取消「管理员」列等于全站关闭这个类别,先确认 */
async function onLevelChange(
  row: McpPermissionTool,
  level: PermissionLevel,
  checked: boolean
) {
  const op = form.value.tools[row.key];
  if (!op) return;
  const before = { read: op.read, rw: op.rw, admin: op.admin };
  // 先改,界面和数据保持一致;不确认时再改回来
  Object.assign(op, linkLevels(before, level, checked));
  if (level !== "admin" || checked) return;
  try {
    await ElMessageBox.confirm(
      `取消「管理员」列后,所有人(包括系统管理员)都不能通过 MCP 执行「${row.name}」,相当于全站关闭这个类别。确定吗?`,
      "关闭类别",
      {
        type: "warning",
        confirmButtonText: "确定关闭",
        cancelButtonText: "保留"
      }
    );
  } catch {
    Object.assign(op, before);
  }
}

function onSkillLevelChange(
  row: McpPermissionSkill,
  level: PermissionLevel,
  checked: boolean
) {
  const op = form.value.skills[row.key];
  if (!op) return;
  Object.assign(op, linkLevels(op, level, checked));
}

async function restoreDefaults() {
  if (!data.value) return;
  try {
    await ElMessageBox.confirm(
      "把 MCP 工具表和 Skill 表都改回出厂默认值,点「保存」后才生效。",
      "恢复默认",
      { type: "warning" }
    );
  } catch {
    return;
  }
  form.value = clone(data.value.defaults);
}

async function save() {
  if (!dirty.value) return;
  saving.value = true;
  try {
    const res = await saveMcpPermissionPolicy(form.value);
    if (!res?.success) {
      message(res?.message || "保存失败", { type: "error" });
      return;
    }
    if (res.data?.definitions) apply(res.data);
    else await load();
    message("已保存,立即生效", { type: "success" });
  } catch {
    // 校验失败等错误由 http 统一弹出后端的提示
  } finally {
    saving.value = false;
  }
}

onMounted(load);
</script>

<style lang="scss" scoped>
.system-mcp-permissions {
  padding: 4px;
}

.intro {
  padding-left: 16px;
  margin: 0;
  line-height: 1.7;
  list-style: disc;
}

.card-header {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
}

.card-title {
  font-weight: 600;
}

.sub-text {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.op-name {
  display: flex;
  gap: 4px;
  align-items: center;
}

.hint-icon {
  margin-left: 2px;
  color: var(--el-text-color-secondary);
  vertical-align: -2px;
  cursor: help;
}
</style>
