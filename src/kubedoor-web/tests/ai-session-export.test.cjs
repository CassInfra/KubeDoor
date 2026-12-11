const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const { transformSync } = Module.createRequire(
  require.resolve("vite/package.json")
)("esbuild");

function compile(filename, overrides = {}) {
  const target = path.resolve(__dirname, filename);
  const instance = new Module(target, module);
  instance.paths = Module._nodeModulePaths(path.dirname(target));
  const original = instance.require.bind(instance);
  instance.require = id =>
    Object.hasOwn(overrides, id) ? overrides[id] : original(id);
  instance._compile(
    transformSync(fs.readFileSync(target, "utf8"), {
      loader: "ts",
      format: "cjs",
      target: "es2015"
    }).code,
    target
  );
  return instance.exports;
}

const utils = compile("../src/utils/ai.ts");
const api = compile("../src/api/ai.ts", { "@/utils/ai": utils });

/** 记下 fetch 的请求，按脚本回复 */
function stubFetch(responses) {
  const calls = [];
  const previous = global.fetch;
  global.fetch = async (url, init) => {
    calls.push({ url, init });
    const reply = responses.shift();
    if (!reply) throw new Error(`unexpected request ${url}`);
    const status = reply.status ?? 200;
    const headers = reply.headers || {};
    return {
      ok: status < 400,
      status,
      headers: { get: name => headers[name.toLowerCase()] ?? null },
      json: async () => JSON.parse(reply.body),
      text: async () => reply.body
    };
  };
  return {
    calls,
    restore() {
      global.fetch = previous;
    }
  };
}

test("exportFileName 去掉路径分隔符和非法字符，空标题回退为 session", () => {
  const date = new Date(2026, 10, 27, 9, 5);
  assert.equal(
    utils.exportFileName("登录认证失败", date),
    "kubedoor-ai-登录认证失败-20261127-0905.md"
  );
  assert.equal(
    utils.exportFileName('a/b\\c:d*e?f"g<h>i|j', date),
    "kubedoor-ai-a-b-c-d-e-f-g-h-i-j-20261127-0905.md"
  );
  assert.equal(
    utils.exportFileName("  wms   gateway  ", date),
    "kubedoor-ai-wms-gateway-20261127-0905.md"
  );
  assert.equal(
    utils.exportFileName("", date),
    "kubedoor-ai-session-20261127-0905.md"
  );
  assert.equal(
    utils.exportFileName("x".repeat(100), date).length,
    "kubedoor-ai-".length + 60 + "-20261127-0905.md".length
  );
  assert.ok(!utils.exportFileName("../etc/passwd", date).includes("/"));
});

test("extractAnalysisPrompt 取第 0 节到下一个二级标题，缺第 0 节返回空串", () => {
  const markdown = [
    "# KubeDoor AI 会话复盘包",
    "",
    "> 导出时间",
    "",
    "## 0. 给编码 Agent 的任务说明",
    "",
    "请分析这次会话。",
    "1. 工具选择",
    "### 输出格式",
    "- P0/P1/P2",
    "",
    "## 1. 会话概览",
    "- 轮数：2",
    "",
    "## 2. 时间线"
  ].join("\r\n");
  assert.equal(
    utils.extractAnalysisPrompt(markdown),
    [
      "## 0. 给编码 Agent 的任务说明",
      "",
      "请分析这次会话。",
      "1. 工具选择",
      "### 输出格式",
      "- P0/P1/P2"
    ].join("\n")
  );
  // 第 0 节在末尾（没有下一个二级标题）也要能取到
  assert.equal(
    utils.extractAnalysisPrompt("## 1. 概览\n## 0、任务\n正文"),
    "## 0、任务\n正文"
  );
  assert.equal(utils.extractAnalysisPrompt("## 1. 概览\n没有第 0 节"), "");
  assert.equal(utils.extractAnalysisPrompt(""), "");
  // 服务端把任务说明放在 ```text 围栏里：去掉围栏，保留标题和正文
  assert.equal(
    utils.extractAnalysisPrompt(
      "## 0. 给编码 Agent 的任务说明\n\n```text\n请分析这次会话。\n\n1. 工具选择\n```\n\n## 1. 会话概览\n- x"
    ),
    "## 0. 给编码 Agent 的任务说明\n\n请分析这次会话。\n\n1. 工具选择"
  );
  // 三级标题不算结束
  assert.equal(
    utils.extractAnalysisPrompt("## 0. 任务\n### 子项\n内容\n## 8. 清单"),
    "## 0. 任务\n### 子项\n内容"
  );
});

