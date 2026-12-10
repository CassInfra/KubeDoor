/**
 * 规则弹框的 YAML 模式:把粘贴进来的 YAML(VirtualService 里 spec.http 下的一项或几项)整理成组标准规则的各部分。
 *
 * - 识别格式:统一换行符,行首的 Tab 换成空格;去掉每行开头统一的空格(从 VirtualService 里直接复制的一段);
 *   第一行少了缩进(从行中间开始选的)时按下面几行补齐。几种整理方式依次试,用第一个能正确解析的。
 * - 和后端 istio_route/spec.py 的 parse_route / split_match 一致:域名条件(match 里的 authority、headers.host)
 *   按集群设置,模板里写成 {"$domains": true},YAML 里写的域名作为各集群的参考;表单不认识的字段放进 extra 原样保存。
 *
 * 纯函数、不 import 别的模块(单测按单文件编译);YAML 的解析函数(js-yaml 的 load)由调用方传进来。
 */

/** 和 api/istio.ts 的 DOMAIN_KEY 一致(这里不能 import) */
export const DOMAIN_KEY = "$domains";

export interface DomainItem {
  field: "authority" | "host";
  op: "exact" | "prefix" | "regex";
  value: string;
}

export interface ParsedRule {
  name: string | null;
  /** match 模板:域名块写成 {...其余条件, "$domains": true} */
  template: Record<string, any>[];
  /** YAML 里各域名块写的域名(按模板里域名块的顺序) */
  domainLists: DomainItem[][];
  rewrite: Record<string, any> | null;
  forwardType: "route" | "delegate" | null;
  forwardDetail: any;
  timeout: string | null;
  headers: Record<string, any> | null;
  /** 其他字段(retries、corsPolicy、redirect、directResponse 等),原样保存 */
  extra: Record<string, any> | null;
}

export interface YamlResult {
  rules: ParsedRule[];
  /** 有问题时的提示(YAML 写错、结构不对);为空表示可以保存 */
  error: string;
  /** YAML 语法错误所在的行(从 1 开始,和编辑框里的行号一致) */
  errorLine: number | null;
  /** 自动整理了什么,如「去掉了每行开头统一的 4 个空格」 */
  notes: string[];
  /** 实际解析的文本(「整理格式」用) */
  text: string;
}

const STRING_OPS = ["exact", "prefix", "regex"];
const DURATION = /^\d+(\.\d+)?(ns|us|µs|ms|s|m|h)$/;
/** 规则里有自己字段的部分,其余放进 extra(和后端 spec.ROUTE_KEYS 一致) */
const ROUTE_KEYS = [
  "name",
  "match",
  "rewrite",
  "route",
  "delegate",
  "timeout",
  "headers"
];
/** 不用 route / delegate 时的转发写法(和后端 spec.OTHER_FORWARDS 一致) */
const OTHER_FORWARDS = ["redirect", "directResponse"];
export const MAX_RULES = 50;
/** 常见的 YAML 错误原因(js-yaml 的英文)→ 中文 */
const REASONS: [RegExp, string][] = [
  [/bad indentation/, "缩进不对"],
  [/end of the stream or a document separator/, "缩进不对,同一层的内容要对齐"],
  [/implicit key|implicit mapping/, "缩进不对或少了冒号"],
  [/duplicated mapping key/, "有重复的键"],
  [/unexpected end of the stream/, "内容不完整,引号或括号没有配对"]
];

const isObject = (value: unknown): value is Record<string, any> =>
  !!value && typeof value === "object" && !Array.isArray(value);

const clone = <T>(value: T): T =>
  value === undefined ? value : JSON.parse(JSON.stringify(value));

/** 归一化后比较:省略和空值(null / [] / {})视为相同,键的顺序无关(和后端 spec.canonical 一致) */
function cleanValue(value: any): any {
  if (Array.isArray(value)) return value.map(cleanValue);
  if (!isObject(value)) return value;
  const result: Record<string, any> = {};
  for (const key of Object.keys(value).sort()) {
    const item = cleanValue(value[key]);
    const empty =
      item === null ||
      item === undefined ||
      (Array.isArray(item) && !item.length) ||
      (isObject(item) && !Object.keys(item).length);
    if (!empty) result[key] = item;
  }
  return result;
}
const canonical = (value: unknown) => JSON.stringify(cleanValue(value));

// ---------------------------------------------------------------- 域名条件(按集群)
/** match 条目 → [域名条件, 其余条件];没有域名条件、同时写了 authority 和 headers.host、不是单个字符串匹配的返回 null */
function domainCondition(
  entry: unknown
): [DomainItem, Record<string, any>] | null {
  if (!isObject(entry)) return null;
  const rest: Record<string, any> = { ...entry };
  const found: [DomainItem["field"], unknown][] = [];
  if ("authority" in rest) {
    found.push(["authority", rest.authority]);
    delete rest.authority;
  }
  if (isObject(rest.headers) && "host" in rest.headers) {
    const headers = { ...rest.headers };
    found.push(["host", headers.host]);
    delete headers.host;
    if (Object.keys(headers).length) rest.headers = headers;
    else delete rest.headers;
  }
  if (found.length !== 1) return null;
  const [field, cond] = found[0];
  if (!isObject(cond) || Object.keys(cond).length !== 1) return null;
  const [op, value] = Object.entries(cond)[0];
  if (!STRING_OPS.includes(op) || typeof value !== "string" || !value)
    return null;
  return [{ field, op: op as DomainItem["op"], value }, clone(rest)];
}

