<script setup lang="ts">
import {
  computed,
  defineAsyncComponent,
  h as vnode,
  onMounted,
  reactive,
  ref,
  watch
} from "vue";
import { useRoute, useRouter } from "vue-router";
import { refDebounced } from "@vueuse/core";
import { ElMessageBox } from "element-plus";
import {
  ArrowDown,
  Clock,
  Collection,
  Hide,
  Plus,
  Refresh,
  Setting,
  Warning
} from "@element-plus/icons-vue";
import { message } from "@/utils/message";
import { useIstioPermission } from "./useIstioPermission";
import {
  type ApplyItem,
  type CellStatus,
  type IstioGroup,
  type IstioGroupList,
  type IstioMatrix,
  type MatrixRow,
  collectIstio,
  deleteIstioLiveVS,
  getIstioGroups,
  getIstioMatrix,
  ignoreIstioVS,
  removeIstioVSCluster,
  resetIstioVS
} from "@/api/istio";
import {
  COVERAGE_LABEL,
  ENV_TYPE_LABEL,
  ENV_TYPE_TAG,
  STATUS_META,
  conflictText,
  formatTime
} from "./utils";
import {
  type SearchEntry,
  highlightParts,
  matchesAll,
  ruleHits,
  searchEntry,
  searchTerms
} from "./search";

defineOptions({ name: "Level1VirtualService" });

// 弹窗按需加载:对比、下发、查看现状里有 Monaco,不放进首屏
const GroupDialog = defineAsyncComponent(
  () => import("./components/GroupDialog.vue")
);
const CompareDialog = defineAsyncComponent(
  () => import("./components/CompareDialog.vue")
);
const ImportDialog = defineAsyncComponent(
  () => import("./components/ImportDialog.vue")
);
const BindDialog = defineAsyncComponent(
  () => import("./components/BindDialog.vue")
);
const ApplyDialog = defineAsyncComponent(
  () => import("./components/ApplyDialog.vue")
);
const HostsDialog = defineAsyncComponent(
  () => import("./components/HostsDialog.vue")
);
const VSDialog = defineAsyncComponent(
  () => import("./components/VSDialog.vue")
);
const IgnoredDialog = defineAsyncComponent(
  () => import("./components/IgnoredDialog.vue")
);
const LiveDialog = defineAsyncComponent(
  () => import("./components/LiveDialog.vue")
);
const VariablesDialog = defineAsyncComponent(
  () => import("./components/VariablesDialog.vue")
);

const route = useRoute();
const router = useRouter();
/** 本页的 path:离场动画期间 route 已经是新页面的,这时不再改地址栏、不再按 query 切换组 */
const selfPath = route.path;
const { clusterCan, groupCan } = useIstioPermission();

const GROUP_KEY = "kubedoor-istio-group";
const groupList = ref<IstioGroupList>({ groups: [] });
const groupId = ref<number | null>(null);
const matrix = ref<IstioMatrix | null>(null);
const loading = ref(false);
const collecting = ref(false);
const keyword = ref("");
const filter = ref("all");
const shownClusters = ref<string[]>([]);
/** 勾选的行只记行标识,刷新数据后从当前数据里取(表格保留勾选,但给出的是刷新前的旧行对象) */
const selectedKeys = ref<string[]>([]);

const FILTERS = [
  { value: "all", label: "全部" },
  { value: "problem", label: "需要处理" },
  { value: "conflict", label: "与其他组冲突" },
  { value: "unmanaged", label: "未纳管" },
  { value: "inconsistent", label: "各集群规则不一致" },
  { value: "lint", label: "规范问题" },
  { value: "domain", label: "域名冲突" },
  { value: "test_only", label: "只在测试环境" },
  { value: "prod_only", label: "只在生产环境" }
];
const ACTION_STATUSES = [
  "pending",
  "diff",
  "missing",
  "incomplete",
  "novars",
  "unbound"
];
/** 状态图例:「不部署」的格子不显示状态,图例里不列 */
const LEGEND = (Object.keys(STATUS_META) as CellStatus[]).filter(
  status => status !== "none"
);

const group = computed(() => matrix.value?.group ?? null);
const clusters = computed(() => group.value?.clusters ?? []);
/** 组级修改:组、组标准、忽略 / 纳入、纳管、同步(组内每个集群都要有「Istio 修改」权限) */
const canManage = computed(() => groupCan(group.value));
/** 集群级修改:下发、删除集群里的 VirtualService、刷新现状(只看目标集群) */
const canIstio = (k8s: string) =>
  clusterCan(clusters.value.find(c => c.k8s_name === k8s));
/** 本组里有「Istio 修改」权限的集群 */
const istioClusters = computed(() => clusters.value.filter(c => clusterCan(c)));
/** 组管理入口:至少一个集群有「Istio 修改」权限;建组 / 改组时后端再按新旧成员检查 */
const canGroupAdmin = computed(() =>
  (groupList.value.clusters ?? []).some(c => clusterCan(c))
);
const visibleClusters = computed(() =>
  clusters.value.filter(c => shownClusters.value.includes(c.k8s_name))
);
const rows = computed(() => matrix.value?.rows ?? []);
const gatewayOptions = computed(() =>
  Array.from(new Set(rows.value.flatMap(r => r.gateways))).sort()
);
/** 每个集群里属于本组的 VS 个数(现状里有的) */
const groupCount = computed(() => {
  const counts: Record<string, number> = {};
  for (const row of rows.value) {
    for (const [k8s, cell] of Object.entries(row.cells)) {
      if (cell.in_cluster) counts[k8s] = (counts[k8s] ?? 0) + 1;
    }
  }
  return counts;
});

function needsAction(row: MatrixRow) {
  if (row.conflicts.length) return true;
  if (row.vs_id === null) return row.versions.length > 1;
  return Object.values(row.cells).some(c => ACTION_STATUSES.includes(c.status));
}

