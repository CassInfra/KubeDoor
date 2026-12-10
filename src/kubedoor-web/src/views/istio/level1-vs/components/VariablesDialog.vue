<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ElMessageBox } from "element-plus";
import { Delete, Plus } from "@element-plus/icons-vue";
import { message } from "@/utils/message";
import { type IstioGroupCluster, saveIstioVariables } from "@/api/istio";
import { ENV_TYPE_LABEL, ENV_TYPE_TAG, suggestReplace } from "../utils";
import { variableNameIssue, variableValueIssue } from "../headerOps";

defineOptions({ name: "IstioVariablesDialog" });

/**
 * 集群变量:组里每个集群一套 {名称: 值}。规则的 Header 修改里写 ${名称},下发到哪个集群就代入它的值,
 * 组标准还是一份(如 CSP 里允许嵌入的域名,测试和生产不一样)。只有能做组级修改的账号能改。
 */
const props = defineProps<{
  groupId: number;
  groupName: string;
  /** 组里的集群(含各自的变量) */
  clusters: IstioGroupCluster[];
  /** 变量被哪些 VirtualService 引用:{名称: [命名空间/名称]}(组标准的 Header 修改里用到的) */
  usage: Record<string, string[]>;
  canManage: boolean;
}>();
const emit = defineEmits<{ (e: "saved"): void }>();
const visible = defineModel<boolean>({ default: false });

interface VarRow {
  key: number;
  name: string;
  /** 集群 → 值;空的算没设置 */
  values: Record<string, string>;
}

const rows = ref<VarRow[]>([]);
const saving = ref(false);
const copy = ref({ from: "", to: "", find: "", replace: "" });
let nextKey = 0;

const newRow = (name = ""): VarRow => ({
  key: nextKey++,
  name,
  values: Object.fromEntries(props.clusters.map(c => [c.k8s_name, ""]))
});

watch(
  visible,
  open => {
    if (!open) return;
    const names = new Set<string>();
    for (const c of props.clusters)
      Object.keys(c.variables ?? {}).forEach(n => names.add(n));
    rows.value = [...names].sort().map(name => {
      const row = newRow(name);
      for (const c of props.clusters)
        row.values[c.k8s_name] = c.variables?.[name] ?? "";
      return row;
    });
    if (!rows.value.length && props.canManage) rows.value.push(newRow());
    copy.value = { from: "", to: "", find: "", replace: "" };
  },
  { immediate: true }
);

watch(
  () => [copy.value.from, copy.value.to],
  ([from, to]) => {
    if (from && to) Object.assign(copy.value, suggestReplace(from, to));
  }
);

const usedBy = (row: VarRow) => props.usage[row.name.trim()] ?? [];

/** 被引用、这个集群却没填:用到它的 VirtualService 在这个集群「缺少变量」,不能下发 */
const missing = (row: VarRow, k8s: string) =>
  !!usedBy(row).length && !(row.values[k8s] ?? "").trim();

/** 把一个集群的值复制到另一个集群,复制时把集群标识换掉(如 penglai → kunlun) */
function copyValues() {
  const { from, to, find, replace } = copy.value;
  let count = 0;
  for (const row of rows.value) {
    const value = (row.values[from] ?? "").trim();
    if (!value) continue;
    row.values[to] = find ? value.split(find).join(replace) : value;
    count += 1;
  }
  message(
    count ? `已复制 ${count} 个变量到 ${to},请核对` : `${from} 还没有填值`,
    { type: count ? "success" : "warning" }
  );
}

