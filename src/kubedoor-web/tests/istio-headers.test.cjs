const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const { test } = require("node:test");

const { transformSync } = Module.createRequire(require.resolve("vite/package.json"))("esbuild");

function compileTs(file) {
  const sourcePath = path.resolve(__dirname, "../src/views/istio/level1-vs", file);
  const output = transformSync(fs.readFileSync(sourcePath, "utf8"), {
    loader: "ts",
    target: "es2020",
    format: "cjs"
  });
  const loaded = new Module(sourcePath, module);
  loaded.paths = Module._nodeModulePaths(path.dirname(sourcePath));
  loaded._compile(output.code, sourcePath);
  return loaded.exports;
}
const H = compileTs("headerOps.ts");

const HEADERS = {
  request: { set: { "X-Forwarded-Proto": "https" } },
  response: {
    remove: ["x-frame-options"],
    set: { "content-security-policy": "frame-ancestors 'self' https://a.example.com" }
  }
};

const rows = form => H.HEADER_SIDES.map(side => form[side].map(r => [side, r.op, r.name, r.value])).flat();

test("解析:每个头一行,保持原来的顺序", () => {
  const form = H.parseHeaderOps(HEADERS);
  assert.deepEqual(rows(form), [
    ["request", "set", "X-Forwarded-Proto", "https"],
    ["response", "remove", "x-frame-options", ""],
    ["response", "set", "content-security-policy", "frame-ancestors 'self' https://a.example.com"]
  ]);
  assert.deepEqual(form.rest, {});
  assert.deepEqual(H.parseHeaderOps(null), H.emptyHeaderOps());
});

test("解析再生成:内容不变(键的先后不算)", () => {
  const built = H.buildHeaderOps(H.parseHeaderOps(HEADERS));
  assert.equal(built.error, "");
  assert.deepEqual(built.value, HEADERS);
});

test("表单不认识的字段原样带回", () => {
  const headers = { request: { set: { a: "1" }, future: { x: 1 } }, other: true, response: "bad" };
  const form = H.parseHeaderOps(headers);
  assert.deepEqual(form.rest, { other: true, response: "bad" });
  assert.deepEqual(form.sideRest.request, { future: { x: 1 } });
  assert.deepEqual(H.buildHeaderOps(form).value, headers);
});

test("空行忽略,全空时不修改;值里的换行换成空格", () => {
  const form = H.emptyHeaderOps();
  form.request.push(H.emptyHeaderRow(), H.emptyHeaderRow("remove"));
  assert.deepEqual(H.buildHeaderOps(form), { value: null, error: "" });
  form.response.push({ op: "add", name: " X-A ", value: " a\n  b \r\n" });
  assert.deepEqual(H.buildHeaderOps(form).value, { response: { add: { "X-A": "a b" } } });
});

test("默认内容:请求头 set X-Forwarded-Proto: https", () => {
  assert.deepEqual(H.buildHeaderOps(H.defaultHeaderOps()).value, {
    request: { set: { "X-Forwarded-Proto": "https" } }
  });
});

test("出错时提示哪一侧第几行", () => {
  const check = (side, row, message, where = "") => {
    const form = H.emptyHeaderOps();
    form[side].push({ op: "set", name: "X-Ok", value: "1" }, row);
    const built = H.buildHeaderOps(form, where);
    assert.equal(built.value, null);
    assert.ok(built.error.includes(message), `${built.error} 里没有 ${message}`);
  };
  check("request", { op: "set", name: "", value: "v" }, "请求头第 2 行没填头名");
  check("request", { op: "set", name: "X A", value: "v" }, "请求头第 2 行的 X A 只能用字母、数字");
  check("request", { op: "set", name: ":path", value: "/" }, "伪头部");
  check("request", { op: "remove", name: "Host", value: "" }, "只能在请求头的 set / add 里修改");
  check("response", { op: "set", name: "host", value: "x" }, "只能在请求头的 set / add 里修改");
  check("response", { op: "set", name: "X-B", value: "" }, "响应头第 2 行的 X-B 没填值");
  check("response", { op: "set", name: "X-B", value: "50%" }, "的值里有单独的 %");
  check("response", { op: "set", name: "x-ok", value: "2" }, "响应头的 set 里 x-ok 重复了");
  check("request", { op: "set", name: "", value: "v" }, "转发目标 1 的请求头第 2 行", "转发目标 1 的");
});

test("Host / :authority 可以在请求头 set / add 里改写", () => {
  const form = H.emptyHeaderOps();
  form.request.push({ op: "set", name: "Host", value: "new.example.com" }, { op: "add", name: ":authority", value: "x" });
  assert.equal(H.buildHeaderOps(form).error, "");
});

test("同一个头名在不同的操作里可以各出现一次", () => {
  const form = H.emptyHeaderOps();
  form.response.push({ op: "remove", name: "x-a", value: "" }, { op: "set", name: "X-A", value: "1" });
  assert.deepEqual(H.buildHeaderOps(form).value, { response: { set: { "X-A": "1" }, remove: ["x-a"] } });
});

test("值的校验和 Istio 一致:% 本身写成 %%,%XXX% 是变量", () => {
  for (const value of ["", "plain", "100%%", "%HOSTNAME%", "a %REQ(x)% b %%", "tab\there"]) {
    assert.equal(H.headerValueIssue(value), "", value);
  }
  for (const value of ["abc%123", "%", "%START_TIME%%", "a\rb", "del\x7f"]) {
    assert.ok(H.headerValueIssue(value), value);
  }
});