/** 停止输入 200ms 后才按关键字过滤:VS 多时每按一个键都重新匹配全部规则内容、重绘表格,输入会卡 */
const debouncedKeyword = refDebounced(keyword, 200);
const terms = computed(() => searchTerms(debouncedKeyword.value));
/** 每行的搜索内容(名称、各集群 hosts、规则内容),矩阵刷新时算一次 */
const searchIndex = computed(() => {
  const index = new Map<string, SearchEntry>();
  for (const row of rows.value) {
    const hosts = Object.values(row.cells).flatMap(c => c.hosts);
    index.set(
      rowKey(row),
      searchEntry([rowKey(row), ...hosts], row.search_lines ?? [])
    );
  }
  return index;
});

const filteredRows = computed(() => {
  return rows.value.filter(row => {
    if (filter.value === "problem" && !needsAction(row)) return false;
    if (filter.value === "conflict" && !row.conflicts.length) return false;
    if (filter.value === "unmanaged" && row.vs_id !== null) return false;
    if (filter.value === "inconsistent" && row.versions.length <= 1)
      return false;
    if (filter.value === "lint" && !row.lint.length) return false;
    if (filter.value === "domain" && !row.domain_issues.length) return false;
    if (
      ["test_only", "prod_only"].includes(filter.value) &&
      row.coverage !== filter.value
    ) {
      return false;
    }
    if (!terms.value.length) return true;
    const entry = searchIndex.value.get(rowKey(row));
    return !!entry && matchesAll(entry, terms.value);
  });
});

/** 搜索时各行规则内容里命中的行,显示在名称下面,看得出是哪里搜到的 */
const ruleHitLines = computed(() => {
  const hits = new Map<string, string[]>();
  if (!terms.value.length) return hits;
  for (const row of filteredRows.value) {
    const entry = searchIndex.value.get(rowKey(row));
    const lines = entry ? ruleHits(entry, terms.value) : [];
    if (lines.length) hits.set(rowKey(row), lines);
  }
  return hits;
});
function hitsOf(row: MatrixRow) {
  return ruleHitLines.value.get(rowKey(row)) ?? [];
}

const selectedRows = computed(() => {
  const keys = new Set(selectedKeys.value);
  return rows.value.filter(row => keys.has(rowKey(row)));
});

function onSelectionChange(selected: MatrixRow[]) {
  selectedKeys.value = selected.map(rowKey);
}

const summary = computed(() => ({
  total: rows.value.length,
  managed: rows.value.filter(r => r.vs_id !== null).length,
  problem: rows.value.filter(needsAction).length,
  lint: rows.value.filter(r => r.lint.length).length,
  domain: rows.value.filter(r => r.domain_issues.length).length,
  conflict: rows.value.filter(r => r.conflicts.length).length,
  ignored: matrix.value?.stats.ignored ?? 0
}));

/** 和其他组冲突的行底色标红 */
function rowClass({ row }: { row: MatrixRow }) {
  return row.conflicts.length ? "row-conflict" : "";
}

// ---------------------------------------------------------------- 加载
async function loadGroups(prefer?: number | null) {
  const res = await getIstioGroups();
  groupList.value = res.data;
  const ids = res.data.groups.map(g => g.id);
  const wanted = [
    prefer,
    Number(route.query.group),
    Number(localStorage.getItem(GROUP_KEY))
  ];
  groupId.value = wanted.find(id => id && ids.includes(id)) ?? ids[0] ?? null;
}

type MatrixRequest = ReturnType<typeof getIstioMatrix>;
/** 矩阵请求序号:切组、刷新时先发出的请求晚回来,不覆盖新的结果 */
let matrixSeq = 0;

/** 重新取当前组的矩阵(刷新按钮、弹窗操作完成后都绑的它,不带参数:事件参数不会被当成下面的 prefetched) */
function loadMatrix() {
  return fetchMatrix();
}

/** prefetched:打开页面时和组列表同时发出的静默矩阵请求(组列表核对过这个组还在才传进来) */
async function fetchMatrix(prefetched?: MatrixRequest) {
  const seq = ++matrixSeq;
  if (groupId.value === null) {
    matrix.value = null;
    loading.value = false;
    return;
  }
  const id = groupId.value;
  loading.value = true;
  try {
    const early = prefetched ? await prefetched.catch(() => null) : null;
    // 等待期间切了组或又刷新了一次:这次的结果已经过时
    if (seq !== matrixSeq) return;
    // 预取是静默的:失败时按原来的方式再取一次,出错照常提示
    const res = early ?? (await getIstioMatrix(id));
    if (seq !== matrixSeq) return;
    const previous = new Set(
      matrix.value?.group.clusters.map(c => c.k8s_name) ?? []
    );
    matrix.value = res.data;
    const names = res.data.group.clusters.map(c => c.k8s_name);
    // 新加入组的集群默认显示;已隐藏的保持隐藏
    shownClusters.value = names.filter(
      name => !previous.has(name) || shownClusters.value.includes(name)
    );
  } finally {
    // 有更新的请求时由它结束加载状态
    if (seq === matrixSeq) loading.value = false;
  }
}

async function selectGroup(id: number | null, prefetched?: MatrixRequest) {
  groupId.value = id;
  if (id !== null) {
    localStorage.setItem(GROUP_KEY, String(id));
    if (route.path === selfPath) {
      router.replace({ query: { ...route.query, group: String(id) } });
    }
  }
  matrix.value = null;
  // 表格跟着矩阵一起重建,原来的勾选已经不在了,记下的勾选也清掉(以前切组会重建整个页面)
  selectedKeys.value = [];
  await fetchMatrix(prefetched);
}

async function onGroupSaved(id: number | null) {
  await loadGroups(id);
  await selectGroup(groupId.value);
}

