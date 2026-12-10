<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue";
import { ElMessageBox } from "element-plus";
import { Delete, Plus, Refresh } from "@element-plus/icons-vue";
import { load as loadYaml } from "js-yaml";
import { message } from "@/utils/message";
import {
  type DomainItem,
  type DomainLists,
  type EnvType,
  type IstioRoute,
  type RoutePayload,
  DOMAIN_KEY,
  createIstioRoute,
  createIstioRoutes,
  getServiceFirstPort,
  updateIstioRoute
} from "@/api/istio";
import { getPromNamespace, getPromServices } from "@/api/monit";
import {
  ENV_TYPE_LABEL,
  ENV_TYPE_TAG,
  describeMatch,
  formatDomain,
  forwardSummary,
  suggestReplace,
  suggestRouteName,
  toYaml
} from "../utils";
import {
  type HeaderOpsForm,
  buildHeaderOps,
  defaultHeaderOps,
  headerOpsBrief,
  headerVarRefs,
  parseHeaderOps,
  variableOptions
} from "../headerOps";
import { type ParsedRule, parseRulesYaml } from "../routeYaml";
import HeaderOpsEditor from "./HeaderOpsEditor.vue";
import MonacoYamlInput from "./MonacoYamlInput.vue";

defineOptions({ name: "IstioRouteDialog" });

interface ClusterOption {
  k8s_name: string;
  env_type: EnvType;
  hosts: string[];
  /** 该集群在组里的变量:Header 修改的值里写 ${名称},下发时代入 */
  variables?: Record<string, string>;
}

/** 新增 / 编辑组标准的一条 http 规则。表单不认识的字段(其他匹配条件、目标字段等)编辑时原样保留;
 *  域名条件按集群设置:每个已纳入的集群从自己的 hosts 里选,下发时每个域名展开成一个匹配条目;
 *  请求头 / 响应头的修改可以设在规则上(所有转发目标)或单个转发目标上。
 *  新增时也可以直接写 YAML(一条或几条,任何字段都行),解析和格式识别见 routeYaml.ts */
const props = defineProps<{
  vsId: number | null;
  /** 编辑的规则;为空是新增 */
  route: IstioRoute | null;
  /** 服务 / 命名空间 / 端口候选从哪个集群取 */
  refEnv: string;
  /** VS 所在命名空间:目标 host 只写了服务名时按这个补全 */
  vsNamespace: string;
  /** 已纳入该 VS 的集群和各自的 hosts */
  clusters: ClusterOption[];
}>();
const emit = defineEmits<{
  (e: "saved"): void;
  /** Header 修改里点了「管理集群变量」:打开详情页的集群变量 */
  (e: "manage-vars"): void;
}>();
const visible = defineModel<boolean>({ default: false });

const TIMEOUT_PATTERN = /^\d+(\.\d+)?(ns|us|µs|ms|s|m|h)$/;

/** 请求头 / 响应头的修改;没勾选时 ops 是勾选后的默认内容 */
interface HeadersForm {
  enabled: boolean;
  ops: HeaderOpsForm;
}

/** 有 headers 时解析成表单,没有时勾选后带出默认内容(请求头 set X-Forwarded-Proto: https) */
const headersForm = (headers: unknown): HeadersForm => ({
  enabled: !!headers,
  ops: headers ? parseHeaderOps(headers) : defaultHeaderOps()
});

interface DomainForm {
  enabled: boolean;
  /** 集群 → 选中的域名 */
  values: Record<string, string[]>;
  /** 集群 → 域名 → 原来的写法(authority / host 头、exact / prefix / regex),保存时原样带回 */
  items: Record<string, Record<string, DomainItem>>;
  keyword: string;
}

interface MatchForm {
  uri: { enabled: boolean; type: string; value: string };
  domain: DomainForm;
  headers: {
    enabled: boolean;
    items: { key: string; type: string; value: string }[];
  };
  rest: Record<string, any>;
}

interface TargetForm {
  service: string;
  namespace: string;
  /** host 不是「服务.命名空间」格式时原样保留 */
  rawHost: string;
  port: number | null;
  subset: { enabled: boolean; value: string };
  weight: { enabled: boolean; value: number };
  /** 只对这个目标生效的请求头 / 响应头修改 */
  headers: HeadersForm;
  rest: Record<string, any>;
  destRest: Record<string, any>;
}

const emptyDomain = (): DomainForm => ({
  enabled: false,
  values: Object.fromEntries(props.clusters.map(c => [c.k8s_name, []])),
  items: Object.fromEntries(props.clusters.map(c => [c.k8s_name, {}])),
  keyword: ""
});

const emptyMatch = (): MatchForm => ({
  uri: { enabled: true, type: "prefix", value: "" },
  domain: emptyDomain(),
  headers: { enabled: false, items: [{ key: "", type: "exact", value: "" }] },
  rest: {}
});

const emptyTarget = (): TargetForm => ({
  service: "",
  namespace: "",
  rawHost: "",
  port: null,
  subset: { enabled: false, value: "" },
  weight: { enabled: false, value: 100 },
  headers: headersForm(null),
  rest: {},
  destRest: {}
});

const form = reactive({
  name: "",
  priority: null as number | null,
  timeout: "",
  match_rules: [emptyMatch()],
  rewrite: { enabled: false, uri: "/", rest: {} as Record<string, any> },
  forward_type: "route" as "route" | "delegate",
  forward_detail: [emptyTarget()],
  delegate_name: "",
  delegate_namespace: "",
  /** 规则上的请求头 / 响应头修改(对所有转发目标生效) */
  headers: headersForm(null)
});
const saving = ref(false);
const namespaceOptions = ref<string[]>([]);
const serviceOptions = ref<string[]>([]);
const copy = reactive({ from: "", to: "", find: "", replace: "" });

