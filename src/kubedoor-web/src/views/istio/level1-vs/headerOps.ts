/**
 * Istio 的 headers(规则或转发目标上的请求头 / 响应头修改)和表单之间的转换。
 * 每一侧(请求头 / 响应头)是一组行,每行选 set / add / remove;校验规则和 Istio 一致,后端还会再查一遍
 * (istio_route/spec.py 的 clean_headers)。纯函数、不 import 别的模块(单测按单文件编译)。
 */

export type HeaderSide = "request" | "response";
export type HeaderOp = "set" | "add" | "remove";

export interface HeaderRow {
  op: HeaderOp;
  name: string;
  value: string;
}

export interface HeaderOpsForm {
  request: HeaderRow[];
  response: HeaderRow[];
  /** 表单不认识的字段,保存时原样带回:request / response 以外的键 */
  rest: Record<string, any>;
  /** 同上:两侧 set / add / remove 以外的键 */
  sideRest: Record<HeaderSide, Record<string, any>>;
}

export const HEADER_SIDES: HeaderSide[] = ["request", "response"];
export const HEADER_OPS: HeaderOp[] = ["set", "add", "remove"];

export const HEADER_SIDE_META: Record<
  HeaderSide,
  { label: string; desc: string }
> = {
  request: { label: "请求头", desc: "转发给后端服务之前修改" },
  response: { label: "响应头", desc: "返回给调用方之前修改" }
};

export const HEADER_OP_META: Record<HeaderOp, { label: string; desc: string }> =
  {
    set: { label: "set 设置", desc: "设置成这个值,已有同名的覆盖" },
    add: {
      label: "add 追加",
      desc: "追加一个值,保留已有的(多个值用逗号连起来)"
    },
    remove: { label: "remove 删除", desc: "删除这个头" }
  };

const SIDE_SHORT: Record<HeaderSide, string> = {
  request: "请求",
  response: "响应"
};
/** HTTP 头名的 token 字符(RFC 7230),和 Istio 校验头名用的一样 */
const TOKEN = /^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/;
/** 集群变量:名称只能用字母、数字、下划线,不能以数字开头;Header 修改的值里写 ${名称},下发时代入各集群的值 */
const VAR_NAME = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;
const VAR_REF = /\$\{([A-Za-z_][A-Za-z0-9_]{0,63})\}/g;
/** 变量值最多几个字符(和后端一致) */
export const VAR_VALUE_MAX = 4000;

const isObject = (value: unknown): value is Record<string, any> =>
  !!value && typeof value === "object" && !Array.isArray(value);

export function emptyHeaderRow(op: HeaderOp = "set"): HeaderRow {
  return { op, name: "", value: "" };
}

export function emptyHeaderOps(): HeaderOpsForm {
  return {
    request: [],
    response: [],
    rest: {},
    sideRest: { request: {}, response: {} }
  };
}

/** 勾选时的默认内容:请求头 set X-Forwarded-Proto: https(网关已经卸载了 TLS,告诉后端原始请求是 https) */
export function defaultHeaderOps(): HeaderOpsForm {
  const form = emptyHeaderOps();
  form.request.push({ op: "set", name: "X-Forwarded-Proto", value: "https" });
  return form;
}

/** headers → 表单:set / add 的每个头一行,remove 的每个名字一行,保持原来的顺序 */
export function parseHeaderOps(headers: unknown): HeaderOpsForm {
  const form = emptyHeaderOps();
  if (!isObject(headers)) return form;
  for (const [key, ops] of Object.entries(headers)) {
    if (!HEADER_SIDES.includes(key as HeaderSide) || !isObject(ops)) {
      form.rest[key] = ops;
      continue;
    }
    const side = key as HeaderSide;
    for (const [op, spec] of Object.entries(ops)) {
      if (
        op === "remove" &&
        Array.isArray(spec) &&
        spec.every(name => typeof name === "string")
      ) {
        form[side].push(
          ...spec.map(name => ({ op: "remove" as const, name, value: "" }))
        );
      } else if ((op === "set" || op === "add") && isObject(spec)) {
        const kind: HeaderOp = op;
        form[side].push(
          ...Object.entries(spec).map(([name, value]) => ({
            op: kind,
            name,
            value: value === null || value === undefined ? "" : String(value)
          }))
        );
      } else {
        form.sideRest[side][op] = spec;
      }
    }
  }
  return form;
}