async function collect() {
  if (groupId.value === null) return;
  collecting.value = true;
  try {
    // 只刷新有权限的集群(全部有权限时不传,按全组)
    const targets = istioClusters.value.map(c => c.k8s_name);
    const res = await collectIstio(
      groupId.value,
      targets.length < clusters.value.length ? targets : undefined
    );
    const failed = res.data.filter(r => !r.success);
    const ok = res.data.filter(r => r.success);
    const done = ok
      .map(
        r =>
          `${r.k8s_name} ${r.count} 个(本组 ${r.group_count},忽略 ${r.ignored_count})`
      )
      .join(",");
    if (failed.length) {
      message(
        `已采集 ${done || "0 个集群"};失败:${failed.map(f => `${f.k8s_name}(${f.error})`).join(";")}`,
        { type: "warning", duration: 8000 }
      );
    } else {
      message(`已采集 ${done}`, { type: "success", duration: 5000 });
    }
    await loadMatrix();
  } finally {
    collecting.value = false;
  }
}

// ---------------------------------------------------------------- 对话框
const groupDialog = ref(false);
const vsDialog = ref(false);
const ignoredDialog = ref(false);

/**
 * 弹窗第一次打开时才挂载(组件和其中的 Monaco 跟着按需加载),之后保持挂载,关闭动画和里面的状态照旧。
 * 弹窗都在 watch(visible, …, { immediate: true }) 里初始化,挂载时已经是打开状态也会照常加载;
 * 对比弹窗沿用原来的 v-if="compare.row"(第一次打开时才有 row)
 */
const opened = reactive({
  group: false,
  vs: false,
  ignored: false,
  import: false,
  bind: false,
  apply: false,
  hosts: false,
  live: false,
  vars: false
});

function openGroupDialog() {
  opened.group = true;
  groupDialog.value = true;
}

/** 集群变量:Header 修改的值里写 ${名称},各集群代入自己的值;这里只读,在 VirtualService 详情页编辑 */
const varsDialog = ref(false);
function openVariables() {
  opened.vars = true;
  varsDialog.value = true;
}

/** 工具栏「更多」菜单 */
function onMore(command: string) {
  const selected = selectedRows.value;
  if (command === "ignored") openIgnored();
  else if (command === "vars") openVariables();
  else if (command === "import")
    openImport(selected.filter(r => r.vs_id === null));
  else if (command === "bind") openBind(selected);
  else if (command === "apply") applySelected();
  else if (command === "ignore") ignoreRows(selected);
}

function openVSDialog() {
  opened.vs = true;
  vsDialog.value = true;
}

function openIgnored() {
  opened.ignored = true;
  ignoredDialog.value = true;
}

const compare = ref({
  visible: false,
  row: null as MatrixRow | null,
  left: "",
  right: ""
});
function openCompare(row: MatrixRow, k8s?: string) {
  const present = clusters.value
    .filter(c => row.cells[c.k8s_name]?.in_cluster)
    .map(c => c.k8s_name);
  let left: string;
  let right: string;
  if (row.vs_id !== null) {
    const target = k8s ?? present[0] ?? clusters.value[0]?.k8s_name;
    left = row.cells[target]?.bound ? `standard@${target}` : "standard";
    right = `cluster@${target}`;
  } else {
    const base = row.versions[0]?.clusters[0] ?? present[0];
    const other =
      k8s && k8s !== base
        ? k8s
        : (row.versions[1]?.clusters[0] ??
          present.find(p => p !== base) ??
          base);
    left = `cluster@${base}`;
    right = `cluster@${other}`;
  }
  compare.value = { visible: true, row, left, right };
}

function onCompareApply(k8s: string) {
  const vsId = compare.value.row?.vs_id;
  if (vsId != null) openApply([{ vs_id: vsId, k8s_name: k8s }]);
}

function onCompareImport(base: string) {
  const row = compare.value.row;
  compare.value.visible = false;
  if (row) openImport([row], base);
}

const importState = ref({ visible: false, rows: [] as MatrixRow[], base: "" });
function openImport(rowsToImport: MatrixRow[], base = "") {
  opened.import = true;
  importState.value = { visible: true, rows: rowsToImport, base };
}

/** 已有组标准、在显示的集群里有「未纳入」的格子(集群里有同名 VS,组标准还没部署到该集群) */
function hasUnbound(row: MatrixRow) {
  return (
    row.vs_id !== null &&
    visibleClusters.value.some(c => row.cells[c.k8s_name]?.status === "unbound")
  );
}

const bindState = ref({ visible: false, rows: [] as MatrixRow[] });
function openBind(rowsToBind: MatrixRow[]) {
  opened.bind = true;
  bindState.value = { visible: true, rows: rowsToBind.filter(hasUnbound) };
}

const applyState = ref({ visible: false, items: [] as ApplyItem[] });
function openApply(items: ApplyItem[]) {
  if (!items.length) {
    message("所选 VirtualService 在各集群都已一致,没有需要下发的", {
      type: "info"
    });
    return;
  }
  opened.apply = true;
  applyState.value = { visible: true, items };
}

/** 所选行里纳入了、且不一致的集群;「未纳入」的格子不下发,提示先纳入 */
function applySelected() {
  const items: ApplyItem[] = [];
  const skipped = new Set<string>();
  let unbound = 0;
  for (const row of selectedRows.value) {
    if (row.vs_id === null) continue;
    for (const c of visibleClusters.value) {
      const cell = row.cells[c.k8s_name];
      if (cell?.status === "unbound") unbound += 1;
      if (!cell?.bound || cell.status === "synced") continue;
      if (clusterCan(c)) items.push({ vs_id: row.vs_id, k8s_name: c.k8s_name });
      else skipped.add(c.k8s_name);
    }
  }
  if (unbound) {
    message(
      `${unbound} 处「未纳入」不下发:组标准还没部署到这些集群,先纳入(「纳入所选」或格子菜单「纳入此集群」)`,
      { type: "warning", duration: 6000 }
    );
  }
  if (skipped.size) {
    message(`没有「Istio 修改」权限的集群不下发:${[...skipped].join("、")}`, {
      type: "warning"
    });
  }
  if ((unbound || skipped.size) && !items.length) return;
  openApply(items);
}

const hostsState = ref({
  visible: false,
  vsId: null as number | null,
  k8sName: ""
});
function openHosts(row: MatrixRow, k8s: string) {
  opened.hosts = true;
  hostsState.value = { visible: true, vsId: row.vs_id, k8sName: k8s };
}