const extraYaml = computed(() =>
  props.route?.extra ? toYaml(props.route.extra) : ""
);
const hasDomainBlock = computed(() =>
  form.match_rules.some(rule => rule.domain.enabled)
);
/** 已纳入的集群里设置过的变量和各集群的值:Header 修改的值里「插入变量」用 */
const varOptions = computed(() => variableOptions(props.clusters));

// ---------------------------------------------------------------- YAML 模式(只在新增时)
/** 填写方式:表单,或直接写 YAML(VirtualService 里 spec.http 下的一条或几条规则,任何字段都行) */
const mode = ref<"form" | "yaml">("form");
/** 正在用 YAML 新增(编辑时只用表单) */
const yamlMode = computed(() => mode.value === "yaml" && !props.route);
const yamlText = ref("");
/** 解析结果(含格式识别:去掉每行开头统一的空格、补齐第一行的缩进等) */
const yamlResult = computed(() =>
  parseRulesYaml(yamlText.value, text => loadYaml(text))
);
/** YAML 里各规则各域名块在各集群选的域名,键是「规则序号-域名块序号」;sig 是 YAML 里写的域名,变了才重新预选 */
const yamlDomains = ref<Record<string, DomainForm>>({});
let yamlDomainSig: Record<string, string> = {};

/** YAML 里写的域名在哪个集群的 hosts 里,就给哪个集群预先选上;前缀、正则写法的各集群都选上 */
function prefillDomains(items: DomainItem[]): DomainForm {
  const domain = emptyDomain();
  domain.enabled = true;
  for (const c of props.clusters) {
    domain.values[c.k8s_name] = items
      .filter(item => item.op !== "exact" || c.hosts.includes(item.value))
      .map(item => item.value);
    domain.items[c.k8s_name] = Object.fromEntries(
      items.map(item => [item.value, item])
    );
  }
  return domain;
}

// YAML 改了:新的域名块预选,没变的保留已经选好的;写到一半格式不对时先不动
watch(yamlResult, result => {
  if (result.error) return;
  const next: Record<string, DomainForm> = {};
  const sig: Record<string, string> = {};
  result.rules.forEach((rule, r) =>
    rule.domainLists.forEach((items, b) => {
      const key = `${r}-${b}`;
      sig[key] = JSON.stringify(items);
      next[key] =
        yamlDomains.value[key] && yamlDomainSig[key] === sig[key]
          ? yamlDomains.value[key]
          : prefillDomains(items);
    })
  );
  yamlDomains.value = next;
  yamlDomainSig = sig;
});

/** 一条解析出来的规则的简短描述 */
function yamlRuleSummary(rule: ParsedRule) {
  const others = Object.keys(rule.extra ?? {});
  const target = rule.forwardType
    ? forwardSummary({
        forward_type: rule.forwardType,
        forward_detail: rule.forwardDetail
      })
    : others.find(key => key === "redirect" || key === "directResponse");
  return [
    describeMatch(rule.template),
    target && `→ ${target}`,
    rule.timeout && `超时 ${rule.timeout}`,
    rule.headers && `Header 修改 ${headerOpsBrief(rule.headers)}`,
    rule.name && `名称 ${rule.name}`,
    others.length && `其他字段 ${others.join("、")}`
  ]
    .filter(Boolean)
    .join(" · ");
}

function omit(obj: Record<string, any> | null | undefined, keys: string[]) {
  const rest: Record<string, any> = {};
  for (const [k, v] of Object.entries(obj || {})) {
    if (!keys.includes(k)) rest[k] = v;
  }
  return rest;
}

/** 匹配条目 → 表单;domains 是这个域名块在各集群的域名(不是域名块时为 null) */
function parseMatch(
  cond: Record<string, any>,
  domains: Record<string, DomainItem[]> | null
): MatchForm {
  const item = emptyMatch();
  item.uri.enabled = false;
  const uriOp = Object.keys(cond.uri || {})[0];
  if (uriOp)
    Object.assign(item.uri, {
      enabled: true,
      type: uriOp,
      value: cond.uri[uriOp]
    });
  if (domains) {
    item.domain.enabled = true;
    for (const [k8s, list] of Object.entries(domains)) {
      item.domain.values[k8s] = list.map(d => d.value);
      item.domain.items[k8s] = Object.fromEntries(list.map(d => [d.value, d]));
    }
  }
  const headers = Object.entries(cond.headers || {});
  if (headers.length) {
    item.headers.enabled = true;
    item.headers.items = headers.map(([key, spec]: [string, any]) => {
      const op = Object.keys(spec || {})[0] || "exact";
      return { key, type: op, value: spec?.[op] ?? "" };
    });
  }
  // 不是按集群设置的 authority(很少见)放在其他条件里原样保留
  item.rest = omit(cond, ["uri", "headers", DOMAIN_KEY]);
  return item;
}

function parseTarget(entry: Record<string, any>): TargetForm {
  const item = emptyTarget();
  const dest = entry.destination || {};
  const host = String(dest.host || "");
  const short = host.replace(/\.svc\.cluster\.local$/, "");
  const parts = short.split(".");
  if (host && parts.length === 1) {
    item.service = parts[0];
    item.namespace = props.vsNamespace;
  } else if (parts.length === 2) {
    [item.service, item.namespace] = parts;
  } else {
    item.rawHost = host;
  }
  item.port = dest.port?.number ?? null;
  item.subset = { enabled: !!dest.subset, value: dest.subset || "" };
  item.weight = {
    enabled: entry.weight !== undefined,
    value: entry.weight ?? 100
  };
  item.headers = headersForm(entry.headers);
  item.rest = omit(entry, ["destination", "weight", "headers"]);
  item.destRest = omit(dest, ["host", "port", "subset"]);
  return item;
}