/** 表格 → 要保存的内容;有问题返回提示 */
function build(): Record<string, Record<string, string>> | string {
  const result: Record<string, Record<string, string>> = Object.fromEntries(
    props.clusters.map(c => [c.k8s_name, {}])
  );
  const seen = new Set<string>();
  for (const [index, row] of rows.value.entries()) {
    const name = row.name.trim();
    const values = props.clusters.map(c => [
      c.k8s_name,
      (row.values[c.k8s_name] ?? "").replace(/\s*[\r\n]+\s*/g, " ").trim()
    ]);
    if (!name && values.every(([, v]) => !v)) continue; // 空行
    if (!name) return `第 ${index + 1} 行没填变量名`;
    const nameIssue = variableNameIssue(name);
    if (nameIssue) return `变量名 ${name} ${nameIssue}`;
    if (seen.has(name)) return `变量 ${name} 重复了`;
    seen.add(name);
    for (const [k8s, value] of values) {
      if (!value) continue;
      const issue = variableValueIssue(value);
      if (issue) return `变量 ${name} 在 ${k8s} 的值${issue}`;
      result[k8s][name] = value;
    }
  }
  return result;
}

/** 这次保存会删掉(或清空)、还在被引用的变量:[变量(集群):引用它的 VirtualService] */
function brokenRefs(next: Record<string, Record<string, string>>) {
  const broken: string[] = [];
  for (const [name, users] of Object.entries(props.usage)) {
    if (!users.length) continue;
    const clusters = props.clusters
      .filter(c => c.variables?.[name] && !next[c.k8s_name]?.[name])
      .map(c => c.k8s_name);
    if (clusters.length)
      broken.push(`${name}(${clusters.join("、")}):${users.join("、")}`);
  }
  return broken;
}

async function save() {
  const variables = build();
  if (typeof variables === "string") {
    message(variables, { type: "warning" });
    return;
  }
  const broken = brokenRefs(variables);
  if (broken.length) {
    await ElMessageBox.confirm(
      `这些变量还在被引用,删掉或清空后,用到它的 VirtualService 在对应集群会「缺少变量」、不能下发:${broken.join(";")}。继续保存?`,
      "变量还在被引用",
      { type: "warning" }
    );
  }
  saving.value = true;
  try {
    const res = await saveIstioVariables(props.groupId, variables);
    message(res.msg || "已保存", { type: "success" });
    emit("saved");
    visible.value = false;
  } finally {
    saving.value = false;
  }
}

const columnCount = computed(
  () => props.clusters.length + 2 + (props.canManage ? 1 : 0)
);
</script>