const liveState = ref({ visible: false, k8sName: "", namespace: "", name: "" });
const liveEnvType = computed(
  () =>
    clusters.value.find(c => c.k8s_name === liveState.value.k8sName)?.env_type
);
function openLive(row: MatrixRow, k8s: string) {
  opened.live = true;
  liveState.value = {
    visible: true,
    k8sName: k8s,
    namespace: row.namespace,
    name: row.name
  };
}

async function resetFrom(row: MatrixRow, k8s: string) {
  if (row.vs_id === null) return;
  await ElMessageBox.confirm(
    `用 ${k8s} 的现状替换 ${row.name} 组标准的规则、默认路由和 gateways?各集群 hosts 不变,其他集群规则里的域名也保持各自的;其他集群下次下发时会改成这个版本。`,
    "以集群现状更新组标准",
    { type: "warning" }
  );
  await resetIstioVS(row.vs_id, k8s);
  message("组标准已更新,下发后生效", { type: "success" });
  await loadMatrix();
}

async function unbind(row: MatrixRow, k8s: string) {
  if (row.vs_id === null) return;
  await ElMessageBox.confirm(
    `${row.name} 不再部署到 ${k8s}?只删除花折里的部署关系和该集群的 hosts,集群里的 VirtualService 不受影响(如需删除请到集群处理)。`,
    "不再部署到该集群",
    { type: "warning" }
  );
  await removeIstioVSCluster(row.vs_id, k8s);
  message("已移出", { type: "success" });
  await loadMatrix();
}

// ---------------------------------------------------------------- 忽略 / 删除集群里的 VS
/** 从「查看忽略」去改组的包含 / 忽略规则 */
function editRules() {
  ignoredDialog.value = false;
  openGroupDialog();
}

async function ignoreRows(targets: MatrixRow[]) {
  if (!group.value || !targets.length) return;
  const name = group.value.name;
  const managed = targets.filter(r => r.vs_id !== null).length;
  const label =
    targets.length === 1
      ? `${targets[0].namespace}/${targets[0].name}`
      : `所选的 ${targets.length} 个 VirtualService`;
  await ElMessageBox.confirm(
    `在组「${name}」忽略 ${label}?忽略后本组不再显示、不再处理它,集群里的 VirtualService 不受影响;` +
      (managed
        ? `其中 ${managed} 个已纳管,组标准会保留(不显示、不能下发)。`
        : "") +
      "可以在「查看忽略」里取消。",
    "忽略 VirtualService",
    { type: "warning", confirmButtonText: "忽略" }
  );
  const res = await ignoreIstioVS(
    group.value.id,
    targets.map(r => ({ namespace: r.namespace, name: r.name }))
  );
  message(res.msg || "已忽略", { type: "success" });
  await loadMatrix();
}

async function deleteLive(row: MatrixRow, k8s: string) {
  if (!group.value) return;
  const prod =
    clusters.value.find(c => c.k8s_name === k8s)?.env_type === "prod";
  const lines = [
    vnode(
      "p",
      null,
      `从集群 ${k8s} 删除 ${row.namespace}/${row.name}?删除后立即生效,依赖它的域名路由会失效。`
    ),
    prod
      ? vnode(
          "p",
          { style: "color: var(--el-color-danger); font-weight: 600" },
          "这是生产集群。"
        )
      : null,
    row.cells[k8s]?.bound
      ? vnode(
          "p",
          null,
          "本组标准部署到了该集群:同时不再部署(删除花折里该集群的 hosts 和域名),组标准和其他集群不受影响。"
        )
      : null,
    row.conflicts.length
      ? vnode("p", null, `注意:这个 VS 也在${conflictText(row.conflicts)}里。`)
      : null,
    vnode(
      "p",
      null,
      row.vs_id !== null
        ? "删除前会先备份,可以在 VirtualService 详情的「回退」里恢复;删除前的内容也会记在审计日志(istio.delete)里。"
        : "删除前的内容会记在审计日志(istio.delete)里。"
    )
  ];
  await ElMessageBox.confirm(
    vnode("div", null, lines),
    "删除集群里的 VirtualService",
    {
      type: "warning",
      confirmButtonText: "删除",
      confirmButtonClass: "el-button--danger"
    }
  );
  const res = await deleteIstioLiveVS(
    group.value.id,
    k8s,
    row.namespace,
    row.name
  );
  message(res.msg || "已删除", { type: "success" });
  await loadMatrix();
}

function onCellCommand(row: MatrixRow, k8s: string, command: string) {
  if (command === "live") openLive(row, k8s);
  else if (command === "compare") openCompare(row, k8s);
  else if (command === "hosts") openHosts(row, k8s);
  else if (command === "apply" && row.vs_id !== null)
    openApply([{ vs_id: row.vs_id, k8s_name: k8s }]);
  else if (command === "reset") resetFrom(row, k8s);
  else if (command === "unbind") unbind(row, k8s);
  else if (command === "import") openImport([row], k8s);
  else if (command === "delete") deleteLive(row, k8s);
}

function goDetail(row: MatrixRow) {
  if (row.vs_id !== null) {
    router.push({
      path: `/istio/level1-vs/detail/${row.vs_id}`,
      query: { group: String(groupId.value) }
    });
  }
}

function onVSSaved(vsId: number) {
  router.push({
    path: `/istio/level1-vs/detail/${vsId}`,
    query: { group: String(groupId.value) }
  });
}

function rowKey(row: MatrixRow) {
  return `${row.namespace}/${row.name}`;
}

let initialized = false;

onMounted(async () => {
  try {
    // 地址栏或上次选的组已知时,矩阵和组列表同时取(静默,不弹错误);组列表回来后核对:
    // 还是这个组就直接用,组已经不在(被删、没权限)或换成了别的组时丢掉,和原来一样按组列表选
    const guess =
      Number(route.query.group) ||
      Number(localStorage.getItem(GROUP_KEY)) ||
      null;
    const prefetched = guess ? getIstioMatrix(guess, true) : undefined;
    // 用不上时(组列表失败、换了组)没人等它,失败也不算未处理的错误
    prefetched?.catch(() => undefined);
    await loadGroups();
    await selectGroup(
      groupId.value,
      guess !== null && groupId.value === guess ? prefetched : undefined
    );
  } finally {
    initialized = true;
  }
});