watch(
  visible,
  open => {
    if (!open) return;
    const r = props.route;
    form.name = r?.name ?? "";
    form.priority = r?.priority ?? null;
    form.timeout = r?.timeout ?? "";
    let block = 0;
    form.match_rules = r?.match_rules?.length
      ? r.match_rules.map(cond => {
          if (!cond?.[DOMAIN_KEY]) return parseMatch(cond, null);
          const index = block++;
          const domains = Object.fromEntries(
            props.clusters.map(c => [
              c.k8s_name,
              r.domains?.[c.k8s_name]?.[index] ?? []
            ])
          );
          return parseMatch(cond, domains);
        })
      : [emptyMatch()];
    form.rewrite = {
      enabled: !!r?.rewrite_rules,
      uri: r?.rewrite_rules?.uri ?? "/",
      rest: omit(r?.rewrite_rules, ["uri"])
    };
    form.forward_type = r?.forward_type === "delegate" ? "delegate" : "route";
    form.forward_detail =
      form.forward_type === "route" &&
      Array.isArray(r?.forward_detail) &&
      r.forward_detail.length
        ? r.forward_detail.map(parseTarget)
        : [emptyTarget()];
    form.delegate_name =
      r?.forward_type === "delegate" ? (r.forward_detail?.name ?? "") : "";
    form.delegate_namespace =
      r?.forward_type === "delegate" ? (r.forward_detail?.namespace ?? "") : "";
    form.headers = headersForm(r?.headers);
    Object.assign(copy, { from: "", to: "", find: "", replace: "" });
    // 编辑只用表单;新增时沿用上次的填写方式,YAML 清空
    if (r) mode.value = "form";
    yamlText.value = "";
    yamlDomains.value = {};
    yamlDomainSig = {};
    if (!namespaceOptions.value.length) loadNamespaces();
  },
  { immediate: true }
);

// ---------------------------------------------------------------- 域名(按集群)
/** 域名的候选:该集群的 hosts、已选的,和原来的写法里有的(YAML 里写的、编辑前的) */
function domainOptions(domain: DomainForm, c: ClusterOption) {
  const selected = domain.values[c.k8s_name] ?? [];
  const items = domain.items[c.k8s_name] ?? {};
  return Array.from(
    new Set([...c.hosts, ...selected, ...Object.keys(items)])
  ).map(value => {
    const item = items[value];
    const label = item ? formatDomain(item) : value;
    return {
      value,
      label: c.hosts.includes(value) ? label : `${label}(不在 hosts 里)`
    };
  });
}

/** 各集群从自己的 hosts 里选出包含关键字的域名 */
function pickByKeyword(rule: MatchForm) {
  const keyword = rule.domain.keyword.trim();
  if (!keyword) {
    message("请先输入关键字,如服务名", { type: "warning" });
    return;
  }
  const none: string[] = [];
  for (const c of props.clusters) {
    const found = c.hosts.filter(h => h.includes(keyword));
    rule.domain.values[c.k8s_name] = found;
    if (!found.length) none.push(c.k8s_name);
  }
  if (none.length) {
    message(`${none.join("、")} 的 hosts 里没有包含「${keyword}」的域名`, {
      type: "warning"
    });
  }
}

watch(
  () => [copy.from, copy.to],
  ([from, to]) => {
    if (from && to) Object.assign(copy, suggestReplace(from, to));
  }
);

/** 把一个集群各条件的域名复制到另一个集群,复制时把集群标识换掉(如 penglai → kunlun) */
function copyDomains() {
  for (const rule of form.match_rules) {
    if (!rule.domain.enabled) continue;
    const items = rule.domain.items[copy.from] ?? {};
    const mapped = (rule.domain.values[copy.from] ?? []).map(value => {
      const source = items[value] ?? { field: "authority", op: "exact", value };
      const next = copy.find
        ? value.split(copy.find).join(copy.replace)
        : value;
      return { ...source, value: next } as DomainItem;
    });
    rule.domain.values[copy.to] = mapped.map(item => item.value);
    rule.domain.items[copy.to] = Object.fromEntries(
      mapped.map(item => [item.value, item])
    );
  }
  message(`已复制到 ${copy.to},请核对`, { type: "success" });
}

// ---------------------------------------------------------------- 名称跟着重写走
/** 某个集群在一个域名块里选的域名 → 域名条件(沿用原来的写法,新输入的按 authority 精确匹配) */
function pickedDomains(domain: DomainForm, k8s: string): DomainItem[] {
  const items = domain.items[k8s] ?? {};
  return (domain.values[k8s] ?? [])
    .map(v => v.trim())
    .filter(Boolean)
    .map(value => items[value] ?? { field: "authority", op: "exact", value });
}

function buildMatch() {
  const match: Record<string, any>[] = [];
  const domains: Record<string, DomainLists> = Object.fromEntries(
    props.clusters.map(c => [c.k8s_name, []])
  );
  for (const rule of form.match_rules) {
    const cond: Record<string, any> = { ...rule.rest };
    if (rule.uri.enabled && rule.uri.value.trim()) {
      cond.uri = { [rule.uri.type]: rule.uri.value.trim() };
    }
    if (rule.headers.enabled) {
      const headers: Record<string, any> = {};
      for (const h of rule.headers.items) {
        if (h.key.trim() && h.value.trim())
          headers[h.key.trim()] = { [h.type]: h.value.trim() };
      }
      if (Object.keys(headers).length) cond.headers = headers;
    }
    if (rule.domain.enabled) {
      cond[DOMAIN_KEY] = true;
      for (const c of props.clusters) {
        domains[c.k8s_name].push(pickedDomains(rule.domain, c.k8s_name));
      }
    }
    if (Object.keys(cond).length) match.push(cond);
  }
  return { match, domains: hasDomainBlock.value ? domains : {} };
}

const suggestedName = computed(() => suggestRouteName(buildMatch().match));

function onRewriteToggle(value: unknown) {
  if (value && !form.name) form.name = suggestedName.value;
  if (!value) form.name = "";
}

