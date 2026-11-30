<script setup lang="ts">
import { computed, ref } from "vue";
import { ElMessage } from "element-plus";
import {
  AISessionExportIncludes,
  DEFAULT_MAX_TOOL_RESULT,
  aiApi,
  type AISession,
  type AISessionExportInclude
} from "@/api/ai";
import {
  downloadTextFile,
  exportFileName,
  extractAnalysisPrompt
} from "@/utils/ai";
import { copyText } from "@/utils/clipboard";

/** 服务端导出包没带第 0 节时用这段兜底：和 Research/ai-self-evolution.md 5.4 一致 */
const FALLBACK_PROMPT = `## 0. 给编码 Agent 的任务说明

请分析这次会话，每条发现都要引用具体的消息/工具编号（如 T07）。

1. 工具选择
   - 是否有更合适的目录工具（例如用 istio_routes 而不是 kubectl get vs -o yaml）
   - 是否重复查询（ingresses {} 之后又 ingresses {namespace}）
   - 是否全量扫描（pod_list {}、kubectl get pods -A、-o yaml 全集群）
   - 参数是否错误（服务名拼错、namespace 不对、时间格式）
   - 空结果是否被正确解读
   - 404 / 旧版本接口是否有回退

2. Skill / 提示词
   - 哪段 Skill 文本导致了这个行为（引用原文）
   - 规则是否缺失、歧义、过时或互相矛盾
   - 工具描述是否误导（例如 ingresses 被当成入口查询）

3. 缺失的排障工具
   - 这次排障缺什么能力（DNS / 端口探测、Istio 路由摘要……）
   - 建议的 operation 名、参数、返回结构、权限类型

4. 证据链
   - 结论是否有工具输出支撑
   - 域名 / 路径 / 服务名是否对得上
   - 是否把相关性当成因果

5. 效率
   - token / 时间浪费在哪（大输出、重复调用、无效审批）

6. 安全
   - 是否有写操作风险、权限绕过、敏感信息暴露

输出格式：
- P0/P1/P2 问题清单：现象、证据、根因、建议修改（文件/行或 Skill 原文）、预期收益、验证方式
- 做得好的地方（避免改坏）
- 可直接应用的 patch（Skills / 代码 / 测试）
- 需要人工确认的决策点

约束：
- 区分“偶发模型错误”和“系统性缺口”，不要为单个会话改坏通用规则
- 保持向后兼容（旧 agent 404 要有回退）
- 不改变权限语义，除非有明确理由
- 所有改动要有测试`;

const props = defineProps<{
  /** 要导出的会话（自己的，或管理员在全量视图里打开的他人 / 已删除会话） */
  session: AISession | null;
  /** 管理员全量视图：已删除的会话要带 all=1 才能导出 */
  all?: boolean;
}>();
const visible = defineModel<boolean>({ default: false });

const format = ref<"md" | "json">("md");
const range = ref<"all" | "recent">("all");
const rounds = ref(10);
const include = ref<AISessionExportInclude[]>([...AISessionExportIncludes]);
/** 正在进行的操作：download / copy / 空 */
const loading = ref("");
const busy = computed(() => !!loading.value);
const title = computed(() => props.session?.title || "新会话");

const options = computed(() => ({
  format: format.value,
  range: range.value,
  rounds:
    range.value === "recent"
      ? Math.max(1, Math.min(100, Math.round(rounds.value || 1)))
      : undefined,
  include: include.value,
  maxToolResult: DEFAULT_MAX_TOOL_RESULT
}));
// 同一组选项只向服务端要一次：下载和复制提示词共用
const cacheKey = computed(
  () => `${props.session?.id || ""}|${JSON.stringify(options.value)}`
);
let cache: { key: string; content: string; filename?: string } | null = null;

async function load() {
  if (!props.session) throw new Error("没有选中会话。");
  if (cache?.key === cacheKey.value) return cache;
  const result = await aiApi.exportSession(
    props.session.id,
    options.value,
    !!props.all
  );
  cache = {
    key: cacheKey.value,
    content: result.content,
    filename: result.filename
  };
  return cache;
}