test("sessions / session 带 all=1 查所有用户（含已删除），不带 all 时保持原样", async t => {
  const previousWindow = global.window;
  global.window = { setTimeout, clearTimeout };
  t.after(() => {
    global.window = previousWindow;
  });
  const http = stubFetch([
    { body: JSON.stringify({ sessions: [] }) },
    { body: JSON.stringify({ sessions: [] }) },
    { body: JSON.stringify({ sessions: [] }) },
    { body: JSON.stringify({ sessions: [] }) },
    { body: JSON.stringify({ id: "s-1", title: "t" }) },
    { body: JSON.stringify({ id: "s-1", title: "t" }) }
  ]);
  t.after(http.restore);

  await api.aiApi.sessions();
  await api.aiApi.sessions("wms", true);
  await api.aiApi.sessions("wms");
  await api.aiApi.sessions("", true, "mcp");
  await api.aiApi.session("s-1", undefined, true);
  await api.aiApi.session("s-1");
  // 会话来源由服务端过滤：默认只要对话，勾了「查看 MCP 请求」只要 MCP 调用记录
  assert.deepEqual(
    http.calls.map(call => call.url),
    [
      "/api/ai/sessions?origin=chat",
      "/api/ai/sessions?q=wms&all=1&origin=chat",
      "/api/ai/sessions?q=wms&origin=chat",
      "/api/ai/sessions?all=1&origin=mcp",
      "/api/ai/sessions/s-1?all=1",
      "/api/ai/sessions/s-1"
    ]
  );
  assert.ok(http.calls.every(call => call.init.credentials === "same-origin"));
});

test("exportSession 按选项拼参数，兼容 JSON 和纯 Markdown 两种响应", async t => {
  const previousWindow = global.window;
  global.window = { setTimeout, clearTimeout };
  t.after(() => {
    global.window = previousWindow;
  });
  const markdown =
    "# KubeDoor AI 会话复盘包\n\n## 0. 给编码 Agent 的任务说明\n\n请分析。";
  const http = stubFetch([
    {
      body: JSON.stringify({
        filename: "kubedoor-ai-login-20261127.md",
        content: markdown
      })
    },
    { body: markdown },
    { body: markdown }
  ]);
  t.after(http.restore);

  const json = await api.aiApi.exportSession(
    "s-1",
    { range: "recent", rounds: 5, include: ["tools", "prompt"] },
    true
  );
  assert.deepEqual(json, {
    filename: "kubedoor-ai-login-20261127.md",
    content: markdown
  });
  const query = new URL(http.calls[0].url, "http://x").searchParams;
  assert.equal(query.get("format"), "md");
  assert.equal(query.get("range"), "recent");
  assert.equal(query.get("rounds"), "5");
  assert.equal(query.get("include"), "tools,prompt");
  assert.equal(query.get("max_tool_result"), "65536");
  assert.equal(query.get("all"), "1");
  assert.match(http.calls[0].init.headers.Accept, /text\/markdown/);

  // 默认：整个会话、不带 all
  await api.aiApi.exportSession("s-1");
  const fallback = new URL(http.calls[1].url, "http://x").searchParams;
  assert.equal(fallback.get("range"), "all");
  assert.equal(fallback.has("rounds"), false);
  assert.equal(fallback.has("include"), false);
  assert.equal(fallback.has("all"), false);
  assert.equal(fallback.get("max_tool_result"), "65536");

  // 纯文本 Markdown 原样返回，没有 filename（由前端按标题补）
  assert.deepEqual(
    { ...(await api.aiApi.exportSession("s-1")) },
    { content: markdown }
  );
});

test("exportSession 纯文本响应原样返回，没有 filename 时交给前端兜底", async t => {
  const previousWindow = global.window;
  global.window = { setTimeout, clearTimeout };
  t.after(() => {
    global.window = previousWindow;
  });
  const markdown = "# 复盘包\n\n## 0. 任务\n\n正文";
  const http = stubFetch([
    {
      body: markdown,
      headers: {
        "content-disposition":
          'attachment; filename="kubedoor-ai-login-20261127.md"'
      }
    },
    {
      body: markdown,
      // 响应头里放不了中文：按没有文件名处理，前端按会话标题生成
      headers: { "content-disposition": "attachment; filename=登录认证失败.md" }
    },
    {
      body: markdown,
      headers: {
        "content-disposition":
          "attachment; filename*=UTF-8''%E7%99%BB%E5%BD%95%E8%AE%A4%E8%AF%81%E5%A4%B1%E8%B4%A5-20261127.md"
      }
    },
    { body: markdown },
    { body: "{not json but starts with a brace" },
    { body: "{}" }
  ]);
  t.after(http.restore);
  assert.deepEqual(await api.aiApi.exportSession("s-1"), {
    content: markdown,
    filename: "kubedoor-ai-login-20261127.md"
  });
  assert.deepEqual(await api.aiApi.exportSession("s-1"), { content: markdown });
  assert.deepEqual(await api.aiApi.exportSession("s-1"), {
    content: markdown,
    filename: "登录认证失败-20261127.md"
  });
  assert.deepEqual(await api.aiApi.exportSession("s-1"), { content: markdown });
  assert.deepEqual(await api.aiApi.exportSession("s-1"), {
    content: "{not json but starts with a brace"
  });
  assert.deepEqual(await api.aiApi.exportSession("s-1"), { content: "{}" });
});

test("deleteSession 是软删除，purgeSession 走 /purge 且都是 DELETE", async t => {
  const previousWindow = global.window;
  global.window = { setTimeout, clearTimeout };
  t.after(() => {
    global.window = previousWindow;
  });
  const http = stubFetch([{ body: "{}" }, { body: "{}" }]);
  t.after(http.restore);
  await api.aiApi.deleteSession("s/1");
  await api.aiApi.purgeSession("s/1");
  assert.deepEqual(
    http.calls.map(call => [call.init.method, call.url]),
    [
      ["DELETE", "/api/ai/sessions/s%2F1"],
      ["DELETE", "/api/ai/sessions/s%2F1/purge"]
    ]
  );
});