// ---------------------------------------------------------------- 服务候选
async function loadNamespaces() {
  if (!props.refEnv) return;
  try {
    const res: any = await getPromNamespace(props.refEnv);
    namespaceOptions.value = Array.isArray(res?.data) ? res.data : [];
  } catch {
    namespaceOptions.value = [];
  }
}

async function loadServices(namespace: string) {
  if (!props.refEnv || !namespace) {
    serviceOptions.value = [];
    return;
  }
  try {
    const res: any = await getPromServices(props.refEnv, namespace);
    serviceOptions.value = Array.isArray(res?.data) ? res.data : [];
  } catch {
    serviceOptions.value = [];
  }
}

async function refreshPort(target: TargetForm) {
  if (!target.service || !target.namespace) {
    message("请先填写服务名和命名空间", { type: "warning" });
    return;
  }
  if (!props.refEnv) {
    message("没有可用的集群来查询端口", { type: "warning" });
    return;
  }
  const res: any = await getServiceFirstPort(
    props.refEnv,
    target.namespace,
    target.service
  );
  if (res?.data?.first_port) {
    target.port = res.data.first_port;
    message(`已获取端口 ${res.data.first_port}(来自 ${props.refEnv})`, {
      type: "success"
    });
  } else {
    message("未能获取到端口号", { type: "error" });
  }
}

// ---------------------------------------------------------------- 提交
function buildPayload(): RoutePayload | string {
  const { match, domains } = buildMatch();
  if (!match.length)
    return "请至少填写一条有效的匹配条件(URI / 域名 / Headers)";
  const literal = match.filter(cond => !cond[DOMAIN_KEY]).length;
  for (const [k8s, lists] of Object.entries(domains)) {
    if (!literal && !lists.some(items => items.length)) {
      return `集群 ${k8s} 一个域名都没选:这条规则在该集群会匹配所有请求`;
    }
  }
  const timeout = form.timeout.trim();
  if (timeout && !TIMEOUT_PATTERN.test(timeout)) {
    return "超时必须带单位,如 10s、1m、500ms,不能是纯数字";
  }
  let rewrite: Record<string, any> | null = null;
  if (form.rewrite.enabled) {
    if (!form.rewrite.uri.trim()) return "启用重写时请填写重写后的 URI";
    rewrite = { ...form.rewrite.rest, uri: form.rewrite.uri.trim() };
  }
  const name = form.name.trim();
  if (rewrite && !name)
    return "启用重写时必须填写名称(访问日志里用它展示原始前缀)";

  let detail: any;
  if (form.forward_type === "route") {
    detail = [];
    for (const [index, t] of form.forward_detail.entries()) {
      const host =
        t.rawHost.trim() ||
        (t.service.trim() && t.namespace.trim()
          ? `${t.service.trim()}.${t.namespace.trim()}.svc.cluster.local`
          : "");
      const empty = !host && (t.port === null || t.port === undefined);
      if (empty) continue;
      if (!host || !t.port)
        return `转发目标 ${index + 1} 不完整:需要服务名、命名空间和端口`;
      const destination: Record<string, any> = {
        ...t.destRest,
        host,
        port: { number: t.port }
      };
      if (t.subset.enabled && t.subset.value.trim())
        destination.subset = t.subset.value.trim();
      const item: Record<string, any> = { ...t.rest, destination };
      if (t.weight.enabled) item.weight = t.weight.value;
      if (t.headers.enabled) {
        const built = buildHeaderOps(t.headers.ops, `转发目标 ${index + 1} 的`);
        if (built.error) return built.error;
        if (built.value) item.headers = built.value;
      }
      detail.push(item);
    }
    if (!detail.length) return "请至少完整填写一个转发目标";
  } else {
    if (!form.delegate_name.trim() || !form.delegate_namespace.trim()) {
      return "委托模式下请填写下级 VS 的名称和命名空间";
    }
    detail = {
      name: form.delegate_name.trim(),
      namespace: form.delegate_namespace.trim()
    };
  }
  let headers: Record<string, any> | null = null;
  if (form.headers.enabled) {
    const built = buildHeaderOps(form.headers.ops);
    if (built.error) return built.error;
    headers = built.value;
  }
  return {
    name: rewrite ? name : null,
    priority: form.priority || null,
    match_rules: match,
    rewrite_rules: rewrite,
    forward_type: form.forward_type,
    forward_detail: detail,
    timeout: timeout || null,
    headers,
    domains
  };
}

/** 有域名的条件里,某个集群一个都没选:这个条件在该集群不生效 */
function emptyDomainBlocks() {
  const gaps: string[] = [];
  form.match_rules.forEach((rule, index) => {
    if (!rule.domain.enabled) return;
    for (const c of props.clusters) {
      if (!(rule.domain.values[c.k8s_name] ?? []).length)
        gaps.push(`${c.k8s_name} 的条件 ${index + 1}`);
    }
  });
  return gaps;
}

/** Header 修改里用到、已纳入的集群还没设置的变量:这些集群保存后「缺少变量」,不能下发 */
function missingVariables(payload: RoutePayload) {
  const targets = Array.isArray(payload.forward_detail)
    ? payload.forward_detail
    : [];
  const refs = new Set([
    ...headerVarRefs(payload.headers),
    ...targets.flatMap((t: any) => headerVarRefs(t?.headers))
  ]);
  const gaps: string[] = [];
  for (const c of props.clusters) {
    const missing = [...refs].filter(name => !c.variables?.[name]);
    if (missing.length) gaps.push(`${c.k8s_name} 没有 ${missing.join("、")}`);
  }
  return gaps;
}