// 路由按 path 复用本页(meta.usePathKey):浏览器前进后退、外部链接、点菜单只改了 ?group= 时页面不再重建,
// 在这里切换组。组列表也重新取一次(可能是别处新建的组);取不到这个组时和打开页面一样,
// 退回上次选的组 / 第一个组,并把地址栏改回去
watch(
  () => route.query.group,
  async group => {
    // 首次加载由 onMounted 处理;离场动画期间 route 已经是新页面的,不处理
    if (!initialized || route.path !== selfPath) return;
    // 本页自己写进地址栏的(selectGroup)
    if (groupId.value !== null && group === String(groupId.value)) return;
    await loadGroups(Number(group) || null);
    await selectGroup(groupId.value);
  }
);
</script>

<template>
  <div class="istio-page">
    <div class="toolbar">
      <el-select
        :model-value="groupId ?? undefined"
        placeholder="选择 Istio 组"
        style="width: 180px"
        @change="selectGroup"
      >
        <el-option
          v-for="g in groupList.groups"
          :key="g.id"
          :label="g.name"
          :value="g.id"
        />
      </el-select>
      <el-button v-if="canGroupAdmin" :icon="Setting" @click="openGroupDialog"
        >组管理</el-button
      >
      <el-input
        v-model="keyword"
        placeholder="VS 名称 / host / 规则内容,如路径、端口、超时"
        title="不区分大小写,空格分开的多个关键字要全部命中。规则内容(组标准和各集群现状)按「字段路径: 值」匹配,如 match.uri.prefix: /api、route.destination.port.number: 8080、timeout: 30s"
        clearable
        style="flex: 1 1 160px; max-width: 360px"
      />
      <el-select v-model="filter" style="width: 150px">
        <el-option
          v-for="f in FILTERS"
          :key="f.value"
          :label="f.label"
          :value="f.value"
        />
      </el-select>
      <el-select
        v-model="shownClusters"
        multiple
        collapse-tags
        collapse-tags-tooltip
        placeholder="显示的集群"
        style="width: 210px"
      >
        <el-option
          v-for="c in clusters"
          :key="c.k8s_name"
          :label="`${c.k8s_name}(${ENV_TYPE_LABEL[c.env_type]})`"
          :value="c.k8s_name"
        />
      </el-select>
      <el-button :icon="Refresh" :loading="loading" @click="loadMatrix"
        >刷新</el-button
      >
      <template v-if="group">
        <el-button
          v-if="istioClusters.length"
          type="success"
          :loading="collecting"
          @click="collect"
          >刷新现状</el-button
        >
        <el-button
          v-if="canManage"
          type="primary"
          :icon="Plus"
          @click="openVSDialog"
          >新建 VS</el-button
        >
        <el-dropdown trigger="click" class="more" @command="onMore">
          <el-button
            class="more-btn"
            :title="
              selectedRows.length
                ? `已勾选 ${selectedRows.length} 个,纳管、纳入、下发、忽略所选都在这里`
                : ''
            "
            >更多<el-icon class="el-icon--right"><ArrowDown /></el-icon
            ><sup v-if="selectedRows.length" class="more-count">{{
              selectedRows.length
            }}</sup></el-button
          >
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item command="ignored" :icon="Hide"
                >查看忽略({{ summary.ignored }})</el-dropdown-item
              >
              <el-dropdown-item
                command="vars"
                :icon="Collection"
                title="Header 修改的值里写 ${名称},下发到哪个集群就代入哪个集群的值"
                >集群变量</el-dropdown-item
              >
              <template v-if="canManage">
                <el-dropdown-item
                  divided
                  command="import"
                  :disabled="!selectedRows.some(r => r.vs_id === null)"
                  >纳管所选</el-dropdown-item
                >
                <el-dropdown-item
                  command="bind"
                  :disabled="!selectedRows.some(hasUnbound)"
                  title="已有组标准、在显示的集群里「未纳入」的,组标准部署到这些集群,hosts 和规则里的域名取各自的现状"
                  >纳入所选</el-dropdown-item
                >
              </template>
              <el-dropdown-item
                v-if="istioClusters.length"
                :divided="!canManage"
                command="apply"
                :disabled="!selectedRows.some(r => r.vs_id !== null)"
                >下发所选</el-dropdown-item
              >
              <el-dropdown-item
                v-if="canManage"
                command="ignore"
                :disabled="!selectedRows.length"
                >忽略所选</el-dropdown-item
              >
            </el-dropdown-menu>
          </template>
        </el-dropdown>
      </template>
    </div>

    <el-empty
      v-if="!groupList.groups.length"
      :description="
        canGroupAdmin
          ? '还没有 Istio 组:点「组管理」把一套业务的集群建成一个组'
          : '没有可以查看的 Istio 组'
      "
    >
      <el-button v-if="canGroupAdmin" type="primary" @click="openGroupDialog"
        >创建 Istio 组</el-button
      >
    </el-empty>

    <template v-else-if="group">
      <div class="cluster-strip">
        <div v-for="c in clusters" :key="c.k8s_name" class="cluster-chip">
          <el-tag
            size="small"
            :type="ENV_TYPE_TAG[c.env_type]"
            disable-transitions
            >{{ ENV_TYPE_LABEL[c.env_type] }}</el-tag
          >
          <b>{{ c.k8s_name }}</b>
          <span v-if="c.remark" class="sub">{{ c.remark }}</span>
          <span class="sub">
            {{
              c.collected_at
                ? `现状 ${formatTime(c.collected_at)} · 本组 ${groupCount[c.k8s_name] ?? 0} / 集群共 ${c.vs_count} 个`
                : "未采集现状"
            }}
          </span>
        </div>
      </div>
      <div class="summary">
        <span>
          共 {{ summary.total }} 个 VirtualService,已纳管
          {{ summary.managed }} 个,需要处理 {{ summary.problem }} 个,规范问题
          {{ summary.lint }} 个<span v-if="summary.domain" class="domain-sum"
            >,域名冲突 {{ summary.domain }} 个</span
          ><span v-if="summary.conflict" class="conflict-sum"
            >,与其他组冲突 {{ summary.conflict }} 个(红色行)</span
          >
        </span>
        <el-link
          type="info"
          :underline="false"
          class="ignored-link"
          @click="openIgnored"
          >忽略 {{ summary.ignored }} 个</el-link
        >
        <span class="legend">
          <el-tooltip
            v-for="status in LEGEND"
            :key="status"
            :content="STATUS_META[status].desc"
            placement="top"
          >
            <el-tag
              size="small"
              :type="STATUS_META[status].type"
              effect="plain"
              disable-transitions
              >{{ STATUS_META[status].label }}</el-tag
            >
          </el-tooltip>
        </span>
      </div>

      <el-table
        v-loading="loading"
        :data="filteredRows"
        :row-key="rowKey"
        :row-class-name="rowClass"
        border
        size="small"
        class="matrix"
        @selection-change="onSelectionChange"
      >
        <el-table-column
          v-if="canManage || istioClusters.length"
          type="selection"
          width="36"
          fixed
          reserve-selection
        />
        <el-table-column label="VirtualService" min-width="260" fixed>
          <template #default="{ row }">
            <div class="vs-name">
              <el-link
                v-if="row.vs_id !== null"
                type="primary"
                @click="goDetail(row)"
                >{{ row.name }}</el-link
              >
              <span v-else>{{ row.name }}</span>
              <el-tag
                v-if="row.vs_id === null"
                size="small"
                type="info"
                disable-transitions
                >未纳管</el-tag
              >
              <el-tooltip v-if="row.conflicts.length" placement="top">
                <template #content>
                  <div>也在{{ conflictText(row.conflicts) }}里</div>
                  <div>
                    同一个 VS
                    只能属于一个组:请在不该管它的组里忽略它,之后才能纳管和下发
                  </div>
                </template>
                <el-tag
                  size="small"
                  type="danger"
                  effect="dark"
                  disable-transitions
                  >冲突</el-tag
                >
              </el-tooltip>
              <el-tooltip
                v-if="row.included"
                content="被组规则排除、单独纳入本组的(不受包含 / 忽略规则影响);点「忽略」可以撤销"
                placement="top"
              >
                <el-tag
                  size="small"
                  type="info"
                  effect="plain"
                  disable-transitions
                  >单独纳入</el-tag
                >
              </el-tooltip>
              <el-tooltip
                v-if="row.lint.length"
                placement="top"
                popper-class="istio-issue-tip"
              >
                <template #content>
                  <div v-for="item in row.lint" :key="item">{{ item }}</div>
                </template>
                <el-icon class="lint"><Warning /></el-icon>
              </el-tooltip>
              <el-tooltip
                v-if="row.domain_issues.length"
                placement="top"
                popper-class="istio-issue-tip"
              >
                <template #content>
                  <div>
                    同一个集群里,绑定同一个 gateway 的多个 VirtualService 的
                    hosts
                    不能重复;规则不能被前面的规则挡住(对某个域名永远不会生效)。部署了的按组标准要下发的内容检查,下发时这次带来的冲突会被拒绝:
                  </div>
                  <div v-for="item in row.domain_issues" :key="item">
                    · {{ item }}
                  </div>
                </template>
                <el-tag
                  size="small"
                  type="warning"
                  class="domain-tag"
                  disable-transitions
                  >域名冲突</el-tag
                >
              </el-tooltip>
            </div>
            <div class="sub">
              {{ row.namespace }} ·
              {{ row.gateways.join(", ") || "无 gateway" }} ·
              {{ row.route_count }} 条规则{{
                row.has_default ? " + 默认路由" : ""
              }}
            </div>
            <el-tag
              v-if="row.coverage"
              size="small"
              type="warning"
              effect="plain"
              disable-transitions
              >{{ COVERAGE_LABEL[row.coverage] }}</el-tag
            >
            <!-- 搜索时规则内容里命中的地方 -->
            <div v-if="hitsOf(row).length" class="rule-hits">
              <div
                v-for="line in hitsOf(row).slice(0, 2)"
                :key="line"
                class="rule-hit"
                :title="line"
              >
                <span
                  v-for="(part, i) in highlightParts(line, terms)"
                  :key="i"
                  :class="{ 'hit-mark': part.hit }"
                  >{{ part.text }}</span
                >
              </div>
              <el-tooltip v-if="hitsOf(row).length > 2" placement="top">
                <template #content>
                  <div v-for="line in hitsOf(row).slice(2, 22)" :key="line">
                    {{ line }}
                  </div>
                  <div v-if="hitsOf(row).length > 22">…</div>
                </template>
                <div class="sub">
                  规则里还有 {{ hitsOf(row).length - 2 }} 处命中…
                </div>
              </el-tooltip>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="规则版本" width="120">
          <template #default="{ row }">
            <el-tooltip
              v-for="v in row.versions"
              :key="v.label"
              :content="`${v.clusters.join('、')}${row.standard_version === v.label ? '(= 组标准)' : ''}`"
              placement="top"
            >
              <el-tag
                size="small"
                :type="
                  row.standard_version === v.label || row.versions.length === 1
                    ? 'success'
                    : 'warning'
                "
                class="mr-1"
                disable-transitions
                >{{ v.label
                }}{{ row.standard_version === v.label ? "★" : "" }}</el-tag
              >
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column
          v-for="c in visibleClusters"
          :key="c.k8s_name"
          min-width="230"
        >
          <template #header>
            <div class="col-head">
              <span>{{ c.k8s_name }}</span>
              <el-tag
                size="small"
                :type="ENV_TYPE_TAG[c.env_type]"
                disable-transitions
                >{{ ENV_TYPE_LABEL[c.env_type] }}</el-tag
              >
            </div>
          </template>
          <template #default="{ row }">
            <!-- 每个格子一个下拉:不预渲染菜单(persistent 默认 true 时行多了很卡),点开时才渲染 -->
            <el-dropdown
              trigger="click"
              class="cell-dropdown"
              :persistent="false"
              @command="cmd => onCellCommand(row, c.k8s_name, cmd)"
            >
              <div :class="['cell', `cell-${row.cells[c.k8s_name].status}`]">
                <!-- 右上角:上次从这里下发的时间 -->
                <el-tooltip
                  v-if="row.cells[c.k8s_name].applied_at"
                  placement="top"
                >
                  <template #content>
                    <div>
                      下发时间
                      {{
                        formatTime(row.cells[c.k8s_name].applied_at)
                      }}(北京时间)
                    </div>
                    <div v-if="row.cells[c.k8s_name].applied_by">
                      下发人 {{ row.cells[c.k8s_name].applied_by }}
                    </div>
                  </template>
                  <el-icon class="applied-icon"><Clock /></el-icon>
                </el-tooltip>
                <div class="cell-head">
                  <el-tooltip
                    v-if="
                      !['none', 'unmanaged'].includes(
                        row.cells[c.k8s_name].status
                      )
                    "
                    :content="STATUS_META[row.cells[c.k8s_name].status].desc"
                    placement="top"
                  >
                    <el-tag
                      size="small"
                      :type="STATUS_META[row.cells[c.k8s_name].status].type"
                      disable-transitions
                      >{{
                        STATUS_META[row.cells[c.k8s_name].status].label
                      }}</el-tag
                    >
                  </el-tooltip>
                  <span
                    v-else-if="row.cells[c.k8s_name].status === 'none'"
                    class="sub"
                    >—</span
                  >
                  <!-- 各集群规则有分歧时才标版本,一样就不打扰 -->
                  <el-tag
                    v-if="
                      row.versions.length > 1 && row.cells[c.k8s_name].version
                    "
                    size="small"
                    effect="plain"
                    :type="
                      row.cells[c.k8s_name].version ===
                      (row.standard_version ?? row.versions[0].label)
                        ? 'success'
                        : 'warning'
                    "
                    disable-transitions
                    >版本 {{ row.cells[c.k8s_name].version }}</el-tag
                  >
                </div>
                <div
                  v-for="h in row.cells[c.k8s_name].hosts.slice(0, 4)"
                  :key="h"
                  class="host"
                  :title="h"
                >
                  {{ h }}
                </div>
                <el-tooltip
                  v-if="row.cells[c.k8s_name].hosts.length > 4"
                  placement="top"
                >
                  <template #content>
                    <div
                      v-for="h in row.cells[c.k8s_name].hosts.slice(4)"
                      :key="h"
                    >
                      {{ h }}
                    </div>
                  </template>
                  <div class="sub">
                    还有 {{ row.cells[c.k8s_name].hosts.length - 4 }} 个…
                  </div>
                </el-tooltip>
              </div>
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item
                    v-if="row.cells[c.k8s_name].in_cluster"
                    command="live"
                    >查看现状</el-dropdown-item
                  >
                  <el-dropdown-item command="compare">对比</el-dropdown-item>
                  <template v-if="row.vs_id !== null">
                    <template v-if="canManage">
                      <el-dropdown-item
                        v-if="row.cells[c.k8s_name].bound"
                        command="hosts"
                      >
                        编辑 hosts 和域名
                      </el-dropdown-item>
                      <el-dropdown-item v-else command="hosts">{{
                        row.cells[c.k8s_name].in_cluster
                          ? "纳入此集群"
                          : "部署到此集群"
                      }}</el-dropdown-item>
                    </template>
                    <el-dropdown-item
                      v-if="canIstio(c.k8s_name) && row.cells[c.k8s_name].bound"
                      command="apply"
                    >
                      下发到此集群
                    </el-dropdown-item>
                    <template v-if="canManage">
                      <el-dropdown-item
                        v-if="row.cells[c.k8s_name].in_cluster"
                        command="reset"
                        divided
                      >
                        以此集群现状更新组标准
                      </el-dropdown-item>
                      <el-dropdown-item
                        v-if="row.cells[c.k8s_name].bound"
                        command="unbind"
                      >
                        不再部署到此集群
                      </el-dropdown-item>
                    </template>
                  </template>
                  <el-dropdown-item
                    v-if="
                      canManage &&
                      row.vs_id === null &&
                      row.cells[c.k8s_name].in_cluster
                    "
                    command="import"
                  >
                    以此集群为准纳管
                  </el-dropdown-item>
                  <el-dropdown-item
                    v-if="
                      canIstio(c.k8s_name) && row.cells[c.k8s_name].in_cluster
                    "
                    command="delete"
                    divided
                  >
                    <span class="danger-text">删除</span>
                  </el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="180" fixed="right" align="center">
          <template #default="{ row }">
            <el-button
              v-if="row.vs_id !== null"
              link
              type="primary"
              @click="goDetail(row)"
              >详情</el-button
            >
            <el-button link type="primary" @click="openCompare(row)"
              >对比</el-button
            >
            <el-button
              v-if="canManage && row.vs_id === null"
              link
              type="success"
              @click="openImport([row])"
              >纳管</el-button
            >
            <el-button
              v-if="canManage && hasUnbound(row)"
              link
              type="success"
              @click="openBind([row])"
              >纳入</el-button
            >
            <el-button
              v-if="canManage"
              link
              type="info"
              @click="ignoreRows([row])"
              >忽略</el-button
            >
          </template>
        </el-table-column>
      </el-table>
    </template>

    <!-- 弹窗第一次打开时才挂载,见 opened -->
    <GroupDialog
      v-if="opened.group"
      v-model="groupDialog"
      :groups="groupList.groups"
      :clusters="groupList.clusters ?? []"
      :current="groupId"
      @saved="onGroupSaved"
    />
    <template v-if="group">
      <VariablesDialog
        v-if="opened.vars"
        v-model="varsDialog"
        :group-id="group.id"
        :group-name="group.name"
        :editable="false"
      />
      <IgnoredDialog
        v-if="opened.ignored"
        v-model="ignoredDialog"
        :group-id="group.id"
        :group-name="group.name"
        :items="matrix?.ignored ?? []"
        :stats="
          matrix?.stats ?? {
            total: 0,
            visible: 0,
            ignored: 0,
            manual: 0,
            by_rule: 0,
            conflict: 0
          }
        "
        :include-patterns="group.include_patterns"
        :ignore-patterns="group.ignore_patterns"
        :can-manage="canManage"
        @changed="loadMatrix"
        @edit-rules="editRules"
      />
      <CompareDialog
        v-if="compare.row"
        v-model="compare.visible"
        :group-id="group.id"
        :namespace="compare.row.namespace"
        :name="compare.row.name"
        :clusters="clusters"
        :vs-id="compare.row.vs_id"
        :bound-clusters="
          clusters
            .filter(c => compare.row?.cells[c.k8s_name]?.bound)
            .map(c => c.k8s_name)
        "
        :can-manage="canManage"
        :left="compare.left"
        :right="compare.right"
        @changed="loadMatrix"
        @apply="onCompareApply"
        @import="onCompareImport"
      />
      <ImportDialog
        v-if="opened.import"
        v-model="importState.visible"
        :group-id="group.id"
        :rows="importState.rows"
        :clusters="clusters"
        :preset-base="importState.base"
        @done="loadMatrix"
      />
      <BindDialog
        v-if="opened.bind"
        v-model="bindState.visible"
        :group-id="group.id"
        :rows="bindState.rows"
        :clusters="visibleClusters"
        @done="loadMatrix"
      />
      <ApplyDialog
        v-if="opened.apply"
        v-model="applyState.visible"
        :items="applyState.items"
        :clusters="clusters"
        @done="loadMatrix"
      />
      <HostsDialog
        v-if="opened.hosts"
        v-model="hostsState.visible"
        :vs-id="hostsState.vsId"
        :k8s-name="hostsState.k8sName"
        @saved="loadMatrix"
      />
      <LiveDialog
        v-if="opened.live"
        v-model="liveState.visible"
        :group-id="group.id"
        :k8s-name="liveState.k8sName"
        :env-type="liveEnvType"
        :namespace="liveState.namespace"
        :name="liveState.name"
      />
      <VSDialog
        v-if="opened.vs"
        v-model="vsDialog"
        :group-id="group.id"
        :clusters="clusters"
        :vs="null"
        :gateway-options="gatewayOptions"
        @saved="onVSSaved"
      />
    </template>
  </div>