/** 头名的问题(和 Istio 的校验一致),没问题返回空串 */
export function headerNameIssue(
  side: HeaderSide,
  op: HeaderOp,
  name: string
): string {
  const lower = name.toLowerCase();
  if (lower === "host" || lower === ":authority") {
    return side === "request" && op !== "remove"
      ? ""
      : "只能在请求头的 set / add 里修改(改写域名)";
  }
  if (name.startsWith(":")) return "是冒号开头的伪头部,不能修改";
  if (!TOKEN.test(name)) return "只能用字母、数字和 - _ . 等符号,不能有空格";
  return "";
}

/** 头的值的问题(和 Istio 的校验一致):不能有控制字符;Envoy 把 %XXX% 当变量,% 本身要写成 %%。
 *  另外 ${ 只能用来引用集群变量(${名称}) */
export function headerValueIssue(value: string): string {
  for (const ch of value) {
    const code = ch.charCodeAt(0);
    if ((code < 32 && ch !== "\t") || code === 127)
      return "不能有换行等控制字符";
  }
  if (value.replace(VAR_REF, "").includes("${"))
    return "里的变量要写成 ${名称},名称只能用字母、数字和下划线,不能以数字开头";
  let index = 0;
  while (index < value.length) {
    if (value[index] !== "%") {
      index += 1;
    } else if (value[index + 1] === "%") {
      index += 2;
    } else {
      const end = value.indexOf("%", index + 1);
      if (end < 0) return "里有单独的 %:Envoy 把 %XXX% 当变量,% 本身要写成 %%";
      index = end + 1;
    }
  }
  return "";
}

/** 值里引用的集群变量(按出现顺序,去重) */
export function varRefs(value: unknown): string[] {
  if (typeof value !== "string") return [];
  return Array.from(new Set(Array.from(value.matchAll(VAR_REF), m => m[1])));
}

/** headers(规则上或转发目标上的)里 set / add 的值引用了哪些集群变量 */
export function headerVarRefs(headers: unknown): string[] {
  const names: string[] = [];
  if (!isObject(headers)) return names;
  for (const side of HEADER_SIDES) {
    const ops = headers[side];
    if (!isObject(ops)) continue;
    for (const op of ["set", "add"]) {
      if (isObject(ops[op]))
        for (const value of Object.values(ops[op]))
          names.push(...varRefs(value));
    }
  }
  return Array.from(new Set(names));
}

/** 集群变量名的问题,没问题返回空串 */
export function variableNameIssue(name: string): string {
  return VAR_NAME.test(name)
    ? ""
    : "只能用字母、数字和下划线,不能以数字开头,最多 64 个字符";
}

/** 集群变量值的问题(值会代入 Header 的值):不能再引用变量,其余同 Header 的值 */
export function variableValueIssue(value: string): string {
  if (value.includes("${")) return "里不能再引用变量";
  if (value.length > VAR_VALUE_MAX) return `太长,最多 ${VAR_VALUE_MAX} 个字符`;
  return headerValueIssue(value);
}

/** 引用变量的写法 ${名称} */
export const varToken = (name: string) => "${" + name + "}";

/** 「插入变量」菜单的一项:变量名和它在各集群的值(没设置的是空串) */
export interface VariableOption<E extends string = string> {
  name: string;
  values: { k8s_name: string; env_type: E; value: string }[];
}

/** 各集群的变量 → 「插入变量」菜单:变量名按字母排序,每个变量列出每个集群的值 */
export function variableOptions<E extends string>(
  clusters: {
    k8s_name: string;
    env_type: E;
    variables?: Record<string, string> | null;
  }[]
): VariableOption<E>[] {
  const names = Array.from(
    new Set(clusters.flatMap(c => Object.keys(c.variables ?? {})))
  ).sort();
  return names.map(name => ({
    name,
    values: clusters.map(c => ({
      k8s_name: c.k8s_name,
      env_type: c.env_type,
      value: c.variables?.[name] ?? ""
    }))
  }));
}