/** 保存前的确认:有集群没选域名的条件、用到了还没设置的变量 */
async function confirmGaps(domainGaps: string[], varGaps: string[]) {
  if (domainGaps.length) {
    await ElMessageBox.confirm(
      `${domainGaps.join("、")} 没选域名,这些条件在对应集群不生效。继续保存?`,
      "部分条件没选域名",
      { type: "warning" }
    );
  }
  if (varGaps.length) {
    await ElMessageBox.confirm(
      `${varGaps.join(";")}。这些集群保存后状态是「缺少变量」、不能下发,要在「集群变量」里设置(详情页「集群与 Hosts」右上角,或 Header 修改的「插入变量」菜单里的「管理集群变量」)。继续保存?`,
      "部分集群没有设置变量",
      { type: "warning" }
    );
  }
}

async function save() {
  if (props.vsId === null) return;
  if (yamlMode.value) return saveYaml(props.vsId);
  const payload = buildPayload();
  if (typeof payload === "string") {
    message(payload, { type: "warning" });
    return;
  }
  await confirmGaps(emptyDomainBlocks(), missingVariables(payload));
  saving.value = true;
  try {
    if (props.route) {
      await updateIstioRoute(props.route.id, payload);
    } else {
      await createIstioRoute(props.vsId, payload);
    }
    message("已保存,下发后生效", { type: "success" });
    emit("saved");
    visible.value = false;
  } finally {
    saving.value = false;
  }
}

/** YAML 模式:解析出的规则 + 各集群选的域名 → 要提交的规则;有问题返回提示 */
function buildYamlPayloads(): RoutePayload[] | string {
  const { rules, error } = yamlResult.value;
  if (error) return error;
  const payloads: RoutePayload[] = [];
  for (const [r, rule] of rules.entries()) {
    const at = rules.length > 1 ? `第 ${r + 1} 条规则` : "规则";
    const targets: any[] = Array.isArray(rule.forwardDetail)
      ? rule.forwardDetail
      : [];
    const headers: [unknown, string][] = [
      [rule.headers, `${at}的`],
      ...targets.map((target, t): [unknown, string] => [
        target?.headers,
        `${at}转发目标 ${t + 1} 的`
      ])
    ];
    for (const [value, where] of headers) {
      if (!value) continue;
      const built = buildHeaderOps(parseHeaderOps(value), where);
      if (built.error) return built.error;
    }
    const domains: Record<string, DomainLists> = {};
    if (rule.domainLists.length) {
      const literal = rule.template.some(block => !block[DOMAIN_KEY]);
      for (const c of props.clusters) {
        const lists = rule.domainLists.map((_, b) => {
          const domain = yamlDomains.value[`${r}-${b}`];
          return domain ? pickedDomains(domain, c.k8s_name) : [];
        });
        if (!literal && !lists.some(items => items.length))
          return `${at}在集群 ${c.k8s_name} 一个域名都没选:这条规则在该集群会匹配所有请求`;
        domains[c.k8s_name] = lists;
      }
    }
    payloads.push({
      name: rule.name,
      match_rules: rule.template,
      rewrite_rules: rule.rewrite,
      forward_type: rule.forwardType,
      forward_detail: rule.forwardDetail,
      timeout: rule.timeout,
      headers: rule.headers,
      extra: rule.extra,
      domains
    });
  }
  return payloads;
}

/** YAML 模式里有集群没选域名的条件组 */
function yamlEmptyDomainBlocks() {
  const gaps: string[] = [];
  const { rules } = yamlResult.value;
  rules.forEach((rule, r) =>
    rule.domainLists.forEach((_, b) => {
      for (const c of props.clusters) {
        if (!(yamlDomains.value[`${r}-${b}`]?.values[c.k8s_name] ?? []).length)
          gaps.push(
            `${c.k8s_name} 的${rules.length > 1 ? `第 ${r + 1} 条规则` : ""}条件组 ${b + 1}`
          );
      }
    })
  );
  return gaps;
}

