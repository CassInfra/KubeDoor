<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import { aiApi, type AISession, type AISessionOrigin } from "@/api/ai";
import { normalizeAITags, sessionTagLabel } from "@/api/aiQuality";

const props = defineProps<{
  /** 管理员全量视图：列表和搜索要带 all=1 */
  all?: boolean;
  /** 对话还是外部 MCP 调用记录（跟着对话框左下角的「查看 MCP 请求」），由服务端过滤 */
  origin?: AISessionOrigin;
  /** 用户名（小写）→ 姓名，用来在列表里显示姓名、按姓名搜索 */
  userNames?: Record<string, string>;
  /** 当前登录人的姓名，非管理员视图里也用来显示“姓名” */
  currentName?: string;
  /** 当前登录人的工号，用来识别全量视图里哪条是自己的会话 */
  currentUsername?: string;
}>();
const visible = defineModel<boolean>({ default: false });

const MAX_EXPORT = 50;
const loading = ref(false);
const searching = ref(false);
const exporting = ref(false);
const query = ref("");
const baseSessions = ref<AISession[]>([]);
const searchResults = ref<AISession[]>([]);
const selected = ref<string[]>([]);

const startOfDay = (value: Date) => {
  const date = new Date(value);
  date.setHours(0, 0, 0, 0);
  return date;
};
const endOfDay = (value: Date) => {
  const date = new Date(value);
  date.setHours(23, 59, 59, 999);
  return date;
};
const daysAgoStart = (days: number) => {
  const date = startOfDay(new Date());
  date.setDate(date.getDate() - Math.max(0, days - 1));
  return date;
};
const defaultRange = (): [Date, Date] => [
  daysAgoStart(7),
  endOfDay(new Date())
];
const range = ref<[Date, Date] | null>(defaultRange());

const shortcuts = [
  {
    text: "今天",
    value: () => [startOfDay(new Date()), endOfDay(new Date())]
  },
  {
    text: "昨天",
    value: () => {
      const start = startOfDay(new Date());
      start.setDate(start.getDate() - 1);
      return [start, endOfDay(start)];
    }
  },
  { text: "最近 3 天", value: () => [daysAgoStart(3), endOfDay(new Date())] },
  { text: "最近 7 天", value: () => [daysAgoStart(7), endOfDay(new Date())] },
  { text: "最近 15 天", value: () => [daysAgoStart(15), endOfDay(new Date())] },
  { text: "最近 30 天", value: () => [daysAgoStart(30), endOfDay(new Date())] },
  {
    text: "本周",
    value: () => {
      const start = startOfDay(new Date());
      const day = (start.getDay() + 6) % 7;
      start.setDate(start.getDate() - day);
      return [start, endOfDay(new Date())];
    }
  },
  {
    text: "本月",
    value: () => {
      const start = startOfDay(new Date());
      start.setDate(1);
      return [start, endOfDay(new Date())];
    }
  }
];

const ownerName = (session: AISession) => {
  if (!session.username) return "";
  const key = session.username.toLowerCase();
  return props.userNames?.[key] || session.username;
};
const ownerLabel = (session: AISession) => {
  if (!session.username) return "—";
  if (!props.all) return props.currentName || session.username;
  if (
    props.currentName &&
    props.currentUsername &&
    session.username === props.currentUsername
  )
    return props.currentName;
  return ownerName(session);
};
const timestamp = (value?: string) => {
  if (!value) return "—";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
};
const tagsOf = (session: AISession) =>
  normalizeAITags((session as AISession & { tags?: unknown }).tags);
const matchesQuery = (session: AISession, text: string) => {
  if (!text) return true;
  const haystack = [session.title, session.username, ownerName(session)]
    .filter(Boolean)
    .join("\n")
    .toLowerCase();
  return haystack.includes(text);
};

const filtered = computed(() => {
  const text = query.value.trim().toLowerCase();
  const start = range.value?.[0] ? new Date(range.value[0]).getTime() : null;
  const end = range.value?.[1] ? new Date(range.value[1]).getTime() : null;
  const inRange = (session: AISession) => {
    const value = session.updated_at || session.created_at;
    if (!value) return true;
    const time = new Date(value).getTime();
    if (!Number.isFinite(time)) return true;
    if (start !== null && time < start) return false;
    if (end !== null && time > end) return false;
    return true;
  };
  let rows: AISession[];
  if (!text) {
    rows = baseSessions.value;
  } else {
    const searched = searchResults.value;
    const ids = new Set(searched.map(item => item.id));
    rows = [
      ...searched,
      ...baseSessions.value.filter(
        item => !ids.has(item.id) && matchesQuery(item, text)
      )
    ];
  }
  return rows.filter(inRange).slice(0, MAX_EXPORT);
});

let searchTimer: number | undefined;
let searchGeneration = 0;

async function loadBase() {
  loading.value = true;
  try {
    const result = await aiApi.sessions(
      "",
      !!props.all,
      props.origin || "chat"
    );
    baseSessions.value = result.sessions || [];
  } catch (reason) {
    baseSessions.value = [];
    ElMessage.error(
      reason instanceof Error ? reason.message : "会话列表加载失败"
    );
  } finally {
    loading.value = false;
  }
}

async function runSearch() {
  const text = query.value.trim();
  const generation = ++searchGeneration;
  if (!text) {
    searchResults.value = [];
    searching.value = false;
    return;
  }
  searching.value = true;
  try {
    const result = await aiApi.sessions(
      text,
      !!props.all,
      props.origin || "chat"
    );
    if (generation === searchGeneration)
      searchResults.value = result.sessions || [];
  } catch (reason) {
    if (generation !== searchGeneration) return;
    searchResults.value = [];
    ElMessage.error(reason instanceof Error ? reason.message : "搜索失败");
  } finally {
    if (generation === searchGeneration) searching.value = false;
  }
}

