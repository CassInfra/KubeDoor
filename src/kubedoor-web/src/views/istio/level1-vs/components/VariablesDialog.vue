<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ElMessageBox } from "element-plus";
import { Delete, Plus } from "@element-plus/icons-vue";
import { message } from "@/utils/message";
import {
  type IstioVariables,
  getIstioVariables,
  saveIstioVariables
} from "@/api/istio";
import { ENV_TYPE_LABEL, ENV_TYPE_TAG, suggestReplace } from "../utils";
import { variableNameIssue, variableValueIssue } from "../headerOps";

defineOptions({ name: "IstioVariablesDialog" });

/**
 * 集群变量:组里每个集群一套 {名称: 值}。规则的 Header 修改里写 ${名称},下发到哪个集群就代入它的值,
 * 组标准还是一份(如 CSP 里允许嵌入的域名,测试和生产不一样)。
 * 一个变量一块,块里一行一个集群(集群多也不会横向滚动)。矩阵页只读查看,VirtualService 详情页里编辑;
 * 能不能改还要看组级修改权限(组内每个集群都有「Istio 修改」)。
 */
const props = defineProps<{
  groupId: number;
  groupName: string;
  /** 在这里编辑(VirtualService 详情页);矩阵页只读查看 */
  editable: boolean;
  /** 当前 VirtualService 用到的变量:标出来、排在前面 */
  focus?: string[];
}>();
const emit = defineEmits<{ (e: "saved"): void }>();
const visible = defineModel<boolean>({ default: false });

interface VarRow {
  key: number;
  name: string;
  /** 集群 → 值;空的算没设置 */
  values: Record<string, string>;
}

const loading = ref(false);
const saving = ref(false);
const data = ref<IstioVariables>({
  clusters: [],
  usage: {},
  can_manage: false
});
const rows = ref<VarRow[]>([]);
const copy = ref({ from: "", to: "", find: "", replace: "" });
let nextKey = 0;

const clusters = computed(() => data.value.clusters);
const canEdit = computed(() => props.editable && data.value.can_manage);
const focusSet = computed(() => new Set(props.focus ?? []));

const newRow = (name = ""): VarRow => ({
  key: nextKey++,
  name,
  values: Object.fromEntries(clusters.value.map(c => [c.k8s_name, ""]))
});

async function load() {
  loading.value = true;
  try {
    const res = await getIstioVariables(props.groupId);
    data.value = res.data;
  } finally {
    loading.value = false;
  }
  const names = new Set<string>();
  for (const c of clusters.value)
    Object.keys(c.variables ?? {}).forEach(n => names.add(n));
  // 当前 VirtualService 用到的排在前面
  const sorted = [...names].sort(
    (a, b) =>
      Number(focusSet.value.has(b)) - Number(focusSet.value.has(a)) ||
      a.localeCompare(b)
  );
  rows.value = sorted.map(name => {
    const row = newRow(name);
    for (const c of clusters.value)
      row.values[c.k8s_name] = c.variables?.[name] ?? "";
    return row;
  });
  copy.value = { from: "", to: "", find: "", replace: "" };
}

watch(
  visible,
  open => {
    if (open) load();
  },
  { immediate: true }
);

watch(
  () => [copy.value.from, copy.value.to],
  ([from, to]) => {
    if (from && to) Object.assign(copy.value, suggestReplace(from, to));
  }
);

const usedBy = (row: VarRow) => data.value.usage[row.name.trim()] ?? [];

/** 被引用、这个集群却没填:用到它的 VirtualService 在这个集群「缺少变量」,不能下发 */
const missing = (row: VarRow, k8s: string) =>
  !!usedBy(row).length && !(row.values[k8s] ?? "").trim();

function addRow() {
  rows.value.push(newRow());
}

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

