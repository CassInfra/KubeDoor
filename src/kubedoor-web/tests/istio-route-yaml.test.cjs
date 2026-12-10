const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const { test } = require("node:test");

const { transformSync } = Module.createRequire(require.resolve("vite/package.json"))("esbuild");
const { load } = require("js-yaml");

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
const Y = compileTs("routeYaml.ts");
const parse = text => Y.parseRulesYaml(text, load);

// 开头那两条规则(域名换成示例):第一条只按路径,第二条 authority + uri
const RULES = [
  "- headers:",
  "    request:",
  "      set:",
  "        X-Forwarded-Proto: https",
  "    response:",
  "      remove:",
  "        - x-frame-options",
  "      set:",
  "        content-security-policy: frame-ancestors 'self' https://a.example.com",
  "  match:",
  "    - uri:",
  "        prefix: /mall/public/h5/wecom/",
  "    - uri:",
  "        prefix: /bff/web",
  "  route:",
  "    - destination:",
  "        host: web-agent.infra.svc.cluster.local",
  "        port:",
  "          number: 10000",
  "  timeout: 30s",
  "- headers:",
  "    request:",
  "      set:",
  "        X-Forwarded-Proto: https",
  "  match:",
  "    - authority:",
  "        exact: beta.example.com",
  "      uri:",
  "        prefix: /api/proxy/web",
  "  route:",
  "    - destination:",
  "        host: agent.infra.svc.cluster.local",
  "        port:",
  "          number: 10000",
  "  timeout: 30s"
];

function checkRules(result) {
  assert.equal(result.error, "");
  assert.equal(result.rules.length, 2);
  const [first, second] = result.rules;
  assert.deepEqual(first.template, [
    { uri: { prefix: "/mall/public/h5/wecom/" } },
    { uri: { prefix: "/bff/web" } }
  ]);
  assert.deepEqual(first.domainLists, []);
  assert.equal(first.forwardType, "route");
  assert.equal(first.forwardDetail[0].destination.port.number, 10000);
  assert.equal(first.timeout, "30s");
  assert.deepEqual(first.headers.response.remove, ["x-frame-options"]);
  assert.equal(first.name, null);
  assert.equal(first.extra, null);
  assert.deepEqual(second.template, [{ uri: { prefix: "/api/proxy/web" }, [Y.DOMAIN_KEY]: true }]);
  assert.deepEqual(second.domainLists, [[{ field: "authority", op: "exact", value: "beta.example.com" }]]);
}

test("直接写的列表:两条规则,第二条的 authority 变成按集群的域名块", () => {
  const result = parse(RULES.join("\n"));
  checkRules(result);
  assert.deepEqual(result.notes, []);
});

test("从 VirtualService 里复制的:每行开头统一多了几个空格", () => {
  const result = parse(RULES.map(line => `    ${line}`).join("\n"));
  checkRules(result);
  assert.deepEqual(result.notes, ["去掉了每行开头统一的 4 个空格"]);
  assert.equal(result.text, RULES.join("\n"));
});

test("从行中间开始复制的:第一行少了缩进,按下面几行补齐", () => {
  const lines = RULES.map(line => `  ${line}`);
  lines[0] = lines[0].trimStart();
  const result = parse(lines.join("\n"));
  checkRules(result);
  assert.deepEqual(result.notes, [
    "第一行少了缩进(从行中间开始复制的),已按下面几行补齐",
    "去掉了每行开头统一的 2 个空格"
  ]);
  // 只有一条规则时第一行也能补齐(下面没有同级的「- 」)
  const single = RULES.slice(0, 20).map(line => `  ${line}`);
  single[0] = single[0].trimStart();
  assert.equal(parse(single.join("\n")).rules.length, 1);
  // 不带「- 」的一条规则:第一行和下面的键对齐
  const mapping = RULES.slice(0, 20).map(line => `      ${line.slice(2)}`);
  mapping[0] = mapping[0].trimStart();
  const one = parse(mapping.join("\n"));
  assert.equal(one.error, "");
  assert.equal(one.rules[0].timeout, "30s");
});

test("换行符、Tab、带着 http:、只有一条规则也能识别", () => {
  const crlf = parse(RULES.join("\r\n"));
  checkRules(crlf);
  const tabs = parse(RULES.map(line => line.replace(/^ {2}/, "\t")).join("\n"));
  assert.equal(tabs.error, "");
  assert.ok(tabs.notes.includes("行首的 Tab 换成了两个空格"));
  const http = parse(["http:", ...RULES.map(line => `  ${line}`)].join("\n"));
  checkRules(http);
  const single = parse(RULES.slice(0, 20).map(line => line.slice(2)).join("\n"));
  assert.equal(single.error, "");
  assert.equal(single.rules.length, 1);
});

test("YAML 写错:给出第几行,标在编辑框里", () => {
  const lines = RULES.slice(0, 20);
  lines[9] = "   match:"; // 缩进对不上
  const result = parse(lines.join("\n"));
  assert.equal(result.rules.length, 0);
  assert.ok(result.error.startsWith("YAML 格式有误(第 "), result.error);
  assert.ok(result.errorLine >= 9 && result.errorLine <= 11, String(result.errorLine));
  assert.ok(result.error.includes("缩进不对"), result.error);
  assert.equal(parse("   \n# 只有注释\n").error, "请填写规则的 YAML");
});