/** 在光标处插入(有选中的文字就替换掉),返回新值和插入后的光标位置;位置不对时按末尾算 */
export function insertText(
  text: string,
  start: number,
  end: number,
  insert: string
): { value: string; caret: number } {
  const valid = (n: number) => Number.isInteger(n) && n >= 0;
  const from = valid(start) ? Math.min(start, text.length) : text.length;
  const to = valid(end) ? Math.min(Math.max(end, from), text.length) : from;
  return {
    value: text.slice(0, from) + insert + text.slice(to),
    caret: from + insert.length
  };
}

/** 值里的换行(粘贴进来的)换成空格,去掉首尾空白:头的值不能换行 */
export function normalizeHeaderValue(value: string) {
  return value.replace(/\s*[\r\n]+\s*/g, " ").trim();
}

/**
 * 表单 → headers;where 是出错时提示的位置前缀(如「转发目标 1 的」)。
 * 名字和值都空的行忽略;全空时 value 为 null(不修改)。error 不为空时表示有问题。
 */
export function buildHeaderOps(
  form: HeaderOpsForm,
  where = ""
): { value: Record<string, any> | null; error: string } {
  const fail = (error: string) => ({ value: null, error });
  const result: Record<string, any> = { ...form.rest };
  for (const side of HEADER_SIDES) {
    const label = `${where}${HEADER_SIDE_META[side].label}`;
    const set: Record<string, string> = {};
    const add: Record<string, string> = {};
    const remove: string[] = [];
    const seen: Record<HeaderOp, Set<string>> = {
      set: new Set(),
      add: new Set(),
      remove: new Set()
    };
    for (const [index, row] of form[side].entries()) {
      const name = row.name.trim();
      const value = row.op === "remove" ? "" : normalizeHeaderValue(row.value);
      if (!name && !value) continue;
      const at = `${label}第 ${index + 1} 行`;
      if (!name) return fail(`${at}没填头名`);
      const nameIssue = headerNameIssue(side, row.op, name);
      if (nameIssue) return fail(`${at}的 ${name} ${nameIssue}`);
      if (row.op !== "remove") {
        if (!value)
          return fail(`${at}的 ${name} 没填值;要删除这个头请选 remove`);
        const valueIssue = headerValueIssue(value);
        if (valueIssue) return fail(`${at}的 ${name} 的值${valueIssue}`);
      }
      const key = name.toLowerCase();
      if (seen[row.op].has(key)) {
        return fail(`${label}的 ${row.op} 里 ${name} 重复了(头名不区分大小写)`);
      }
      seen[row.op].add(key);
      if (row.op === "remove") remove.push(name);
      else (row.op === "set" ? set : add)[name] = value;
    }
    const ops: Record<string, any> = { ...form.sideRest[side] };
    if (Object.keys(set).length) ops.set = set;
    if (Object.keys(add).length) ops.add = add;
    if (remove.length) ops.remove = remove;
    if (Object.keys(ops).length) result[side] = ops;
  }
  return { value: Object.keys(result).length ? result : null, error: "" };
}

/** 列表里的简短描述,如「请求 1 · 响应 2」(各侧修改了几个头) */
export function headerOpsBrief(headers: unknown): string {
  const form = parseHeaderOps(headers);
  const parts = HEADER_SIDES.filter(side => form[side].length).map(
    side => `${SIDE_SHORT[side]} ${form[side].length}`
  );
  return parts.join(" · ") || (isObject(headers) ? "见详情" : "");
}

/** 一行描述每个修改,如「请求 set X-Forwarded-Proto: https;响应 remove x-frame-options」(搜索用) */
export function describeHeaderOps(headers: unknown): string {
  const form = parseHeaderOps(headers);
  return HEADER_SIDES.flatMap(side =>
    form[side].map(
      row =>
        `${SIDE_SHORT[side]} ${row.op} ${row.name}${row.op === "remove" ? "" : `: ${row.value}`}`
    )
  ).join(";");
}