<template>
  <el-dialog
    v-model="visible"
    :title="`集群变量 · ${groupName}`"
    width="1100px"
    top="6vh"
    :close-on-click-modal="false"
    class="istio-vars-dialog"
  >
    <div class="intro">
      规则的 Header 修改里写
      <code>${名称}</code>,下发到哪个集群就代入它在这里的值,组标准还是一份。
      没设置的集群状态「缺少变量」、不能下发;改了值以后,用到它的 VirtualService
      变成「待下发」,下发后生效。例:变量 <code>mall_origins</code> 测试集群填
      <code>https://mall-test.example.com https://mall-dev.example.com</code
      >,生产集群填 <code>https://mall.example.com</code>,规则里写
      <code>frame-ancestors 'self' ${mall_origins}</code>。
    </div>
    <div class="table-wrap">
      <table class="var-table">
        <thead>
          <tr>
            <th class="col-name">变量名</th>
            <th v-for="c in clusters" :key="c.k8s_name" class="col-value">
              <el-tag
                size="small"
                :type="ENV_TYPE_TAG[c.env_type]"
                disable-transitions
                >{{ ENV_TYPE_LABEL[c.env_type] }}</el-tag
              >
              {{ c.k8s_name }}
            </th>
            <th class="col-used">被引用</th>
            <th v-if="canManage" class="col-op" />
          </tr>
        </thead>
        <tbody>
          <tr v-for="(row, index) in rows" :key="row.key">
            <td>
              <el-input
                v-model="row.name"
                placeholder="如 mall_origins"
                :disabled="!canManage"
              />
            </td>
            <td v-for="c in clusters" :key="c.k8s_name">
              <el-input
                v-model="row.values[c.k8s_name]"
                type="textarea"
                :autosize="{ minRows: 1, maxRows: 4 }"
                resize="none"
                :placeholder="
                  missing(row, c.k8s_name)
                    ? '未设置:用到它的不能下发'
                    : '未设置'
                "
                :class="{ 'is-missing': missing(row, c.k8s_name) }"
                :disabled="!canManage"
                @keydown.enter.prevent
              />
            </td>
            <td class="col-used">
              <el-tooltip
                v-if="usedBy(row).length"
                placement="top"
                :persistent="false"
              >
                <template #content>
                  <div v-for="name in usedBy(row)" :key="name">{{ name }}</div>
                </template>
                <span class="used">{{ usedBy(row).length }} 个</span>
              </el-tooltip>
              <span v-else class="sub">-</span>
            </td>
            <td v-if="canManage" class="col-op">
              <el-button
                link
                type="danger"
                :icon="Delete"
                @click="rows.splice(index, 1)"
              />
            </td>
          </tr>
          <tr v-if="!rows.length">
            <td :colspan="columnCount" class="empty">本组还没有变量</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="canManage" class="actions">
      <el-button :icon="Plus" size="small" @click="rows.push(newRow())"
        >添加变量</el-button
      >
      <template v-if="clusters.length > 1">
        <span class="label copy-label">复制值</span>
        <el-select
          v-model="copy.from"
          size="small"
          placeholder="从集群"
          style="width: 180px"
        >
          <el-option
            v-for="c in clusters"
            :key="c.k8s_name"
            :label="c.k8s_name"
            :value="c.k8s_name"
          />
        </el-select>
        <span class="label">到</span>
        <el-select
          v-model="copy.to"
          size="small"
          placeholder="到集群"
          style="width: 180px"
        >
          <el-option
            v-for="c in clusters.filter(c => c.k8s_name !== copy.from)"
            :key="c.k8s_name"
            :label="c.k8s_name"
            :value="c.k8s_name"
          />
        </el-select>
        <span class="label">把</span>
        <el-input
          v-model="copy.find"
          size="small"
          placeholder="如 penglai"
          style="width: 100px"
        />
        <span class="label">换成</span>
        <el-input
          v-model="copy.replace"
          size="small"
          placeholder="如 kunlun"
          style="width: 100px"
        />
        <el-button
          size="small"
          :disabled="!copy.from || !copy.to || copy.from === copy.to"
          @click="copyValues"
          >复制</el-button
        >
      </template>
    </div>
    <template #footer>
      <el-button @click="visible = false">{{
        canManage ? "取消" : "关闭"
      }}</el-button>
      <el-button v-if="canManage" type="primary" :loading="saving" @click="save"
        >保存</el-button
      >
    </template>
  </el-dialog>
</template>

<style scoped>
.intro {
  margin-bottom: 10px;
  font-size: 12px;
  line-height: 20px;
  color: var(--el-text-color-secondary);
}

.intro code {
  font-family: Consolas, Monaco, monospace;
  color: var(--el-text-color-regular);
}

.table-wrap {
  max-height: 60vh;
  overflow: auto;
}

.var-table {
  width: 100%;
  border-collapse: collapse;
}

.var-table th,
.var-table td {
  padding: 6px 8px;
  vertical-align: top;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.var-table th {
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-regular);
  text-align: left;
  white-space: nowrap;
  background: var(--el-fill-color-light);
}

.col-name {
  width: 200px;
}

.col-value {
  min-width: 240px;
}

.col-used {
  width: 70px;
  line-height: 32px;
  text-align: center;
  white-space: nowrap;
}

.col-op {
  width: 36px;
  line-height: 32px;
}

.used {
  color: var(--el-color-primary);
  cursor: default;
}

.sub,
.empty {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.empty {
  padding: 16px;
  text-align: center;
}

.is-missing :deep(.el-textarea__inner) {
  box-shadow: 0 0 0 1px var(--el-color-danger) inset;
}

.actions {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-top: 10px;
}

.label {
  flex: none;
  font-size: 13px;
  color: var(--el-text-color-regular);
}

.copy-label {
  margin-left: 12px;
}
</style>