async function saveYaml(vsId: number) {
  const payloads = buildYamlPayloads();
  if (typeof payloads === "string") {
    message(payloads, { type: "warning" });
    return;
  }
  const varGaps = Array.from(new Set(payloads.flatMap(missingVariables)));
  await confirmGaps(yamlEmptyDomainBlocks(), varGaps);
  saving.value = true;
  try {
    const res = await createIstioRoutes(vsId, {
      priority: form.priority || null,
      routes: payloads
    });
    message(res.msg || "已添加,下发后生效", { type: "success" });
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
    :title="route ? '编辑 HTTP 规则' : '新增 HTTP 规则'"
    width="960px"
    top="5vh"
    :close-on-click-modal="false"
  >
    <el-form label-width="100px">
      <el-form-item v-if="!route" label="填写方式">
        <el-radio-group v-model="mode">
          <el-radio-button value="form">表单</el-radio-button>
          <el-radio-button value="yaml">YAML</el-radio-button>
        </el-radio-group>
        <span class="inline-hint ml-3"
          >YAML:直接贴 VirtualService 里 http
          下的规则,可以一次贴几条,表单不支持的字段也能写</span
        >
      </el-form-item>
      <el-row :gutter="16">
        <el-col :span="8">
          <el-form-item label="优先级">
            <el-input-number
              v-model="form.priority"
              :min="1"
              :max="100000"
              placeholder="不填追加到最后"
              controls-position="right"
              style="width: 100%"
            />
          </el-form-item>
        </el-col>
        <el-col v-if="yamlMode" :span="16">
          <div class="priority-hint">
            按优先级从小到大匹配,填了就放在对应的位置(如 10 和 20 之间填
            15);几条规则时第一条用它,后面的依次 +1;不填依次追加到最后
          </div>
        </el-col>
        <el-col v-else :span="8">
          <el-form-item label="超时">
            <el-input v-model.trim="form.timeout" placeholder="如 7s,选填" />
          </el-form-item>
        </el-col>
      </el-row>

      <template v-if="yamlMode">
        <el-form-item label="YAML" required>
          <div class="block">
            <MonacoYamlInput
              v-model="yamlText"
              :error-line="yamlResult.errorLine"
              :error-message="yamlResult.error"
              height="320px"
            />
            <div class="hint">
              VirtualService 里 spec.http 下的规则:一条,或以「-
              」开头的几条;从集群里直接复制、每行前面带着缩进的也能识别。
              按域名区分的条件(authority /
              headers.host)在下面按集群选域名;Header 修改的值里可以写
              <code>${名称}</code> 引用集群变量;没有 match
              的默认路由在「共用配置」里设置
            </div>
          </div>
        </el-form-item>
        <el-form-item label="检查结果">
          <div class="block">
            <div v-if="!yamlText.trim()" class="hint yaml-empty">
              贴进 YAML 后,这里显示格式是否正确、解析出的规则
            </div>
            <el-alert
              v-else-if="yamlResult.error"
              type="error"
              :closable="false"
              show-icon
              :title="yamlResult.error"
            />
            <template v-else>
              <div class="yaml-ok">
                <el-tag type="success" size="small" disable-transitions
                  >格式正确</el-tag
                >
                <span>共 {{ yamlResult.rules.length }} 条规则</span>
                <template v-if="yamlResult.notes.length">
                  <span class="sub"
                    >已自动处理:{{ yamlResult.notes.join(";") }}</span
                  >
                  <el-button
                    link
                    type="primary"
                    size="small"
                    @click="yamlText = yamlResult.text"
                    >整理格式</el-button
                  >
                </template>
              </div>
              <div
                v-for="(rule, r) in yamlResult.rules"
                :key="r"
                class="yaml-rule"
              >
                <div class="yaml-rule-head">
                  <b>{{
                    yamlResult.rules.length > 1 ? `第 ${r + 1} 条` : "规则"
                  }}</b>
                  {{ yamlRuleSummary(rule) }}
                </div>
                <div
                  v-for="(items, b) in rule.domainLists"
                  :key="b"
                  class="yaml-domains"
                >
                  <div class="sub">
                    条件组 {{ b + 1 }} 的域名按集群选(YAML 里写的是
                    {{ items.map(formatDomain).join("、") }},在哪个集群的 hosts
                    里就给哪个集群选上了)
                  </div>
                  <template v-if="yamlDomains[`${r}-${b}`]">
                    <div
                      v-for="c in clusters"
                      :key="c.k8s_name"
                      class="domain-row"
                    >
                      <span class="domain-cluster" :title="c.k8s_name">
                        <el-tag
                          size="small"
                          :type="ENV_TYPE_TAG[c.env_type]"
                          disable-transitions
                          >{{ ENV_TYPE_LABEL[c.env_type] }}</el-tag
                        >
                        {{ c.k8s_name }}
                      </span>
                      <el-select
                        v-model="yamlDomains[`${r}-${b}`].values[c.k8s_name]"
                        multiple
                        filterable
                        allow-create
                        default-first-option
                        placeholder="从该集群的 hosts 里选,也可以直接输入"
                        class="domain-select"
                      >
                        <el-option
                          v-for="o in domainOptions(
                            yamlDomains[`${r}-${b}`],
                            c
                          )"
                          :key="o.value"
                          :label="o.label"
                          :value="o.value"
                        />
                      </el-select>
                    </div>
                    <div v-if="!clusters.length" class="hint">
                      还没有部署到任何集群:部署时在「编辑 hosts 和域名」里设置
                    </div>
                  </template>
                </div>
              </div>
            </template>
          </div>
        </el-form-item>
      </template>

      <template v-else>
        <el-form-item label="匹配条件">
          <div class="block">
            <el-card
              v-for="(rule, index) in form.match_rules"
              :key="index"
              shadow="never"
              class="sub-card"
            >
              <template #header>
                <div class="sub-head">
                  <span>条件 {{ index + 1 }}(多个条件之间是「或」)</span>
                  <el-button
                    v-if="form.match_rules.length > 1"
                    type="danger"
                    size="small"
                    link
                    :icon="Delete"
                    @click="form.match_rules.splice(index, 1)"
                  />
                </div>
              </template>
              <el-row :gutter="10">
                <el-col :span="4"
                  ><el-checkbox v-model="rule.uri.enabled" label="URI"
                /></el-col>
                <el-col :span="5">
                  <el-select
                    v-model="rule.uri.type"
                    :disabled="!rule.uri.enabled"
                  >
                    <el-option label="prefix" value="prefix" />
                    <el-option label="exact" value="exact" />
                    <el-option label="regex" value="regex" />
                  </el-select>
                </el-col>
                <el-col :span="15">
                  <el-input
                    v-model="rule.uri.value"
                    :disabled="!rule.uri.enabled"
                    placeholder="/user-service/"
                  />
                </el-col>
              </el-row>
              <el-row :gutter="10" class="mt-2">
                <el-col :span="4">
                  <el-checkbox
                    v-model="rule.domain.enabled"
                    label="域名"
                    :disabled="!clusters.length && !rule.domain.enabled"
                  />
                </el-col>
                <el-col :span="20">
                  <div v-if="!rule.domain.enabled" class="hint">
                    {{
                      clusters.length
                        ? "不限域名。按域名区分时勾选,各集群分别从自己的 hosts 里选(多个域名之间是「或」)"
                        : "还没有部署到任何集群:先在「集群与 Hosts」里部署,再按集群选域名"
                    }}
                  </div>
                  <template v-else>
                    <div class="inline">
                      <el-input
                        v-model="rule.domain.keyword"
                        size="small"
                        placeholder="关键字,如服务名"
                        clearable
                        style="width: 220px"
                        @keyup.enter="pickByKeyword(rule)"
                      />
                      <el-button size="small" @click="pickByKeyword(rule)"
                        >各集群按关键字选</el-button
                      >
                    </div>
                    <div
                      v-for="c in clusters"
                      :key="c.k8s_name"
                      class="domain-row"
                    >
                      <span class="domain-cluster" :title="c.k8s_name">
                        <el-tag
                          size="small"
                          :type="ENV_TYPE_TAG[c.env_type]"
                          disable-transitions
                          >{{ ENV_TYPE_LABEL[c.env_type] }}</el-tag
                        >
                        {{ c.k8s_name }}
                      </span>
                      <el-select
                        v-model="rule.domain.values[c.k8s_name]"
                        multiple
                        filterable
                        allow-create
                        default-first-option
                        placeholder="从该集群的 hosts 里选,也可以直接输入"
                        class="domain-select"
                      >
                        <el-option
                          v-for="o in domainOptions(rule.domain, c)"
                          :key="o.value"
                          :label="o.label"
                          :value="o.value"
                        />
                      </el-select>
                    </div>
                  </template>
                </el-col>
              </el-row>
              <el-row :gutter="10" class="mt-2">
                <el-col :span="4"
                  ><el-checkbox v-model="rule.headers.enabled" label="Headers"
                /></el-col>
                <el-col v-if="rule.headers.enabled" :span="20">
                  <el-row
                    v-for="(header, hIndex) in rule.headers.items"
                    :key="hIndex"
                    :gutter="8"
                    class="mb-1"
                  >
                    <el-col :span="7"
                      ><el-input v-model="header.key" placeholder="Header 名"
                    /></el-col>
                    <el-col :span="5">
                      <el-select v-model="header.type">
                        <el-option label="exact" value="exact" />
                        <el-option label="prefix" value="prefix" />
                        <el-option label="regex" value="regex" />
                      </el-select>
                    </el-col>
                    <el-col :span="8"
                      ><el-input v-model="header.value" placeholder="值"
                    /></el-col>
                    <el-col :span="4">
                      <el-button
                        v-if="rule.headers.items.length > 1"
                        link
                        type="danger"
                        :icon="Delete"
                        @click="rule.headers.items.splice(hIndex, 1)"
                      />
                      <el-button
                        link
                        type="primary"
                        :icon="Plus"
                        @click="
                          rule.headers.items.push({
                            key: '',
                            type: 'exact',
                            value: ''
                          })
                        "
                      />
                    </el-col>
                  </el-row>
                </el-col>
              </el-row>
              <div v-if="Object.keys(rule.rest).length" class="kept">
                保留的其他条件:{{ JSON.stringify(rule.rest) }}
              </div>
            </el-card>
            <div class="inline">
              <el-button
                :icon="Plus"
                size="small"
                @click="form.match_rules.push(emptyMatch())"
              >
                添加条件
              </el-button>
              <template v-if="hasDomainBlock && clusters.length > 1">
                <span class="label copy-label">复制域名</span>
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
                  @click="copyDomains"
                  >复制</el-button
                >
              </template>
            </div>
          </div>
        </el-form-item>

        <el-row :gutter="16">
          <el-col :span="10">
            <el-form-item label="URI 重写">
              <div class="inline">
                <el-checkbox
                  v-model="form.rewrite.enabled"
                  @change="onRewriteToggle"
                />
                <el-input
                  v-model="form.rewrite.uri"
                  :disabled="!form.rewrite.enabled"
                  placeholder="重写后的 URI,如 /"
                />
              </div>
            </el-form-item>
          </el-col>
          <el-col :span="14">
            <el-form-item label="名称" :required="form.rewrite.enabled">
              <div class="inline">
                <el-input
                  v-model.trim="form.name"
                  :disabled="!form.rewrite.enabled"
                  :placeholder="
                    form.rewrite.enabled
                      ? '访问日志里展示的原始前缀'
                      : '不重写时不设置名称'
                  "
                />
                <el-button
                  v-if="form.rewrite.enabled"
                  :disabled="!suggestedName"
                  @click="form.name = suggestedName"
                >
                  按前缀生成
                </el-button>
              </div>
              <div v-if="!form.rewrite.enabled && form.name" class="warn-tip">
                这条规则没用重写却设置了名称,保存时会清空名称;如果需要名称请启用重写
              </div>
            </el-form-item>
          </el-col>
        </el-row>

        <el-form-item label="转发类型">
          <el-radio-group v-model="form.forward_type">
            <el-radio-button value="route">route</el-radio-button>
            <el-radio-button value="delegate">delegate</el-radio-button>
          </el-radio-group>
        </el-form-item>

        <el-form-item v-if="form.forward_type === 'route'" label="转发目标">
          <div class="block">
            <el-card
              v-for="(target, index) in form.forward_detail"
              :key="index"
              shadow="never"
              class="sub-card"
            >
              <template #header>
                <div class="sub-head">
                  <span>目标 {{ index + 1 }}</span>
                  <el-button
                    v-if="form.forward_detail.length > 1"
                    type="danger"
                    size="small"
                    link
                    :icon="Delete"
                    @click="form.forward_detail.splice(index, 1)"
                  />
                </div>
              </template>
              <div v-if="target.rawHost" class="inline">
                <span class="label">Host</span>
                <el-input v-model="target.rawHost" />
              </div>
              <div v-else class="inline">
                <el-select
                  v-model="target.service"
                  filterable
                  allow-create
                  default-first-option
                  placeholder="服务名(先选命名空间)"
                  style="flex: 2"
                  @focus="loadServices(target.namespace)"
                >
                  <el-option
                    v-for="s in serviceOptions"
                    :key="s"
                    :label="s"
                    :value="s"
                  />
                </el-select>
                <span>.</span>
                <el-select
                  v-model="target.namespace"
                  filterable
                  allow-create
                  default-first-option
                  placeholder="命名空间"
                  style="flex: 1"
                  @change="loadServices(target.namespace)"
                >
                  <el-option
                    v-for="ns in namespaceOptions"
                    :key="ns"
                    :label="ns"
                    :value="ns"
                  />
                </el-select>
                <span>.svc.cluster.local</span>
              </div>
              <div class="inline mt-2">
                <span class="label">端口</span>
                <el-input-number
                  v-model="target.port"
                  :min="1"
                  :max="65535"
                  controls-position="right"
                  style="width: 140px"
                />
                <el-button
                  v-if="!target.rawHost"
                  :icon="Refresh"
                  title="获取服务第一个端口"
                  @click="refreshPort(target)"
                />
                <el-checkbox
                  v-model="target.subset.enabled"
                  label="Subset"
                  class="ml-4"
                />
                <el-input
                  v-model="target.subset.value"
                  :disabled="!target.subset.enabled"
                  style="width: 120px"
                />
                <el-checkbox
                  v-model="target.weight.enabled"
                  label="权重"
                  class="ml-4"
                />
                <el-input-number
                  v-model="target.weight.value"
                  :disabled="!target.weight.enabled"
                  :min="0"
                  :max="100"
                  controls-position="right"
                  style="width: 110px"
                />
              </div>
              <div class="mt-2">
                <el-checkbox
                  v-model="target.headers.enabled"
                  label="修改请求头 / 响应头(只对这个目标)"
                />
                <HeaderOpsEditor
                  v-if="target.headers.enabled"
                  v-model="target.headers.ops"
                  :variables="varOptions"
                  class="mt-1"
                  @manage-vars="emit('manage-vars')"
                />
              </div>
              <div
                v-if="
                  Object.keys(target.rest).length ||
                  Object.keys(target.destRest).length
                "
                class="kept"
              >
                保留的其他字段:{{
                  JSON.stringify({
                    ...target.rest,
                    destination: target.destRest
                  })
                }}
              </div>
            </el-card>
            <el-button
              :icon="Plus"
              size="small"
              @click="form.forward_detail.push(emptyTarget())"
            >
              添加目标
            </el-button>
          </div>
        </el-form-item>

        <el-row v-else :gutter="16">
          <el-col :span="12">
            <el-form-item label="下级 VS">
              <el-input v-model.trim="form.delegate_name" placeholder="名称" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="命名空间">
              <el-input
                v-model.trim="form.delegate_namespace"
                placeholder="下级 VS 的命名空间"
              />
            </el-form-item>
          </el-col>
        </el-row>

        <el-form-item label="Header 修改">
          <div class="block">
            <div class="inline">
              <el-checkbox
                v-model="form.headers.enabled"
                label="修改请求头 / 响应头"
              />
              <span class="inline-hint">{{
                form.forward_type === "route"
                  ? "对这条规则的所有转发目标生效;只对某个目标生效的,在上面的转发目标里设置"
                  : "对这条规则生效"
              }}</span>
            </div>
            <HeaderOpsEditor
              v-if="form.headers.enabled"
              v-model="form.headers.ops"
              :variables="varOptions"
              class="mt-1"
              @manage-vars="emit('manage-vars')"
            />
          </div>
        </el-form-item>

        <el-form-item v-if="extraYaml" label="其他字段">
          <div class="block">
            <div class="hint">表单不支持编辑这些字段,保存和下发时原样保留</div>
            <pre class="extra">{{ extraYaml }}</pre>
          </div>
        </el-form-item>
      </template>
    </el-form>
    <template #footer>
      <span v-if="!yamlMode" class="ref-env"
        >服务 / 端口候选来自集群:{{ refEnv || "无" }}</span
      >
      <el-button @click="visible = false">取消</el-button>
      <el-button type="primary" :loading="saving" @click="save">{{
        yamlMode && yamlResult.rules.length > 1
          ? `添加 ${yamlResult.rules.length} 条规则`
          : "保存"
      }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.block {
  width: 100%;
}

.sub-card {
  margin-bottom: 8px;
}

.sub-card :deep(.el-card__header) {
  padding: 6px 12px;
}

.sub-card :deep(.el-card__body) {
  padding: 10px 12px;
}

.sub-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 13px;
}

.inline {
  display: flex;
  gap: 8px;
  align-items: center;
  width: 100%;
}

.label {
  flex: none;
  font-size: 13px;
  color: var(--el-text-color-regular);
}

.copy-label {
  margin-left: 12px;
}

.domain-row {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-top: 6px;
}

.domain-cluster {
  display: flex;
  flex: none;
  gap: 4px;
  align-items: center;
  width: 210px;
  overflow: hidden;
  font-size: 13px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.domain-select {
  flex: 1;
  min-width: 0;
}

.kept,
.hint {
  margin-top: 6px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  word-break: break-all;
}

.inline-hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.priority-hint {
  font-size: 12px;
  line-height: 32px;
  color: var(--el-text-color-secondary);
}

.hint code {
  font-family: Consolas, Monaco, monospace;
  color: var(--el-text-color-regular);
}

.yaml-empty {
  margin-top: 0;
  line-height: 32px;
}

.yaml-ok {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  font-size: 13px;
}

.yaml-ok .sub {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.yaml-rule {
  padding: 6px 10px;
  margin-top: 8px;
  font-size: 13px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 4px;
}

.yaml-rule-head {
  line-height: 20px;
  word-break: break-all;
}

.yaml-domains {
  margin-top: 6px;
}

.yaml-domains .sub {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.extra {
  max-height: 200px;
  padding: 6px 8px;
  margin: 4px 0 0;
  overflow: auto;
  font-size: 12px;
  background: var(--el-fill-color-light);
  border-radius: 4px;
}

.warn-tip {
  font-size: 12px;
  line-height: 18px;
  color: var(--el-color-warning);
}

.ref-env {
  float: left;
  font-size: 12px;
  line-height: 32px;
  color: var(--el-text-color-secondary);
}
</style>