</template>

<style scoped>
.istio-page {
  padding: 4px;
}

.toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin-bottom: 10px;
}

.toolbar .el-button + .el-button {
  margin-left: 0;
}

/* 「更多」右上角的已勾选数:角标不占宽度,勾选时工具栏不会因按钮变宽而折行;右边留出角标伸出去的位置 */
.more {
  margin-right: 10px;
}

.more-btn {
  position: relative;
}

.more-count {
  position: absolute;
  top: 0;
  right: 0;
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  font-size: 12px;
  line-height: 16px;
  color: var(--el-color-white);
  text-align: center;
  background: var(--el-color-primary);
  border: 1px solid var(--el-bg-color);
  border-radius: 9px;
  transform: translate(50%, -50%);
}

.cluster-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 8px;
}

.cluster-chip {
  display: flex;
  gap: 6px;
  align-items: center;
  padding: 4px 10px;
  font-size: 13px;
  background: var(--el-fill-color-light);
  border-radius: 4px;
}

.summary {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin-bottom: 8px;
  font-size: 13px;
  color: var(--el-text-color-regular);
}

.legend {
  display: inline-flex;
  gap: 4px;
  margin-left: auto;
}

.sub {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.vs-name {
  display: flex;
  gap: 6px;
  align-items: center;
  font-weight: 600;
}

.lint {
  color: var(--el-color-warning);
  cursor: help;
}

/* 搜索时规则内容里命中的地方:每条最多两行,完整内容看 title */
.rule-hits {
  margin-top: 2px;
}

.rule-hit {
  display: -webkit-box;
  overflow: hidden;
  font-family: Consolas, Monaco, monospace;
  font-size: 12px;
  line-height: 18px;
  color: var(--el-text-color-regular);
  -webkit-line-clamp: 2;
  overflow-wrap: anywhere;
  -webkit-box-orient: vertical;
}

.hit-mark {
  background: var(--el-color-warning-light-7);
  border-radius: 2px;
}

.col-head {
  display: flex;
  gap: 6px;
  align-items: center;
}

.cell-dropdown {
  display: block;
  width: 100%;
}

.cell {
  position: relative;
  min-height: 36px;
  padding: 2px 4px;
  cursor: pointer;
  border-radius: 4px;
}

.cell:hover {
  background: var(--el-fill-color);
}

.applied-icon {
  position: absolute;
  top: 4px;
  right: 4px;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.cell-head {
  display: flex;
  gap: 6px;
  align-items: center;
  padding-right: 16px;
  margin-bottom: 2px;
}

.host {
  overflow: hidden;
  font-family: Consolas, Monaco, monospace;
  font-size: 12px;
  line-height: 18px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.cell-none .host,
.cell-unbound .host,
.cell-unmanaged .host {
  color: var(--el-text-color-secondary);
}

/* 和其他组冲突的 VS:整行底色标红 */
.matrix :deep(.el-table__row.row-conflict > td.el-table__cell) {
  background-color: var(--el-color-danger-light-9);
}

.matrix :deep(.el-table__row.row-conflict:hover > td.el-table__cell) {
  background-color: var(--el-color-danger-light-8);
}

.conflict-sum,
.danger-text {
  color: var(--el-color-danger);
}

.domain-sum {
  color: var(--el-color-warning);
}

.domain-tag {
  cursor: help;
}

.ignored-link {
  font-size: 13px;
}
</style>

<style>
/* 规范问题、域名冲突的悬浮提示:一条可能很长,限制宽度、折行(提示框挂在 body 下,不能用 scoped) */
.istio-issue-tip {
  max-width: 760px;
  line-height: 1.6;
}
</style>