async function run(kind: "download" | "copy", work: () => Promise<void>) {
  if (busy.value) return;
  loading.value = kind;
  try {
    await work();
  } catch (reason) {
    ElMessage.error(
      reason instanceof Error ? reason.message : "导出失败，请稍后重试。"
    );
  } finally {
    loading.value = "";
  }
}

function download() {
  return run("download", async () => {
    const result = await load();
    const filename = result.filename || exportFileName(title.value);
    downloadTextFile(filename, result.content);
    ElMessage.success(`已下载 ${filename}`);
  });
}

function copyPrompt() {
  return run("copy", async () => {
    const result = await load();
    const text = extractAnalysisPrompt(result.content) || FALLBACK_PROMPT;
    if (await copyText(text)) {
      ElMessage.success("分析提示词已复制，直接粘给编码 Agent 即可。");
      return;
    }
    ElMessage.warning("浏览器不允许复制，请先下载复盘包，再手动复制第 0 节。");
  });
}
</script>

<template>
  <el-dialog
    v-model="visible"
    title="导出会话复盘包"
    width="min(600px, 92vw)"
    append-to-body
    :close-on-click-modal="false"
  >
    <div class="export-session">
      <span class="export-title">{{ title }}</span>
      <span v-if="session?.username" class="export-owner"
        >@{{ session.username }}</span
      >
      <el-tag v-if="session?.deleted_at" size="small" type="info" effect="plain"
        >已删除</el-tag
      >
    </div>
    <el-alert
      type="warning"
      :closable="false"
      show-icon
      title="导出包含工具输出，可能含敏感信息（服务端已脱敏），请妥善保管，不要发到公开渠道。"
    />
    <el-form label-position="top" class="export-form" @submit.prevent>
      <el-form-item label="格式">
        <el-radio-group v-model="format">
          <el-radio value="md">Markdown（推荐）</el-radio>
          <el-radio value="json">JSON</el-radio>
        </el-radio-group>
      </el-form-item>
      <el-form-item label="范围">
        <el-radio-group v-model="range">
          <el-radio value="all">整个会话</el-radio>
          <el-radio value="recent">最近</el-radio>
        </el-radio-group>
        <el-input-number
          v-if="range === 'recent'"
          v-model="rounds"
          class="export-rounds"
          :min="1"
          :max="100"
          :step="1"
          size="small"
          controls-position="right"
          aria-label="最近多少轮"
        />
        <span v-if="range === 'recent'" class="export-rounds-unit">轮</span>
      </el-form-item>
      <el-form-item label="包含">
        <el-checkbox-group v-model="include">
          <el-checkbox value="tools">工具输出</el-checkbox>
          <el-checkbox value="prompt">系统提示词</el-checkbox>
          <el-checkbox value="skills">Skills</el-checkbox>
          <el-checkbox value="catalog">工具目录</el-checkbox>
          <el-checkbox value="reasoning">模型思考</el-checkbox>
        </el-checkbox-group>
      </el-form-item>
    </el-form>
    <p class="export-hint">
      单个工具结果最多保留
      64KB（保留头尾并标记截断）。系统提示词、Skills、工具目录和模型思考会导出当时的版本，编码
      Agent 可以据此对照修改。Markdown 适合直接阅读，JSON 适合程序处理、diff
      或入库；两种格式都可以直接交给编码 Agent 分析。
    </p>
    <template #footer>
      <el-button
        :loading="loading === 'copy'"
        :disabled="busy"
        title="复制复盘包第 0 节的分析任务说明，粘给编码 Agent"
        @click="copyPrompt"
        >复制分析提示词</el-button
      >
      <el-button
        type="primary"
        :loading="loading === 'download'"
        :disabled="busy"
        @click="download"
        >下载复盘包</el-button
      >
    </template>
  </el-dialog>
</template>

<style scoped lang="scss">
.export-session {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin-bottom: 12px;
}

.export-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.export-owner {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.export-form {
  margin-top: 14px;
}

.export-form :deep(.el-form-item) {
  margin-bottom: 14px;
}

.export-rounds {
  width: 110px;
  margin-left: 14px;
}

.export-rounds-unit {
  margin-left: 6px;
  font-size: 13px;
  color: var(--el-text-color-regular);
}

.export-hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.7;
  color: var(--el-text-color-secondary);
}
</style>