test("列表里的简短描述和搜索用的描述", () => {
  assert.equal(H.headerOpsBrief(HEADERS), "请求 1 · 响应 2");
  assert.equal(H.headerOpsBrief({ response: { remove: ["a"] } }), "响应 1");
  assert.equal(H.headerOpsBrief({ other: 1 }), "见详情");
  assert.equal(H.headerOpsBrief(null), "");
  assert.equal(
    H.describeHeaderOps(HEADERS),
    "请求 set X-Forwarded-Proto: https;响应 remove x-frame-options;" +
      "响应 set content-security-policy: frame-ancestors 'self' https://a.example.com"
  );
});

test("集群变量:值里写 ${名称},写错的提示怎么写", () => {
  for (const value of ["${a}", "frame-ancestors 'self' ${origins}", "${a}${b_2}", "$ {a}", "$a"]) {
    assert.equal(H.headerValueIssue(value), "", value);
  }
  for (const value of ["${a-b}", "${1a}", "x ${", "${}"]) {
    assert.ok(H.headerValueIssue(value).includes("${名称}"), value);
  }
  const form = H.emptyHeaderOps();
  form.response.push({ op: "set", name: "content-security-policy", value: "frame-ancestors 'self' ${mall-origins}" });
  assert.ok(H.buildHeaderOps(form).error.includes("响应头第 1 行的 content-security-policy 的值里的变量要写成"));
});

test("集群变量:找出引用了哪些变量(只看 set / add 的值)", () => {
  assert.deepEqual(H.varRefs("frame-ancestors ${a} ${b} ${a}"), ["a", "b"]);
  assert.deepEqual(H.varRefs(null), []);
  const headers = {
    request: { set: { "X-Env": "${env}" }, remove: ["${not_a_var}"] },
    response: { add: { a: "${origins} x", b: "plain" } },
    other: { set: { c: "${ignored}" } }
  };
  assert.deepEqual(H.headerVarRefs(headers), ["env", "origins"]);
  assert.deepEqual(H.headerVarRefs(undefined), []);
});

test("集群变量:变量名和值的检查", () => {
  for (const name of ["a", "_a1", "mall_origins", "A".repeat(64)]) assert.equal(H.variableNameIssue(name), "", name);
  for (const name of ["", "1a", "a-b", "a.b", "A".repeat(65)]) assert.ok(H.variableNameIssue(name), name);
  assert.equal(H.variableValueIssue("https://a.example.com https://b.example.com"), "");
  assert.equal(H.variableValueIssue("x ${y}"), "里不能再引用变量");
  assert.ok(H.variableValueIssue("50%").includes("单独的 %"));
  assert.ok(H.variableValueIssue("x".repeat(H.VAR_VALUE_MAX + 1)).includes("太长"));
});

test("插入变量:插到光标处,有选中的文字就替换;位置不对按末尾算", () => {
  const token = H.varToken("mall_origins");
  assert.equal(token, "${mall_origins}");
  const text = "frame-ancestors 'self' ";
  // 没点过输入框:光标在末尾
  assert.deepEqual(H.insertText(text, text.length, text.length, token), {
    value: "frame-ancestors 'self' ${mall_origins}",
    caret: text.length + token.length
  });
  // 插在中间
  assert.deepEqual(H.insertText("ab", 1, 1, "${x}"), { value: "a${x}b", caret: 5 });
  // 替换选中的文字
  assert.deepEqual(H.insertText("a OLD b", 2, 5, "${x}"), { value: "a ${x} b", caret: 6 });
  // 空值
  assert.deepEqual(H.insertText("", 0, 0, "${x}"), { value: "${x}", caret: 4 });
  // 越界、倒序、不是整数
  assert.deepEqual(H.insertText("ab", 9, 9, "${x}"), { value: "ab${x}", caret: 6 });
  assert.deepEqual(H.insertText("abcd", 3, 1, "${x}"), { value: "abc${x}d", caret: 7 });
  assert.deepEqual(H.insertText("ab", NaN, NaN, "${x}"), { value: "ab${x}", caret: 6 });
  assert.deepEqual(H.insertText("ab", -1, 1, "${x}"), { value: "ab${x}", caret: 6 });
});

test("插入变量的菜单:变量名排序,每个变量列出每个集群的值", () => {
  const clusters = [
    { k8s_name: "beta-k", env_type: "test", variables: { origins: "https://t.example.com", env: "beta" } },
    { k8s_name: "prod-a", env_type: "prod", variables: { origins: "https://www.example.com" } },
    { k8s_name: "prod-b", env_type: "prod" },
    { k8s_name: "prod-c", env_type: "prod", variables: null }
  ];
  assert.deepEqual(H.variableOptions(clusters), [
    {
      name: "env",
      values: [
        { k8s_name: "beta-k", env_type: "test", value: "beta" },
        { k8s_name: "prod-a", env_type: "prod", value: "" },
        { k8s_name: "prod-b", env_type: "prod", value: "" },
        { k8s_name: "prod-c", env_type: "prod", value: "" }
      ]
    },
    {
      name: "origins",
      values: [
        { k8s_name: "beta-k", env_type: "test", value: "https://t.example.com" },
        { k8s_name: "prod-a", env_type: "prod", value: "https://www.example.com" },
        { k8s_name: "prod-b", env_type: "prod", value: "" },
        { k8s_name: "prod-c", env_type: "prod", value: "" }
      ]
    }
  ]);
  assert.deepEqual(H.variableOptions([]), []);
  assert.deepEqual(H.variableOptions([{ k8s_name: "a", env_type: "test", variables: {} }]), []);
});