const blockRest = (block: Record<string, any>) =>
  Object.fromEntries(
    Object.entries(block).filter(([key]) => key !== DOMAIN_KEY)
  );

/** match → [模板, 各域名块的域名]:相邻、除域名外条件相同的条目合成一个域名块;没有域名条件的原样留在模板里 */
export function splitMatch(
  match: unknown[]
): [Record<string, any>[], DomainItem[][]] {
  const template: Record<string, any>[] = [];
  const lists: DomainItem[][] = [];
  for (const entry of match) {
    const parsed = domainCondition(entry);
    if (!parsed) {
      template.push(clone(entry as Record<string, any>));
      continue;
    }
    const [item, rest] = parsed;
    const last = template[template.length - 1];
    if (last?.[DOMAIN_KEY] && canonical(blockRest(last)) === canonical(rest)) {
      lists[lists.length - 1].push(item);
    } else {
      template.push({ ...rest, [DOMAIN_KEY]: true });
      lists.push([item]);
    }
  }
  return [template, lists];
}

// ---------------------------------------------------------------- 识别格式
const indentOf = (line: string) => line.match(/^ */)![0].length;
const isContent = (line: string) =>
  !!line.trim() && !line.trim().startsWith("#");

/** 去掉每行开头统一的空格(只看有内容的行,注释行不算) */
function dedent(lines: string[]): { lines: string[]; removed: number } {
  const indents = lines.filter(isContent).map(indentOf);
  const removed = indents.length ? Math.min(...indents) : 0;
  return {
    lines: lines.map(line =>
      line.trim() ? line.slice(Math.min(removed, indentOf(line))) : ""
    ),
    removed
  };
}

/** 第一行比下面的行缩进少(从行中间开始复制的):按下面几行补齐第一行的缩进,返回几种可能 */
function fixFirstLine(lines: string[]): string[][] {
  const content = lines
    .map((line, index) => ({ line, index }))
    .filter(item => isContent(item.line));
  if (content.length < 2) return [];
  const first = content[0];
  const indent = indentOf(first.line);
  const restMin = Math.min(
    ...content.slice(1).map(item => indentOf(item.line))
  );
  if (restMin <= indent) return [];
  // 「- 」开头的是列表项:它下面的键比「-」多缩进两格;否则和下面的键对齐
  const dash = /^-(\s|$)/.test(first.line.trim());
  const targets = dash ? [restMin - 2, restMin] : [restMin, restMin - 2];
  return targets
    .filter(target => target > indent)
    .map(target =>
      lines.map((line, index) =>
        index === first.index ? " ".repeat(target) + line.trimStart() : line
      )
    );
}

function yamlReason(error: any): string {
  const reason = String(error?.reason || error?.message || error);
  const hint = REASONS.find(([pattern]) => pattern.test(reason));
  return hint ? `${hint[1]}(${reason})` : reason;
}

// ---------------------------------------------------------------- 规则
/** 一条规则 → 组标准规则的各部分;有问题返回提示 */
function parseRule(item: unknown, at: string): ParsedRule | string {
  if (!isObject(item)) return `${at}不是对象,要写成「键: 值」`;
  const match = item.match;
  if (!Array.isArray(match) || !match.length)
    return `${at}没有 match:没有匹配条件的是默认路由,在「共用配置」里设置`;
  if (match.some(entry => !isObject(entry)))
    return `${at}的 match 里每一项都要是对象(如 uri: {prefix: /api/})`;
  const forwards = ["route", "delegate", ...OTHER_FORWARDS].filter(
    key => item[key] !== undefined && item[key] !== null
  );
  if (!forwards.length)
    return `${at}没有转发目标:route、delegate、redirect、directResponse 要有一个`;
  if (forwards.length > 1) return `${at}的 ${forwards.join("、")} 只能用一个`;

  let forwardType: ParsedRule["forwardType"] = null;
  let forwardDetail: any = null;
  if (forwards[0] === "route") {
    if (!Array.isArray(item.route) || !item.route.length)
      return `${at}的 route 要是转发目标的列表(以「- destination:」开头)`;
    for (const [index, target] of item.route.entries()) {
      const host = isObject(target) ? target.destination?.host : null;
      if (typeof host !== "string" || !host)
        return `${at}的 route 第 ${index + 1} 个目标没有 destination.host`;
    }
    forwardType = "route";
    forwardDetail = clone(item.route);
  } else if (forwards[0] === "delegate") {
    if (!isObject(item.delegate) || typeof item.delegate.name !== "string")
      return `${at}的 delegate 要写下级 VirtualService 的 name 和 namespace`;
    forwardType = "delegate";
    forwardDetail = clone(item.delegate);
  }

  if (item.rewrite != null && !isObject(item.rewrite))
    return `${at}的 rewrite 要是对象(如 uri: /)`;
  const rewrite =
    isObject(item.rewrite) && Object.keys(item.rewrite).length
      ? clone(item.rewrite)
      : null;
  const name = item.name == null ? null : String(item.name).trim() || null;
  if (rewrite && !name)
    return `${at}用了重写但没有名称:名称用于访问日志里展示原始前缀,用了重写就要写 name`;
  if (name && !rewrite)
    return `${at}没用重写却写了名称:名称跟着重写走,没用重写就去掉 name`;

  let timeout: string | null = null;
  if (item.timeout != null) {
    const text = String(item.timeout).trim();
    if (typeof item.timeout !== "string" || !DURATION.test(text))
      return `${at}的超时 ${item.timeout} 要带单位,如 30s、1m、500ms`;
    timeout = text;
  }
  if (item.headers != null && !isObject(item.headers))
    return `${at}的 headers 要是对象(request / response)`;

  const [template, domainLists] = splitMatch(match);
  const extra: Record<string, any> = {};
  for (const [key, value] of Object.entries(item)) {
    if (!ROUTE_KEYS.includes(key)) extra[key] = clone(value);
  }
  return {
    name,
    template,
    domainLists,
    rewrite,
    forwardType,
    forwardDetail,
    timeout,
    headers: isObject(item.headers) ? clone(item.headers) : null,
    extra: Object.keys(extra).length ? extra : null
  };
}