/** 编辑的内容 → 要保存的 {集群: {名称: 值}};有问题返回提示 */
function build(): Record<string, Record<string, string>> | string {
  const result: Record<string, Record<string, string>> = Object.fromEntries(
    clusters.value.map(c => [c.k8s_name, {}])
  );
  const seen = new Set<string>();
  for (const [index, row] of rows.value.entries()) {
    const name = row.name.trim();
    const values = clusters.value.map(c => [
      c.k8s_name,
      (row.values[c.k8s_name] ?? "").replace(/\s*[\r\n]+\s*/g, " ").trim()
    ]);
    if (!name && values.every(([, v]) => !v)) continue; // 空的块
    if (!name) return `第 ${index + 1} 个变量没填名称`;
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
  for (const [name, users] of Object.entries(data.value.usage)) {
    if (!users.length) continue;
    const gone = clusters.value
      .filter(c => c.variables?.[name] && !next[c.k8s_name]?.[name])
      .map(c => c.k8s_name);
    if (gone.length)
      broken.push(`${name}(${gone.join("、")}):${users.join("、")}`);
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
</script>

<template>
  <el-dialog
    v-model="visible"
    :title="`集群变量 · ${groupName}`"
    width="1000px"
    top="5vh"
    :close-on-click-modal="false"
    class="istio-vars-dialog"
  >
    <div class="intro">
      规则的 Header 修改里写
      <code>${名称}</code
      >,下发到哪个集群就代入它在这里的值,组标准还是一份;本组所有 VirtualService
      共用。没设置的集群状态「缺少变量」、不能下发;改了值以后,用到它的
      VirtualService 变成「待下发」。例:变量
      <code>mall_origins</code>,测试集群填
      <code>https://mall-test.example.com https://mall-dev.example.com</code
      >,生产集群填 <code>https://mall.example.com</code>,规则里写
      <code>frame-ancestors 'self' ${mall_origins}</code>。
    </div>
    <el-alert
      v-if="!canEdit && !loading"
      type="info"
      :closable="false"
      show-icon
      class="mb-2"
      :title="
        editable
          ? '只能查看:改变量要组内每个集群都有「Istio 修改」权限'
          : '这里只能查看;要增删改,到 VirtualService 详情页的「集群变量」里编辑'
      "
    />
    <div v-loading="loading" class="var-list">
      <div v-for="(row, index) in rows" :key="row.key" class="var-card">
        <div class="var-head">
          <el-input
            v-if="canEdit"
            v-model="row.name"
            placeholder="变量名,如 mall_origins"
            class="var-name"
          />
          <code v-else class="var-name-text">{{ "${" + row.name + "}" }}</code>
          <el-tag
            v-if="focusSet.has(row.name.trim())"
            size="small"
            disable-transitions
            >本 VirtualService 在用</el-tag
          >
          <el-tooltip
            v-if="usedBy(row).length"
            placement="top"
            :persistent="false"
          >
            <template #content>
              <div v-for="name in usedBy(row)" :key="name">{{ name }}</div>
            </template>
            <span class="used"
              >被 {{ usedBy(row).length }} 个 VirtualService 引用</span
            >
          </el-tooltip>
          <span v-else class="sub">没有被引用</span>
          <div class="spacer" />
          <el-button
            v-if="canEdit"
            link
            type="danger"
            :icon="Delete"
            @click="rows.splice(index, 1)"
            >删除</el-button
          >
        </div>
        <div v-for="c in clusters" :key="c.k8s_name" class="var-row">
          <span class="var-cluster" :title="c.k8s_name">
            <el-tag
              size="small"
              :type="ENV_TYPE_TAG[c.env_type]"
              disable-transitions
              >{{ ENV_TYPE_LABEL[c.env_type] }}</el-tag
            >
            {{ c.k8s_name }}
          </span>
          <el-input
            v-if="canEdit"
            v-model="row.values[c.k8s_name]"
            type="textarea"
            :autosize="{ minRows: 1, maxRows: 4 }"
            resize="none"
            :placeholder="
              missing(row, c.k8s_name)
                ? '未设置:用到它的 VirtualService 在这个集群不能下发'
                : '未设置'
            "
            :class="['var-value', { 'is-missing': missing(row, c.k8s_name) }]"
            @keydown.enter.prevent
          />
          <span
            v-else
            :class="[
              'var-text',
              {
                unset: !row.values[c.k8s_name],
                'is-missing': missing(row, c.k8s_name)
              }
            ]"
            >{{
              row.values[c.k8s_name] ||
              (missing(row, c.k8s_name)
                ? "未设置(用到它的 VirtualService 在这个集群不能下发)"
                : "未设置")
            }}</span
          >
        </div>
      </div>
      <el-empty
        v-if="!loading && !rows.length"
        :image-size="60"
        :description="
          canEdit ? '本组还没有变量,点下面的「添加变量」' : '本组还没有变量'
        "
      />
    </div>
    <div v-if="canEdit" class="actions">
      <el-button :icon="Plus" size="small" @click="addRow">添加变量</el-button>
      <template v-if="clusters.length > 1">
        <span class="label copy-label">复制值</span>
        <el-select
          v-model="copy.from"
          size="small"
          placeholder="从集群"
          style="width: 190px"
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
          style="width: 190px"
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
        canEdit ? "取消" : "关闭"
      }}</el-button>
      <el-button v-if="canEdit" type="primary" :loading="saving" @click="save"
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

.intro code,
.var-name-text {
  font-family: Consolas, Monaco, monospace;
  color: var(--el-text-color-regular);
}

.var-list {
  min-height: 120px;
  max-height: 62vh;
  overflow-y: auto;
}

.var-card {
  padding: 8px 12px 10px;
  margin-bottom: 10px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 4px;
}

.var-head {
  display: flex;
  gap: 10px;
  align-items: center;
  margin-bottom: 6px;
}

.var-name {
  width: 240px;
}

.var-name-text {
  font-size: 14px;
  font-weight: 600;
}

.spacer {
  flex: 1;
}

.used {
  font-size: 12px;
  color: var(--el-color-primary);
  cursor: default;
}

.sub {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.var-row {
  display: flex;
  gap: 10px;
  align-items: flex-start;
  margin-top: 6px;
}

.var-cluster {
  display: flex;
  flex: none;
  gap: 4px;
  align-items: center;
  width: 240px;
  overflow: hidden;
  font-size: 13px;
  line-height: 32px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.var-value {
  flex: 1;
  min-width: 0;
}

.var-text {
  flex: 1;
  min-width: 0;
  font-family: Consolas, Monaco, monospace;
  font-size: 13px;
  line-height: 32px;
  word-break: break-all;
}

.var-text.unset {
  font-family: inherit;
  color: var(--el-text-color-placeholder);
}

.var-text.is-missing {
  color: var(--el-color-danger);
}

.var-value.is-missing :deep(.el-textarea__inner) {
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