test("结构不对的规则给出原因", () => {
  const errors = [
    ["route: [{destination: {host: a}}]", "规则没有 match"],
    ["match: [{uri: {prefix: /a}}]", "没有转发目标"],
    ["match: [{uri: {prefix: /a}}]\nroute: [{destination: {host: a}}]\nredirect: {uri: /b}", "route、redirect 只能用一个"],
    ["match: [{uri: {prefix: /a}}]\nroute: [{weight: 1}]", "route 第 1 个目标没有 destination.host"],
    ["match: [{uri: {prefix: /a}}]\nroute: [{destination: {host: a}}]\nname: /a", "没用重写却写了名称"],
    ["match: [{uri: {prefix: /a}}]\nroute: [{destination: {host: a}}]\nrewrite: {uri: /}", "用了重写但没有名称"],
    ["match: [{uri: {prefix: /a}}]\nroute: [{destination: {host: a}}]\ntimeout: 30", "超时 30 要带单位"],
    ["match: [a]\nroute: [{destination: {host: a}}]", "match 里每一项都要是对象"],
    ["hosts: [a.example.com]\nhttp: []", "这是整个 VirtualService"],
    ["just text", "要填规则的 YAML"],
    ["- match: [{uri: {prefix: /a}}]\n  route: [{destination: {host: a}}]\n- route: [{destination: {host: b}}]", "第 2 条规则没有 match"]
  ];
  for (const [text, message] of errors) {
    const result = parse(text);
    assert.ok(result.error.includes(message), `${text} → ${result.error}`);
    assert.equal(result.errorLine, null);
  }
  const many = Array.from({ length: Y.MAX_RULES + 1 }, () => "- match: [{uri: {prefix: /a}}]\n  route: [{destination: {host: a}}]");
  assert.ok(parse(many.join("\n")).error.includes(`一次最多添加 ${Y.MAX_RULES} 条规则`));
});

test("表单不支持的字段原样放进 extra;redirect 不用转发目标", () => {
  const result = parse(
    [
      "match: [{uri: {prefix: /a}}]",
      "route: [{destination: {host: a}}]",
      "retries: {attempts: 3, perTryTimeout: 2s}",
      "corsPolicy: {allowOrigins: [{exact: '*'}]}",
      "name: /a",
      "rewrite: {uri: /}"
    ].join("\n")
  );
  assert.equal(result.error, "");
  assert.deepEqual(result.rules[0].extra, {
    retries: { attempts: 3, perTryTimeout: "2s" },
    corsPolicy: { allowOrigins: [{ exact: "*" }] }
  });
  assert.equal(result.rules[0].name, "/a");
  const redirect = parse("match: [{uri: {exact: /old}}]\nredirect: {uri: /new}").rules[0];
  assert.equal(redirect.forwardType, null);
  assert.deepEqual(redirect.extra, { redirect: { uri: "/new" } });
  const delegate = parse("match: [{uri: {prefix: /d}}]\ndelegate: {name: sub, namespace: ns}").rules[0];
  assert.equal(delegate.forwardType, "delegate");
  assert.deepEqual(delegate.forwardDetail, { name: "sub", namespace: "ns" });
});

test("域名条件和后端 split_match 一样拆成域名块", () => {
  const cases = [
    // authority 和 headers.host 混用:相邻、其余条件相同的合成一块
    [
      [{ headers: { host: { exact: "p.example.com" } } }, { authority: { exact: "b.example.com" } }],
      [{ [Y.DOMAIN_KEY]: true }],
      [2]
    ],
    // 两块:其余条件不同
    [
      [
        { headers: { host: { exact: "passport.example.com" } } },
        { headers: { host: { exact: "api.example.com" } }, uri: { prefix: "/passport" } },
        { authority: { exact: "api-k.example.com" }, uri: { prefix: "/passport" } }
      ],
      [{ [Y.DOMAIN_KEY]: true }, { uri: { prefix: "/passport" }, [Y.DOMAIN_KEY]: true }],
      [1, 2]
    ],
    // 同时写了 authority 和 headers.host、不是字符串匹配的:原样留在模板里
    [
      [{ authority: { exact: "a.example.com" }, headers: { host: { exact: "b.example.com" } } }, { authority: { exact: "" } }],
      [{ authority: { exact: "a.example.com" }, headers: { host: { exact: "b.example.com" } } }, { authority: { exact: "" } }],
      []
    ]
  ];
  for (const [match, template, sizes] of cases) {
    const [got, lists] = Y.splitMatch(match);
    assert.deepEqual(got, template);
    assert.deepEqual(lists.map(items => items.length), sizes);
  }
  // 带 header 条件的域名块:host 拿掉,其余 header 留在模板里
  const [template, lists] = Y.splitMatch([{ headers: { host: { prefix: "api." }, "x-env": { exact: "gray" } } }]);
  assert.deepEqual(template, [{ headers: { "x-env": { exact: "gray" } }, [Y.DOMAIN_KEY]: true }]);
  assert.deepEqual(lists, [[{ field: "host", op: "prefix", value: "api." }]]);
});