/** 解析出来的值 → 规则;可以是一条规则、规则的列表,也可以带着外面的 http: */
export function parseRules(value: unknown): {
  rules: ParsedRule[];
  error: string;
} {
  const fail = (error: string) => ({ rules: [], error });
  let items: unknown[];
  if (Array.isArray(value)) {
    items = value;
  } else if (
    isObject(value) &&
    Array.isArray(value.http) &&
    Object.keys(value).length === 1
  ) {
    items = value.http;
  } else if (
    isObject(value) &&
    ["apiVersion", "kind", "spec", "hosts", "gateways", "http"].some(
      key => key in value
    )
  ) {
    return fail(
      "这是整个 VirtualService:只填 spec.http 下面的规则(以「- 」开头的一项或几项)"
    );
  } else if (isObject(value)) {
    items = [value];
  } else {
    return fail("要填规则的 YAML(「键: 值」),或以「- 」开头的几条规则");
  }
  if (!items.length) return fail("没有规则");
  if (items.length > MAX_RULES) return fail(`一次最多添加 ${MAX_RULES} 条规则`);
  const rules: ParsedRule[] = [];
  for (const [index, item] of items.entries()) {
    const rule = parseRule(
      item,
      items.length > 1 ? `第 ${index + 1} 条规则` : "规则"
    );
    if (typeof rule === "string") return fail(rule);
    rules.push(rule);
  }
  return { rules, error: "" };
}

/**
 * YAML 文本 → 规则:先整理格式(见文件开头),几种整理方式依次试,用第一个解析出来、结构也对的;
 * 都不对时给出第一种的问题。load 是 YAML 的解析函数(js-yaml 的 load)。
 */
export function parseRulesYaml(
  text: string,
  load: (text: string) => unknown
): YamlResult {
  const notes: string[] = [];
  let source = text.replace(/\r\n?/g, "\n");
  if (/^[ ]*\t/m.test(source)) {
    source = source.replace(/^[ \t]+/gm, lead => lead.replace(/\t/g, "  "));
    notes.push("行首的 Tab 换成了两个空格");
  }
  const lines = source.split("\n");
  if (!lines.some(isContent))
    return {
      rules: [],
      error: "请填写规则的 YAML",
      errorLine: null,
      notes,
      text
    };

  const attempts = [
    { lines, note: "" },
    ...fixFirstLine(lines).map(fixed => ({
      lines: fixed,
      note: "第一行少了缩进(从行中间开始复制的),已按下面几行补齐"
    }))
  ];
  let syntax: { message: string; line: number | null } | null = null;
  let fallback: YamlResult | null = null;
  for (const attempt of attempts) {
    const { lines: dedented, removed } = dedent(attempt.lines);
    const candidate = dedented.join("\n");
    let value: unknown;
    try {
      value = load(candidate);
    } catch (error: any) {
      if (!syntax) {
        const line = error?.mark ? Number(error.mark.line) + 1 : null;
        syntax = { message: yamlReason(error), line };
      }
      continue;
    }
    const used = [...notes];
    if (attempt.note) used.push(attempt.note);
    if (removed) used.push(`去掉了每行开头统一的 ${removed} 个空格`);
    const result = {
      ...parseRules(value),
      errorLine: null,
      notes: used,
      text: candidate
    };
    if (!result.error) return result;
    if (!fallback) fallback = result;
  }
  if (fallback) return fallback;
  const where = syntax?.line ? `(第 ${syntax.line} 行)` : "";
  return {
    rules: [],
    error: `YAML 格式有误${where}:${syntax?.message ?? ""}`,
    errorLine: syntax?.line ?? null,
    notes,
    text: source
  };
}
