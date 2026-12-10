<script setup lang="ts">
import { computed } from "vue";
import { Delete, Plus } from "@element-plus/icons-vue";
import {
  type HeaderOpsForm,
  HEADER_OPS,
  HEADER_OP_META,
  HEADER_SIDES,
  HEADER_SIDE_META,
  emptyHeaderRow
} from "../headerOps";

defineOptions({ name: "IstioHeaderOpsEditor" });

/** 请求头 / 响应头的修改:每侧一组行,每行选 set / add / remove。规则上、转发目标上共用;转换和校验见 headerOps.ts */
const model = defineModel<HeaderOpsForm>({ required: true });
const props = defineProps<{
  /** 本组的集群变量名;给了才显示变量的用法(值里写 ${名称},下发时代入各集群的值) */
  varNames?: string[] | null;
}>();

const varHint = computed(() => {
  const names = props.varNames;
  if (!names) return "";
  return names.length ? `本组变量:${names.join("、")}` : "本组还没有变量";
});

/** 表单不认识的字段(原样保留) */
const keptText = computed(() => {
  const kept: Record<string, any> = { ...model.value.rest };
  for (const side of HEADER_SIDES) {
    if (Object.keys(model.value.sideRest[side]).length)
      kept[side] = model.value.sideRest[side];
  }
  return Object.keys(kept).length ? JSON.stringify(kept) : "";
});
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
        <el-input
          v-if="row.op !== 'remove'"
          v-model="row.value"
          class="value"
          type="textarea"
          :autosize="{ minRows: 1, maxRows: 4 }"
          resize="none"
          placeholder="值"
          @keydown.enter.prevent
        />
        <span v-else class="value no-value">删除这个头,不用填值</span>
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
    <div v-if="varHint" class="kept">
      值里可以写
      <code>${名称}</code>
      引用集群变量,下发到哪个集群就代入它在「集群变量」(列表页)里的值。{{
        varHint
      }}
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

.remove {
  flex: none;
  margin-top: 8px;
}

.kept {
  margin-top: 6px;
  word-break: break-all;
}

.kept code {
  font-family: Consolas, Monaco, monospace;
  color: var(--el-text-color-regular);
}
</style>
