<script setup lang="ts">
import { computed, nextTick } from "vue";
import { Collection, Delete, Plus } from "@element-plus/icons-vue";
import type { EnvType } from "@/api/istio";
import { ENV_TYPE_LABEL } from "../utils";
import {
  type HeaderOpsForm,
  type HeaderRow,
  type VariableOption,
  HEADER_OPS,
  HEADER_OP_META,
  HEADER_SIDES,
  HEADER_SIDE_META,
  emptyHeaderRow,
  insertText,
  varToken
} from "../headerOps";

defineOptions({ name: "IstioHeaderOpsEditor" });

/** 请求头 / 响应头的修改:每侧一组行,每行选 set / add / remove。规则上、转发目标上共用;转换和校验见 headerOps.ts */
const model = defineModel<HeaderOpsForm>({ required: true });
const props = defineProps<{
  /** 集群变量和各集群的值;给了才在值的右边显示「插入变量」(值里写 ${名称},下发时代入各集群的值) */
  variables?: VariableOption<EnvType>[] | null;
}>();
const emit = defineEmits<{
  /** 点了菜单里的「管理集群变量」 */
  (e: "manage-vars"): void;
}>();

/** 表单不认识的字段(原样保留) */
const keptText = computed(() => {
  const kept: Record<string, any> = { ...model.value.rest };
  for (const side of HEADER_SIDES) {
    if (Object.keys(model.value.sideRest[side]).length)
      kept[side] = model.value.sideRest[side];
  }
  return Object.keys(kept).length ? JSON.stringify(kept) : "";
});

/** 每行值的输入框:插入变量时取光标位置 */
const valueInputs = new WeakMap<HeaderRow, any>();
function bindInput(row: HeaderRow, input: unknown) {
  if (input) valueInputs.set(row, input);
  else valueInputs.delete(row);
}

/** 把 ${名称} 插到光标处(没点过输入框就接在末尾),插入后光标放在它后面 */
async function insertVar(row: HeaderRow, name: string) {
  const textarea: HTMLTextAreaElement | undefined =
    valueInputs.get(row)?.textarea;
  const text = row.value ?? "";
  const start = textarea?.selectionStart ?? text.length;
  const end = textarea?.selectionEnd ?? start;
  const { value, caret } = insertText(text, start, end, varToken(name));
  row.value = value;
  await nextTick();
  textarea?.focus();
  textarea?.setSelectionRange(caret, caret);
}

function onVarCommand(
  row: HeaderRow,
  command: { insert?: string; manage?: boolean }
) {
  if (command.insert) insertVar(row, command.insert);
  else if (command.manage) emit("manage-vars");
}
</script>