function reset() {
  window.clearTimeout(searchTimer);
  searchGeneration++;
  query.value = "";
  searchResults.value = [];
  baseSessions.value = [];
  selected.value = [];
  range.value = defaultRange();
  void loadBase();
}

watch(visible, value => {
  if (value) reset();
});
watch(
  () => [props.all, props.origin],
  () => {
    if (!visible.value) return;
    searchGeneration++;
    searching.value = false;
    baseSessions.value = [];
    searchResults.value = [];
    selected.value = [];
    void loadBase();
  }
);
watch(query, () => {
  window.clearTimeout(searchTimer);
  searchGeneration++;
  searchTimer = window.setTimeout(() => void runSearch(), 300);
});
watch(filtered, rows => {
  const ids = new Set(rows.map(item => item.id));
  selected.value = selected.value.filter(id => ids.has(id));
});

function onSelectionChange(rows: AISession[]) {
  selected.value = rows.map(item => item.id);
}

async function exportSelected() {
  if (!selected.value.length) {
    ElMessage.warning("请先选择要导出的会话");
    return;
  }
  if (selected.value.length > MAX_EXPORT) {
    ElMessage.warning(`一次最多导出 ${MAX_EXPORT} 个会话`);
    return;
  }
  exporting.value = true;
  try {
    const { blob, filename } = await aiApi.exportSessions(selected.value);
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename;
    anchor.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    ElMessage.success(`已导出 ${selected.value.length} 个会话`);
    visible.value = false;
  } catch (reason) {
    ElMessage.error(
      reason instanceof Error ? reason.message : "导出失败，请稍后重试。"
    );
  } finally {
    exporting.value = false;
  }
}
</script>

<template>
  <el-dialog
    v-model="visible"
    title="导出会话"
    width="min(980px, 94vw)"
    top="6vh"
    append-to-body
    :close-on-click-modal="false"
  >
    <div class="export-toolbar">
      <el-input
        v-model="query"
        class="export-search"
        size="small"
        clearable
        placeholder="搜索标题、内容或姓名"
        aria-label="搜索要导出的会话"
      />
      <el-date-picker
        v-model="range"
        class="export-date"
        type="datetimerange"
        size="small"
        range-separator="至"
        start-placeholder="开始时间"
        end-placeholder="结束时间"
        :shortcuts="shortcuts"
        :clearable="true"
      />
    </div>
    <el-alert
      type="info"
      :closable="false"
      show-icon
      title="默认显示最近 7 天；可以按标题、内容或姓名筛选，勾选后导出，一次最多 50 条。"
    />
    <div v-loading="loading || searching" class="export-table">
      <el-table
        :data="filtered"
        row-key="id"
        size="small"
        max-height="430"
        empty-text="没有符合条件的会话"
        @selection-change="onSelectionChange"
      >
        <el-table-column type="selection" width="42" />
        <el-table-column label="标题" min-width="260" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="export-title">{{ row.title || "新会话" }}</span>
            <el-tag
              v-if="row.deleted_at"
              size="small"
              type="info"
              effect="plain"
              class="export-deleted"
              >已删除</el-tag
            >
          </template>
        </el-table-column>
        <el-table-column label="姓名" width="130" show-overflow-tooltip>
          <template #default="{ row }">
            <span :title="row.username">{{ ownerLabel(row) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="时间" width="160">
          <template #default="{ row }">
            {{ timestamp(row.updated_at || row.created_at) }}
          </template>
        </el-table-column>
        <el-table-column label="标签" min-width="200">
          <template #default="{ row }">
            <template v-if="tagsOf(row).length">
              <el-tag
                v-for="item in tagsOf(row).slice(0, 3)"
                :key="item.tag"
                size="small"
                effect="plain"
                class="export-tag"
                >{{ sessionTagLabel(item.tag) }}</el-tag
              >
              <span v-if="tagsOf(row).length > 3" class="export-more"
                >+{{ tagsOf(row).length - 3 }}</span
              >
            </template>
            <span v-else class="export-empty">—</span>
          </template>
        </el-table-column>
      </el-table>
    </div>
    <template #footer>
      <div class="export-footer">
        <span class="export-count"
          >已选 {{ selected.length }} / {{ MAX_EXPORT }}</span
        >
        <el-button @click="visible = false">取消</el-button>
        <el-button
          type="primary"
          :loading="exporting"
          :disabled="!selected.length || loading || searching || exporting"
          @click="exportSelected"
          >导出选中</el-button
        >
      </div>
    </template>
  </el-dialog>
</template>

<style scoped lang="scss">
.export-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  margin-bottom: 12px;
}

.export-search {
  flex: 1 1 220px;
  max-width: 300px;
}

.export-date {
  flex: 1 1 360px;
  max-width: 430px;
}

.export-table {
  margin-top: 12px;
}

.export-title {
  font-weight: 500;
  color: var(--el-text-color-primary);
}

.export-deleted {
  margin-left: 6px;
}

.export-tag {
  margin-right: 6px;
}

.export-more,
.export-empty {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.export-footer {
  display: flex;
  gap: 10px;
  align-items: center;
  justify-content: flex-end;
}

.export-count {
  margin-right: auto;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

@media (width <= 760px) {
  .export-search,
  .export-date {
    flex-basis: 100%;
    max-width: none;
  }
}
</style>
