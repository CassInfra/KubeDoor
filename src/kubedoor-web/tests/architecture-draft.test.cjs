const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const { test } = require("node:test");
const { transformSync } = Module.createRequire(
  require.resolve("vite/package.json")
)("esbuild");

const UTILS = "../src/views/system/ai-assistant/architecture-draft-utils.ts";

/** 单文件编译加载（被测文件不能 import 别的模块） */
function compile(filename) {
  const target = path.resolve(__dirname, filename);
  const source = fs.readFileSync(target, "utf8");
  const instance = new Module(target, module);
  instance.paths = Module._nodeModulePaths(path.dirname(target));
  instance._compile(
    transformSync(source, { loader: "ts", target: "es2020", format: "cjs" })
      .code,
    target
  );
  return instance.exports;
}

const utils = compile(UTILS);

test("纯函数文件不 import 任何模块（连 import type 也没有）", () => {
  const source = fs.readFileSync(path.resolve(__dirname, UTILS), "utf8");
  assert.doesNotMatch(source, /^\s*import\s/m);
  assert.doesNotMatch(source, /\brequire\(/);
});

test("长度上限和 localStorage key", () => {
  assert.equal(utils.SUMMARY_MAX_LENGTH, 300);
  assert.equal(utils.ARCHITECTURE_MAX_LENGTH, 20000);
  assert.equal(utils.NAME_MAX_LENGTH, 50);
  assert.equal(
    utils.DRAFT_MODE_STORAGE_KEY,
    "kubedoor:architecture-draft-mode"
  );
});

test("分析方式：只认 deep，其他（没记过、被改过）按快速分析", () => {
  assert.equal(utils.storedMode("deep"), "deep");
  assert.equal(utils.storedMode("quick"), "quick");
  assert.equal(utils.storedMode(null), "quick");
  assert.equal(utils.storedMode(undefined), "quick");
  assert.equal(utils.storedMode("DEEP"), "quick");
  assert.equal(utils.modeLabel("quick"), "快速分析");
  assert.equal(utils.modeLabel("deep"), "深度分析");
});

test("字数加千分位；负数、小数、非数字按整数 / 0", () => {
  assert.equal(utils.formatCount(0), "0");
  assert.equal(utils.formatCount(999), "999");
  assert.equal(utils.formatCount(3210), "3,210");
  assert.equal(utils.formatCount(20000), "20,000");
  assert.equal(utils.formatCount(1234567), "1,234,567");
  assert.equal(utils.formatCount(12.9), "12");
  assert.equal(utils.formatCount(-5), "0");
  assert.equal(utils.formatCount(Number.NaN), "0");
});

test("用时：秒 / 分秒 / 小时分；不足 1 秒、负数、非数字按 0 秒", () => {
  assert.equal(utils.formatElapsed(0), "0 秒");
  assert.equal(utils.formatElapsed(999), "0 秒");
  assert.equal(utils.formatElapsed(12_500), "12 秒");
  assert.equal(utils.formatElapsed(59_999), "59 秒");
  assert.equal(utils.formatElapsed(60_000), "1 分 0 秒");
  assert.equal(utils.formatElapsed(125_000), "2 分 5 秒");
  assert.equal(utils.formatElapsed(3_599_000), "59 分 59 秒");
  assert.equal(utils.formatElapsed(3_600_000), "1 小时 0 分");
  assert.equal(utils.formatElapsed(3_780_000), "1 小时 3 分");
  assert.equal(utils.formatElapsed(-1000), "0 秒");
  assert.equal(utils.formatElapsed(Number.NaN), "0 秒");
});

test("通道说明：进行中按 start.source；完成后按 done.sources 实际用的", () => {
  assert.equal(utils.sourceLabel("agent"), "经 Agent");
  assert.equal(utils.sourceLabel("direct"), "经 AI Kubeconfig");
  assert.equal(utils.sourceLabel(""), "");
  assert.equal(utils.sourceLabel(undefined), "");
  assert.equal(utils.sourceLabel("other"), "");

  // 还没收到 start / 没有 done.sources
  assert.equal(utils.channelText("", null), "");
  assert.equal(utils.channelText("agent", null), "经 Agent");
  assert.equal(utils.channelText("direct", undefined), "经 AI Kubeconfig");
  // 两种都用过：写次数
  assert.equal(
    utils.channelText("agent", { agent: 12, direct: 3 }),
    "Agent 12 次 + AI Kubeconfig 3 次"
  );
  assert.equal(
    utils.channelText("agent", { agent: 1200, direct: 1 }),
    "Agent 1,200 次 + AI Kubeconfig 1 次"
  );
  // 只用了一种：按实际用的（首选 Agent、实际全部走了 Kubeconfig）
  assert.equal(
    utils.channelText("agent", { agent: 0, direct: 8 }),
    "经 AI Kubeconfig"
  );
  assert.equal(
    utils.channelText("direct", { agent: 5, direct: 0 }),
    "经 Agent"
  );
  // sources 全是 0 或不合法：退回 start.source
  assert.equal(utils.channelText("agent", { agent: 0, direct: 0 }), "经 Agent");
  assert.equal(
    utils.channelText("direct", { agent: "3", direct: -1 }),
    "经 AI Kubeconfig"
  );
});

test("增量追加：不超过上限原样追加；超过时截断并标记", () => {
  assert.deepEqual(utils.appendDelta("", "## 入口\n", 20), {
    text: "## 入口\n",
    truncated: false
  });
  assert.deepEqual(utils.appendDelta("abc", "def", 6), {
    text: "abcdef",
    truncated: false
  });
  assert.deepEqual(utils.appendDelta("abc", "defg", 6), {
    text: "abcdef",
    truncated: true
  });
  // 已经满了：再来的增量整段丢掉
  assert.deepEqual(utils.appendDelta("abcdef", "g", 6), {
    text: "abcdef",
    truncated: true
  });
  // 空增量、不是字符串的增量：不变
  assert.deepEqual(utils.appendDelta("abc", "", 6), {
    text: "abc",
    truncated: false
  });
  assert.deepEqual(utils.appendDelta("abc", undefined, 6), {
    text: "abc",
    truncated: false
  });
  assert.deepEqual(utils.appendDelta("abc", { text: "x" }, 6), {
    text: "abc",
    truncated: false
  });
  // 默认上限 20000
  const full = utils.appendDelta("a".repeat(19_990), "b".repeat(20));
  assert.equal(full.text.length, 20000);
  assert.equal(full.truncated, true);
  assert.ok(full.text.endsWith("b".repeat(10)));
});

test("增量截断不切开代理对（emoji）", () => {
  // "ab" + 😀（2 个 UTF-16 单元）：上限 3 时只能放下 ab
  const cut = utils.appendDelta("ab", "😀c", 3);
  assert.equal(cut.text, "ab");
  assert.equal(cut.truncated, true);
  const fit = utils.appendDelta("ab", "😀c", 4);
  assert.equal(fit.text, "ab😀");
  assert.equal(fit.truncated, true);
});

test("状态行：进行中 = status 文字 + 已用时；还没收到 status 时显示正在连接", () => {
  assert.equal(
    utils.draftStatusText({
      phase: "running",
      status: "正在读取 Istio VirtualService…",
      elapsedMs: 12_000,
      chars: 0
    }),
    "正在读取 Istio VirtualService… · 已用时 12 秒"
  );
  assert.equal(
    utils.draftStatusText({ phase: "running", elapsedMs: 0, chars: 0 }),
    "正在连接… · 已用时 0 秒"
  );
  assert.equal(
    utils.draftStatusText({
      phase: "running",
      status: "   ",
      elapsedMs: 65_000,
      chars: 0
    }),
    "正在连接… · 已用时 1 分 5 秒"
  );
});

test("状态行：完成 / 停止 / 失败", () => {
  assert.equal(
    utils.draftStatusText({ phase: "done", elapsedMs: 133_000, chars: 3210 }),
    "已生成 3,210 字，用时 2 分 13 秒，请检查后保存"
  );
  assert.equal(
    utils.draftStatusText({ phase: "stopped", elapsedMs: 5000, chars: 120 }),
    "已停止（已生成 120 字）"
  );
  assert.equal(
    utils.draftStatusText({ phase: "stopped", elapsedMs: 5000, chars: 0 }),
    "已停止，还没有生成内容"
  );
  assert.equal(
    utils.draftStatusText({
      phase: "error",
      elapsedMs: 5000,
      chars: 0,
      error: "Agent 不在线，也没有 AI Kubeconfig。"
    }),
    "生成失败：Agent 不在线，也没有 AI Kubeconfig"
  );
  assert.equal(
    utils.draftStatusText({
      phase: "error",
      elapsedMs: 5000,
      chars: 1500,
      error: "生成超时"
    }),
    "生成失败：生成超时（已生成 1,500 字）"
  );
  assert.equal(
    utils.draftStatusText({ phase: "error", elapsedMs: 0, chars: 0 }),
    "生成失败：未知错误"
  );
});

test("done.notes：去掉空的，多于 3 条时折叠", () => {
  assert.deepEqual(utils.visibleNotes(undefined, false), {
    items: [],
    hidden: 0
  });
  assert.deepEqual(utils.visibleNotes(["a", " ", 3, null, " b "], false), {
    items: ["a", "b"],
    hidden: 0
  });
  const three = ["一", "二", "三"];
  assert.deepEqual(utils.visibleNotes(three, false), {
    items: three,
    hidden: 0
  });
  const five = ["一", "二", "三", "四", "五"];
  assert.deepEqual(utils.visibleNotes(five, false), {
    items: ["一", "二", "三"],
    hidden: 2
  });
  assert.deepEqual(utils.visibleNotes(five, true), { items: five, hidden: 0 });
});

test("「AI 生成明细」不能点的原因", () => {
  const base = {
    envs: ["prod-a"],
    saving: false,
    runningGroupId: "",
    groupId: "g1"
  };
  assert.equal(utils.draftBlockedReason(base), "");
  assert.equal(
    utils.draftBlockedReason({ ...base, envs: [] }),
    "先选择适用集群"
  );
  assert.equal(
    utils.draftBlockedReason({ ...base, runningGroupId: "g2" }),
    "其他说明正在生成明细，完成或停止后再试"
  );
  // 本套正在生成时按钮换成「停止」，这里不拦
  assert.equal(utils.draftBlockedReason({ ...base, runningGroupId: "g1" }), "");
  assert.equal(
    utils.draftBlockedReason({ ...base, saving: true }),
    "正在保存，稍后再试"
  );
});

test("摘要「AI 优化」不能点的原因", () => {
  assert.equal(
    utils.optimizeBlockedReason({
      summary: "",
      architecture: "",
      generating: false
    }),
    "先写摘要或正文"
  );
  assert.equal(
    utils.optimizeBlockedReason({
      summary: "  \n ",
      architecture: "\n",
      generating: false
    }),
    "先写摘要或正文"
  );
  assert.equal(
    utils.optimizeBlockedReason({
      summary: "公网 CLB → 网关",
      architecture: "",
      generating: false
    }),
    ""
  );
  assert.equal(
    utils.optimizeBlockedReason({
      summary: "",
      architecture: "## 入口",
      generating: false
    }),
    ""
  );
  assert.equal(
    utils.optimizeBlockedReason({
      summary: "公网 CLB → 网关",
      architecture: "",
      generating: true
    }),
    "正在生成明细，完成或停止后再优化"
  );
});

test("发给 AI 之前的长度检查", () => {
  const ok = { summary: "a".repeat(300), architecture: "b".repeat(20000) };
  assert.equal(utils.lengthProblem(ok), "");
  assert.equal(utils.lengthProblem({ ...ok, name: "n".repeat(50) }), "");
  assert.equal(
    utils.lengthProblem({ ...ok, summary: "a".repeat(301) }),
    "摘要超过 300 字，先精简再试"
  );
  assert.equal(
    utils.lengthProblem({ ...ok, architecture: "b".repeat(20001) }),
    "正文超过 20,000 字，先精简再试"
  );
  assert.equal(
    utils.lengthProblem({ ...ok, name: "n".repeat(51) }),
    "名称超过 50 个字符，先改短再试"
  );
});

test("报错文字：优先服务端 message，其次按 code，浏览器网络错误换成中文", () => {
  // AIRequestError / error 事件：服务端的 message
  assert.equal(
    utils.aiErrorText(
      { status: 409, code: "cluster_unreachable", message: " 集群读不到 " },
      "生成失败"
    ),
    "集群读不到"
  );
  assert.equal(
    utils.aiErrorText({ code: "too_many_requests", message: "" }, "生成失败"),
    "已有生成任务在进行（同一账号同时 1 个、全站最多 3 个），稍后再试"
  );
  assert.match(
    utils.aiErrorText({ code: "shared_model_unavailable" }, "x"),
    /公共默认模型还没有配置好/
  );
  assert.match(
    utils.aiErrorText({ code: "generate_timeout" }, "x"),
    /生成超时/
  );
  assert.match(
    utils.aiErrorText({ code: "optimize_timeout" }, "x"),
    /60 秒内没有返回/
  );
  // 不认识的 code、原型上的名字：不当成说明
  assert.equal(utils.aiErrorText({ code: "whatever" }, "生成失败"), "生成失败");
  assert.equal(
    utils.aiErrorText({ code: "constructor" }, "生成失败"),
    "生成失败"
  );
  assert.equal(
    utils.aiErrorText({ status: 502 }, "生成失败"),
    "请求失败（HTTP 502）"
  );
  // fetch 的网络错误（TypeError）
  for (const text of [
    "Failed to fetch",
    "NetworkError when attempting to fetch resource.",
    "Load failed",
    "network error"
  ]) {
    assert.equal(
      utils.aiErrorText({ name: "TypeError", message: text }, "x"),
      "连接中断，检查网络后重试"
    );
  }
  // 别的 TypeError 原样显示
  assert.equal(
    utils.aiErrorText(
      { name: "TypeError", message: "Cannot read properties of undefined" },
      "x"
    ),
    "Cannot read properties of undefined"
  );
  assert.equal(utils.aiErrorText(null, "AI 优化失败"), "AI 优化失败");
  assert.equal(utils.aiErrorText(undefined, "AI 优化失败"), "AI 优化失败");
  // 真的 Error 对象
  assert.equal(
    utils.aiErrorText(
      new Error("连接中断：超过 1 分钟没有收到服务端的数据"),
      "x"
    ),
    "连接中断：超过 1 分钟没有收到服务端的数据"
  );
  const network = new TypeError("Failed to fetch");
  assert.equal(utils.aiErrorText(network, "x"), "连接中断，检查网络后重试");
});