<template>
  <div class="header-ops">
    <div v-for="side in HEADER_SIDES" :key="side" class="side">
      <div class="side-head">
        <span class="side-label">{{ HEADER_SIDE_META[side].label }}</span>
        <span class="desc">{{ HEADER_SIDE_META[side].desc }}</span>
        <span v-if="!model[side].length" class="desc">· 不修改</span>
        <el-button
          link
          type="primary"
          size="small"
          :icon="Plus"
          class="add"
          @click="model[side].push(emptyHeaderRow())"
          >添加</el-button
        >
      </div>
      <div v-for="(row, index) in model[side]" :key="index" class="row">
        <el-select v-model="row.op" class="op">
          <el-option
            v-for="op in HEADER_OPS"
            :key="op"
            :label="HEADER_OP_META[op].label"
            :value="op"
          >
            <span>{{ HEADER_OP_META[op].label }}</span>
            <span class="op-desc">{{ HEADER_OP_META[op].desc }}</span>
          </el-option>
        </el-select>
        <el-input
          v-model="row.name"
          class="name"
          placeholder="头名,如 X-Forwarded-Proto"
        />
        <template v-if="row.op !== 'remove'">
          <el-input
            :ref="input => bindInput(row, input)"
            v-model="row.value"
            class="value"
            type="textarea"
            :autosize="{ minRows: 1, maxRows: 4 }"
            resize="none"
            placeholder="值"
            @keydown.enter.prevent
          />
          <el-dropdown
            v-if="variables"
            trigger="click"
            placement="bottom-end"
            :persistent="false"
            class="insert"
            @command="command => onVarCommand(row, command)"
          >
            <el-button
              link
              type="primary"
              :icon="Collection"
              title="插入集群变量"
            />
            <template #dropdown>
              <el-dropdown-menu>
                <li class="var-menu-title" role="presentation">
                  插入集群变量(悬停看各集群的值)
                </li>
                <el-dropdown-item
                  v-for="v in variables"
                  :key="v.name"
                  :command="{ insert: v.name }"
                >
                  <el-tooltip placement="left" :persistent="false">
                    <template #content>
                      <div class="var-tip">
                        <div
                          v-for="item in v.values"
                          :key="item.k8s_name"
                          class="var-tip-row"
                        >
                          <span class="var-tip-cluster"
                            >{{ ENV_TYPE_LABEL[item.env_type] }}
                            {{ item.k8s_name }}</span
                          >
                          <span :class="{ unset: !item.value }">{{
                            item.value || "未设置"
                          }}</span>
                        </div>
                      </div>
                    </template>
                    <span class="var-item">{{ varToken(v.name) }}</span>
                  </el-tooltip>
                </el-dropdown-item>
                <el-dropdown-item v-if="!variables.length" disabled
                  >本组还没有集群变量</el-dropdown-item
                >
                <el-dropdown-item divided :command="{ manage: true }"
                  >管理集群变量…</el-dropdown-item
                >
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </template>
        <template v-else>
          <span class="value no-value">删除这个头,不用填值</span>
          <span v-if="variables" class="insert" />
        </template>
        <el-button
          link
          type="danger"
          :icon="Delete"
          class="remove"
          @click="model[side].splice(index, 1)"
        />
      </div>
    </div>
    <div v-if="keptText" class="kept">保留的其他字段:{{ keptText }}</div>
    <div v-if="variables" class="kept">
      值里可以写
      <code>${名称}</code>
      引用集群变量(点值右边的图标插入),下发到哪个集群就代入该集群的值;变量在
      VirtualService 详情页的「集群变量」里管理。
    </div>
  </div>
</template>

<style scoped>
.header-ops {
  width: 100%;
  padding: 6px 12px 8px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 4px;
}

.side + .side {
  margin-top: 8px;
}

.side-head {
  display: flex;
  gap: 8px;
  align-items: center;
  line-height: 24px;
}

.side-label {
  font-size: 13px;
  font-weight: 600;
}

.desc,
.op-desc,
.kept {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.op-desc {
  margin-left: 10px;
}

.add {
  margin-left: auto;
}

.row {
  display: flex;
  gap: 8px;
  align-items: flex-start;
  margin-top: 6px;
}

.op {
  flex: none;
  width: 130px;
}

.name {
  flex: none;
  width: 240px;
}

.value {
  flex: 1;
  min-width: 0;
}

.no-value {
  font-size: 12px;
  line-height: 32px;
  color: var(--el-text-color-placeholder);
}

.insert {
  flex: none;
  width: 18px;
  margin-top: 8px;
}

.remove {
  flex: none;
  margin-top: 8px;
}

.kept {
  margin-top: 6px;
  word-break: break-all;
}

.kept code,
.var-item {
  font-family: Consolas, Monaco, monospace;
}

.kept code {
  color: var(--el-text-color-regular);
}

.var-menu-title {
  padding: 2px 16px 6px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

/* 整个菜单项都能触发提示 */
.var-item {
  flex: 1;
  padding: 5px 16px;
  margin: -5px -16px;
}

.var-tip {
  max-width: 520px;
  font-size: 12px;
  line-height: 18px;
}

.var-tip-row {
  display: flex;
  gap: 8px;
  word-break: break-all;
}

.var-tip-row + .var-tip-row {
  margin-top: 4px;
}

.var-tip-cluster {
  flex: none;
  opacity: 0.75;
}

.var-tip-row .unset {
  opacity: 0.6;
}
</style>
