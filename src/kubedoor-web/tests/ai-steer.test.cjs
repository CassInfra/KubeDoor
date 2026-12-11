// 网页 AI：多会话并行、执行中补充、MCP 调用记录视图、后台提醒与后台自动批准
const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const { createPinia } = require("pinia");
const { nextTick } = require("vue");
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

class AIRequestError extends Error {
  constructor(message, status, code) {
    super(message);
    this.name = "AIRequestError";
    this.status = status;
    this.code = code;
  }
}
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
};
const flush = async () => {
  for (let i = 0; i < 8; i++) {
    await nextTick();
    await new Promise(resolve => setImmediate(resolve));
  }
};
const user = (id, content, extra = {}) => ({
  id,
  role: "user",
  content,
  ...extra
});
const assistant = (id, content, extra = {}) => ({
  id,
  role: "assistant",
  content,
  ...extra
});
const steer = (id, content, state = "delivered") =>
  user(id, content, { kind: "steer", steer_state: state });

/** 可控定时器：store 的轮询和重试都走 window.setTimeout，测试里手动触发 */
function fakeTimers() {
  let seq = 0;
  const pending = new Map();
  return {
    setTimeout: (fn, delay) => {
      const id = ++seq;
      pending.set(id, { fn, delay });
      return id;
    },
    clearTimeout: id => pending.delete(id),
    get size() {
      return pending.size;
    },
    async fire() {
      const due = [...pending.entries()];
      for (const [id, timer] of due) {
        pending.delete(id);
        timer.fn();
      }
      await flush();
    }
  };
}

async function harness(t, seed = {}) {
  const oldWindow = global.window,
    oldStorage = global.localStorage;
  const timers = fakeTimers();
  global.window = {
    setTimeout: timers.setTimeout,
    clearTimeout: timers.clearTimeout
  };
  const storage = new Map();
  global.localStorage = {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key)
  };
  const state = {
    username: "alice",
    details: new Map(Object.entries(seed.details || {})),
    lists: seed.lists || { chat: [], mcp: [] },
    active: [],
    activeError: null,
    runDetails: new Map(),
    steerError: null,
    withdrawError: null,
    decisionErrors: [],
    steerNowError: null,
    // 立即发送时服务端的动作（停止本轮、用排队的补充开新一轮）：测试里改会话详情
    onSteerNow: null
  };
  const calls = {
    sessions: [],
    session: [],
    run: [],
    steer: [],
    withdraw: [],
    decision: [],
    runDetail: [],
    steerNow: []
  };
  const streams = [];
  let count = 0;
  const api = {
    bootstrap: async () => ({
      username: state.username,
      enabled: true,
      permission: "rw",
      skills: [],
      clusters: [{ env: "cluster-a", online: true }]
    }),
    sessions: async (query, all, origin) => {
      calls.sessions.push(origin);
      return { sessions: structuredClone(state.lists[origin || "chat"] || []) };
    },
    session: async id => {
      calls.session.push(id);
      return structuredClone(
        state.details.get(id) || {
          id,
          title: id,
          origin: "chat",
          messages: [],
          active_run: null
        }
      );
    },
    createSession: async (key, title) => {
      const created = {
        id: `created-${++count}`,
        title,
        origin: "chat",
        messages: [],
        active_run: null
      };
      state.details.set(created.id, created);
      return created;
    },
    run: async (id, body) => {
      calls.run.push({ id, body });
      return { run_id: `run-${calls.run.length}`, status: "running" };
    },
    generateSessionTitle: async id => ({
      id,
      title: "新会话",
      generated: false
    }),
    decision: async (...args) => {
      calls.decision.push(args);
      const error = state.decisionErrors.shift();
      if (error) throw error;
      return { status: "running" };
    },
    activeRuns: async () => {
      if (state.activeError) throw state.activeError;
      return { runs: structuredClone(state.active) };
    },
    runDetail: async id => {
      calls.runDetail.push(id);
      const detail = state.runDetails.get(id);
      if (!detail) throw new AIRequestError("任务不存在", 404, "not_found");
      return structuredClone(detail);
    },
    steer: async (runId, id, message) => {
      calls.steer.push([runId, id, message]);
      if (state.steerError) throw state.steerError;
      return {
        message: {
          id,
          run_id: runId,
          role: "user",
          content: message,
          kind: "steer",
          steer_state: "queued"
        }
      };
    },
    withdrawSteer: async (runId, id) => {
      calls.withdraw.push([runId, id]);
      if (state.withdrawError) throw state.withdrawError;
      return { id, withdrawn: true };
    },
    steerNow: async (runId, provider) => {
      calls.steerNow.push([runId, provider]);
      if (state.steerNowError) throw state.steerNowError;
      return state.onSteerNow?.() || { run_id: "run-next", status: "running" };
    },
    cancel: async () => ({ status: "cancelled" })
  };
  const pinia = createPinia();
  const ai = compile("../src/store/modules/ai.ts", {
    "@/store": { store: pinia },
    "@/utils/ai": utils,
    "@/api/ai": {
      aiApi: api,
      AIRequestError,
      streamAIEvents: (id, after, signal, callback) => {
        const task = deferred();
        streams.push({ id, after, signal, callback, ...task });
        signal.addEventListener("abort", task.resolve, { once: true });
        return task.promise;
      }
    }
  }).useAIStore(pinia);
  await ai.open();
  ai.saveProvider({
    base_url: "https://model.example/v1",
    model: "tool-model",
    api_key: "local-test-key"
  });
  t.after(async () => {
    state.username = "cleanup";
    await ai.refreshBootstrap();
    for (const stream of streams) stream.resolve();
    await flush();
    ai.$dispose();
    global.window = oldWindow;
    global.localStorage = oldStorage;
  });
  return { ai, state, calls, streams, timers };
}

/** 发一轮后切到另一个会话：返回转到后台的会话和任务 */
async function backgroundRun(h, prompt = "跑一个长任务") {
  await h.ai.send(prompt);
  const session = h.ai.sessionId;
  const run = h.ai.activeRun.id;
  await h.ai.selectSession("other");
  return { session, run };
}

// —— 纯函数 ——

test("aiActivity 只分执行中和待批准，结束的没有徽标", () => {
  assert.equal(utils.aiActivity("running"), "running");
  assert.equal(utils.aiActivity("cancelling"), "running");
  assert.equal(utils.aiActivity("waiting_approval"), "waiting_approval");
  for (const status of ["completed", "failed", "cancelled", "", null])
    assert.equal(utils.aiActivity(status), null);
  assert.equal(utils.aiActivityLabel("running"), "执行中");
  assert.equal(utils.aiActivityLabel("waiting_approval"), "待批准");
});

test("最后一轮按最后一条提问算，执行中补充不算提问；有已送达的补充就不能重新生成或编辑", () => {
  const turn = [user("q1", "问题"), assistant("a1", "回答")];
  assert.equal(utils.lastQuestionIndex(turn), 0);
  assert.equal(utils.canReplaceLastTurn(turn), true);
  const followed = [
    user("q1", "问题"),
    assistant("a1", "前一段"),
    steer("s1", "只看 prod"),
    assistant("a2", "回答")
  ];
  assert.equal(utils.lastQuestionIndex(followed), 0);
  assert.equal(utils.turnHasFollowups(followed), true);
  assert.equal(utils.canReplaceLastTurn(followed), false);
  // 没送达的补充 AI 没看到，不挡重新生成
  const dropped = [
    user("q1", "问题"),
    steer("s1", "没送达", "dropped"),
    assistant("a1", "任务已停止")
  ];
  assert.equal(utils.turnHasFollowups(dropped), false);
  assert.equal(utils.canReplaceLastTurn(dropped), true);
  // 更早一轮的补充不影响最后一轮
  const earlier = [
    user("q1", "一"),
    steer("s1", "补充"),
    assistant("a1", "答一"),
    user("q2", "二"),
    assistant("a2", "答二")
  ];
  assert.equal(utils.lastQuestionIndex(earlier), 3);
  assert.equal(utils.canReplaceLastTurn(earlier), true);
  assert.equal(utils.canReplaceLastTurn([user("q1", "问题")]), false);
  assert.equal(utils.lastQuestionIndex([]), -1);
});

test("排队区状态文字和放回输入框", () => {
  assert.equal(utils.steerStatusText("sending", "running"), "发送中…");
  assert.equal(utils.steerStatusText("queued", "running"), "等待 AI 读取");
  assert.equal(
    utils.steerStatusText("queued", "waiting_approval"),
    "批准或拒绝后交给 AI"
  );
  assert.equal(utils.steerStatusText("dropped", "running"), "未送达");
  assert.equal(utils.prependInput("", "  补充  "), "补充");
  assert.equal(utils.prependInput("正在写的", "补充"), "补充\n\n正在写的");
  assert.equal(utils.prependInput("正在写的", "   "), "正在写的");
});

test("MCP 调用记录：请求和旧格式返回按 JSON 解析，普通文字不解析", () => {
  assert.deepEqual(
    utils.parseMcpRequest(
      JSON.stringify({
        operation: "pods",
        source: "auto",
        arguments: { namespace: "prod" }
      })
    ),
    { operation: "pods", source: "auto", arguments: { namespace: "prod" } }
  );
  assert.deepEqual(utils.parseMcpRequest('{"operation":"clusters"}'), {
    operation: "clusters",
    source: "",
    arguments: {}
  });
  assert.equal(utils.parseMcpRequest("查一下 {pods}"), null);
  assert.equal(utils.parseMcpRequest('{"source":"auto"}'), null);
  assert.equal(utils.parseMcpRequest("{坏的 JSON"), null);
  assert.equal(
    utils.formatJsonContent('{"success":true,"data":[1]}'),
    '{\n  "success": true,\n  "data": [\n    1\n  ]\n}'
  );
  assert.equal(utils.formatJsonContent("[]"), "[]");
  assert.equal(utils.formatJsonContent("调用成功"), null);
  assert.equal(utils.formatJsonContent('"字符串"'), null);
  assert.equal(utils.formatJsonContent("{不是 JSON}"), null);
});

test("两次轮询对比：结束的和新进入待批准的", () => {
  const run = (id, status) => ({
    session_id: `s-${id}`,
    run_id: id,
    status
  });
  const { finished, waiting } = utils.diffActiveRuns(
    [run("a", "running"), run("b", "waiting_approval"), run("c", "running")],
    [
      run("b", "waiting_approval"),
      run("c", "waiting_approval"),
      run("d", "waiting_approval")
    ]
  );
  assert.deepEqual(
    finished.map(item => item.run_id),
    ["a"]
  );
  assert.deepEqual(
    waiting.map(item => item.run_id),
    ["c", "d"]
  );
});

test("两次轮询对比：同一会话换成了新任务（轮末用剩下的补充开了新一轮）不算结束", () => {
  const { finished, waiting } = utils.diffActiveRuns(
    [
      { session_id: "s1", run_id: "old", status: "running" },
      { session_id: "s2", run_id: "gone", status: "running" }
    ],
    [{ session_id: "s1", run_id: "next", status: "waiting_approval" }]
  );
  assert.deepEqual(
    finished.map(item => item.run_id),
    ["gone"]
  );
  // 新任务进入待批准照样算
  assert.deepEqual(
    waiting.map(item => item.run_id),
    ["next"]
  );
});

test("输入框回车：Enter 发送 / 补充，Shift + Enter 换行，Ctrl / Cmd + Enter 在可补充时立即发送", () => {
  const key = (extra = {}) => ({
    key: "Enter",
    shiftKey: false,
    ctrlKey: false,
    metaKey: false,
    isComposing: false,
    ...extra
  });
  assert.equal(utils.composerKey(key(), false), "send");
  assert.equal(utils.composerKey(key(), true), "send");
  assert.equal(utils.composerKey(key({ ctrlKey: true }), true), "steer-now");
  assert.equal(utils.composerKey(key({ metaKey: true }), true), "steer-now");
  // 不能补充时和 Enter 一样（原来 Ctrl + Enter 也是发送）
  assert.equal(utils.composerKey(key({ ctrlKey: true }), false), "send");
  assert.equal(utils.composerKey(key({ shiftKey: true }), true), null);
  assert.equal(
    utils.composerKey(key({ shiftKey: true, ctrlKey: true }), true),
    null
  );
  assert.equal(utils.composerKey(key({ isComposing: true }), true), null);
  assert.equal(utils.composerKey(key({ key: "a", ctrlKey: true }), true), null);
  // 立即发送：有草稿先入队；没有草稿时排队区要有等 AI 读取的补充
  assert.equal(utils.steerNowStep("  再看看日志 ", []), "enqueue");
  assert.equal(utils.steerNowStep("", [{ state: "queued" }]), "send");
  assert.equal(utils.steerNowStep("  ", [{ state: "queued" }]), "send");
  assert.equal(
    utils.steerNowStep("", [{ state: "sending" }, { state: "dropped" }]),
    null
  );
});

test("后台提醒文案", () => {
  assert.equal(
    utils.finishedNoticeText("排查", "completed"),
    "会话『排查』已完成"
  );
  assert.equal(
    utils.finishedNoticeText("排查", "failed"),
    "会话『排查』执行失败"
  );
  assert.equal(
    utils.finishedNoticeText("排查", "cancelled"),
    "会话『排查』已停止"
  );
  assert.equal(utils.finishedNoticeText("", undefined), "会话『新会话』已结束");
  assert.equal(utils.waitingNoticeText("排查"), "会话『排查』有操作等待批准");
  assert.equal(
    utils.autoApprovedNoticeText("排查", "patch"),
    "会话『排查』已自动批准：patch"
  );
  assert.equal(
    utils.mcpMissingReplyText({ status: "failed", error: "没有权限" }),
    "没有返回记录：失败，原因：没有权限（升级前的版本出错时不保存结果）"
  );
  assert.equal(
    utils.mcpMissingReplyText(null),
    "没有返回记录：没有执行记录（升级前的版本出错时不保存结果）"
  );
});

// —— store：执行中补充 ——

test("补充先排队，送达后插进对话，AI 接着写新的一段", async t => {
  const h = await harness(t);
  await h.ai.send("查一下 web 服务");
  const stream = h.streams.at(-1);
  stream.callback({ seq: 1, type: "token", data: { content: "我先看看 Pod" } });
  assert.equal(h.ai.canSteer, true);
  await h.ai.sendSteer("  只看 prod 命名空间  ");
  assert.equal(h.calls.steer.length, 1);
  const [runId, id, message] = h.calls.steer[0];
  assert.equal(runId, "run-1");
  assert.equal(message, "只看 prod 命名空间");
  assert.deepEqual(
    h.ai.queuedSteers.map(item => [item.id, item.content, item.state]),
    [[id, "只看 prod 命名空间", "queued"]]
  );
  // 服务端：这段输出先落库（message），再交出补充（steer）
  stream.callback({
    seq: 2,
    type: "message",
    data: { content: "我先看看 Pod" }
  });
  stream.callback({
    seq: 3,
    type: "steer",
    data: { messages: [steer(id, "只看 prod 命名空间")] }
  });
  assert.equal(h.ai.queuedSteers.length, 0);
  assert.deepEqual(
    h.ai.messages.map(item => [item.role, item.kind ?? null, item.content]),
    [
      ["user", null, "查一下 web 服务"],
      ["assistant", null, "我先看看 Pod"],
      ["user", "steer", "只看 prod 命名空间"],
      ["assistant", null, ""]
    ]
  );
  stream.callback({ seq: 4, type: "token", data: { content: "prod 里正常" } });
  assert.equal(h.ai.messages.at(-1).content, "prod 里正常");
  // 同一条补充重复送达不会插两次
  stream.callback({
    seq: 5,
    type: "steer",
    data: { messages: [steer(id, "只看 prod 命名空间")] }
  });
  assert.equal(h.ai.messages.filter(item => item.id === id).length, 1);
});

test("落库的那段输出换成库里的 id：之后点 👍 / 👎 按库里的 id 提交", async t => {
  const h = await harness(t);
  await h.ai.send("查一下 web 服务");
  const stream = h.streams.at(-1);
  stream.callback({ seq: 1, type: "token", data: { content: "我先看看 Pod" } });
  const temporary = h.ai.messages.at(-1).id;
  assert.notEqual(temporary, "saved-seg-1");
  stream.callback({
    seq: 2,
    type: "message",
    data: { id: "saved-seg-1", role: "assistant", content: "我先看看 Pod" }
  });
  assert.equal(h.ai.messages.at(-1).id, "saved-seg-1");
  // 换 id 后仍是同一段：后续内容不会另起一条助手消息
  stream.callback({ seq: 3, type: "token", data: { content: "，正常" } });
  assert.equal(
    h.ai.messages.filter(item => item.role === "assistant").length,
    1
  );
  assert.equal(h.ai.messages.at(-1).content, "我先看看 Pod，正常");
});

test("AI 还没输出时补充就送达：去掉空占位，不留空白的助手消息", async t => {
  const h = await harness(t);
  await h.ai.send("问题");
  const stream = h.streams.at(-1);
  stream.callback({
    seq: 1,
    type: "steer",
    data: { messages: [steer("s-1", "补充")] }
  });
  assert.deepEqual(
    h.ai.messages.map(item => [item.role, item.content]),
    [
      ["user", "问题"],
      ["user", "补充"],
      ["assistant", ""]
    ]
  );
});

test("恢复会话：排队区来自会话详情，从续传位置之后重放；重放的排队事件不再加", async t => {
  const h = await harness(t, {
    details: {
      s1: {
        id: "s1",
        title: "s1",
        origin: "chat",
        messages: [
          user("q1", "问题"),
          assistant("seg-1", "前一段"),
          steer("st-1", "已送达的补充")
        ],
        active_run: {
          id: "run-x",
          status: "running",
          origin: "chat",
          event_seq: 6,
          resume_seq: 3,
          queued: [{ id: "q-a", content: "补充一", queued_at: "t1" }]
        }
      }
    }
  });
  await h.ai.selectSession("s1");
  const stream = h.streams.at(-1);
  assert.equal(stream.id, "run-x");
  assert.equal(stream.after, 3);
  assert.deepEqual(
    h.ai.queuedSteers.map(item => [item.id, item.state]),
    [["q-a", "queued"]]
  );
  // 重放（seq <= event_seq）的排队 / 撤回以详情为准
  stream.callback({
    seq: 4,
    type: "steer_queued",
    data: { message: { id: "old", content: "旧的" } }
  });
  stream.callback({ seq: 5, type: "steer_withdrawn", data: { id: "q-a" } });
  assert.deepEqual(
    h.ai.queuedSteers.map(item => item.id),
    ["q-a"]
  );
  // 新事件：别的标签页发的补充进排队区，撤回后移除
  stream.callback({
    seq: 7,
    type: "steer_queued",
    data: { message: { id: "q-b", content: "补充二" } }
  });
  assert.deepEqual(
    h.ai.queuedSteers.map(item => item.id),
    ["q-a", "q-b"]
  );
  stream.callback({ seq: 8, type: "steer_withdrawn", data: { id: "q-b" } });
  // 任务停止时没送达的标「未送达」，可以放回输入框
  stream.callback({ seq: 9, type: "steer_dropped", data: { ids: ["q-a"] } });
  assert.deepEqual(
    h.ai.queuedSteers.map(item => [item.id, item.state]),
    [["q-a", "dropped"]]
  );
  assert.equal(h.ai.takeDroppedSteer("q-a"), "补充一");
  assert.equal(h.ai.queuedSteers.length, 0);
  assert.equal(h.ai.takeDroppedSteer("q-a"), "");
});

test("补充时本轮刚好结束：等本轮收尾后作为新一轮发出", async t => {
  const h = await harness(t);
  await h.ai.send("第一个问题");
  const stream = h.streams.at(-1);
  h.state.steerError = new AIRequestError("本轮已结束", 409, "run_finished");
  await h.ai.sendSteer("再看看日志");
  assert.equal(h.ai.queuedSteers.length, 0);
  assert.equal(h.calls.run.length, 1);
  stream.callback({ seq: 1, type: "done", data: { status: "completed" } });
  await flush();
  assert.equal(h.calls.run.length, 2);
  assert.equal(h.calls.run[1].body.message, "再看看日志");
  assert.equal(h.ai.restoredInput, "");
});

test("本轮结束前已切到别的会话：没赶上的补充放回输入框，不发到别的会话", async t => {
  const h = await harness(t);
  await h.ai.send("第一个问题");
  h.state.steerError = new AIRequestError("本轮已结束", 409, "run_finished");
  await h.ai.sendSteer("再看看日志");
  await h.ai.selectSession("other");
  await flush();
  assert.equal(h.calls.run.length, 1);
  assert.equal(h.ai.restoredInput, "再看看日志");
});

test("旧版 AI 服务没有补充接口：提示升级；任务不存在照原样报错", async t => {
  const h = await harness(t);
  await h.ai.send("问题");
  h.state.steerError = new AIRequestError("Not Found", 404);
  await assert.rejects(h.ai.sendSteer("补充"), /AI 服务版本较旧/);
  assert.equal(h.ai.queuedSteers.length, 0);
  h.state.steerError = new AIRequestError("任务不存在", 404, "not_found");
  await assert.rejects(h.ai.sendSteer("补充"), /任务不存在/);
});

test("撤回：还没送达的放回输入框，已经送达的提示不能撤回", async t => {
  const h = await harness(t);
  await h.ai.send("问题");
  await h.ai.sendSteer("补充一");
  const first = h.calls.steer[0][1];
  assert.equal(await h.ai.withdrawSteer(first), "补充一");
  assert.deepEqual(h.calls.withdraw, [["run-1", first]]);
  assert.equal(h.ai.queuedSteers.length, 0);
  await h.ai.sendSteer("补充二");
  const second = h.calls.steer[1][1];
  h.state.withdrawError = new AIRequestError("已送达", 409, "steer_delivered");
  await assert.rejects(h.ai.withdrawSteer(second), /已经交给 AI/);
  assert.equal(h.ai.queuedSteers.length, 1);
});

test("等待批准时也能补充，排队区提示批准或拒绝后交给 AI", async t => {
  const h = await harness(t);
  await h.ai.send("改副本数");
  const stream = h.streams.at(-1);
  stream.callback({
    seq: 1,
    type: "status",
    data: { status: "waiting_approval" }
  });
  assert.equal(h.ai.canSteer, true);
  await h.ai.sendSteer("先别改 prod");
  assert.equal(
    utils.steerStatusText(h.ai.queuedSteers[0].state, h.ai.activeRun.status),
    "批准或拒绝后交给 AI"
  );
});

// —— store：轮末开新一轮、立即发送（第二版） ——

/** 服务端用补充开的新一轮：会话详情里的历史和进行中任务 */
const promoted = (session, messages, extra = {}) => ({
  id: session,
  title: "排查",
  origin: "chat",
  messages,
  active_run: {
    id: "run-next",
    status: "running",
    origin: "chat",
    scope: { env: "cluster-a" },
    event_seq: 0,
    resume_seq: 0,
    queued: [],
    ...extra
  }
});

/** 接上新一轮后、AI 还没输出时，末尾先有一个空的助手占位（显示「正在思考」）：确认它在，再比较其余消息 */
function withoutPlaceholder(messages) {
  const last = messages.at(-1);
  assert.deepEqual(
    [last.role, last.content, last.tools?.length ?? 0],
    ["assistant", "", 0]
  );
  return messages.slice(0, -1);
}

test("本轮结束时服务端用剩下的补充开了新一轮：整份同步历史后接上新任务，转成提问的补充离开排队区", async t => {
  const h = await harness(t);
  await h.ai.send("查一下 web 服务");
  const session = h.ai.sessionId;
  const stream = h.streams.at(-1);
  stream.callback({ seq: 1, type: "token", data: { content: "服务正常" } });
  await h.ai.sendSteer("再看看日志");
  await h.ai.sendSteer("还有事件");
  const first = h.calls.steer[0][1];
  assert.equal(h.ai.queuedSteers.length, 2);
  // 服务端：AI 写完最终回答后本轮结束，两条补充合成新一轮的提问（id 是第一条补充的）
  h.state.details.set(
    session,
    promoted(
      session,
      [
        user("q1", "查一下 web 服务"),
        assistant("a1", "服务正常"),
        user(first, "再看看日志\n\n还有事件", { run_id: "run-next" })
      ],
      { event_seq: 1 }
    )
  );
  stream.callback({
    seq: 2,
    type: "message",
    data: { id: "a1", role: "assistant", content: "服务正常" }
  });
  stream.callback({
    seq: 3,
    type: "done",
    data: { status: "completed", next_run_id: "run-next" }
  });
  await flush();
  assert.equal(stream.signal.aborted, true);
  assert.equal(h.ai.activeRun.id, "run-next");
  assert.equal(h.ai.busy, true);
  assert.equal(h.ai.canSteer, true);
  assert.equal(h.ai.queuedSteers.length, 0);
  assert.deepEqual(
    withoutPlaceholder(h.ai.messages).map(item => [
      item.id,
      item.role,
      item.kind ?? null,
      item.content
    ]),
    [
      ["q1", "user", null, "查一下 web 服务"],
      ["a1", "assistant", null, "服务正常"],
      [first, "user", null, "再看看日志\n\n还有事件"]
    ]
  );
  // 接上新任务的事件流：从 resume_seq 之后重放，AI 的输出进新的助手消息
  const next = h.streams.at(-1);
  assert.equal(next.id, "run-next");
  assert.equal(next.after, 0);
  next.callback({ seq: 1, type: "token", data: { content: "日志里有超时" } });
  assert.deepEqual(
    [h.ai.messages.at(-1).role, h.ai.messages.at(-1).content],
    ["assistant", "日志里有超时"]
  );
  // 新的一轮照样能补充
  await h.ai.sendSteer("只看 prod");
  assert.equal(h.calls.steer.at(-1)[0], "run-next");
});

test("本轮结束时没有剩下的补充：照原来的方式同步历史，不接新任务", async t => {
  const h = await harness(t);
  await h.ai.send("查一下 web 服务");
  const session = h.ai.sessionId;
  const stream = h.streams.at(-1);
  h.state.details.set(session, {
    id: session,
    title: "排查",
    origin: "chat",
    messages: [user("q1", "查一下 web 服务"), assistant("a1", "服务正常")],
    active_run: null
  });
  stream.callback({ seq: 1, type: "done", data: { status: "completed" } });
  await flush();
  assert.equal(h.ai.busy, false);
  assert.equal(h.ai.activeRun.status, "completed");
  assert.equal(h.streams.length, 1);
  assert.deepEqual(
    h.ai.messages.map(item => item.id),
    ["q1", "a1"]
  );
});

test("立即发送：草稿先作为补充入队，再打断本轮并接上服务端开的新一轮；旧任务晚到的结束事件不再处理", async t => {
  const h = await harness(t);
  await h.ai.send("查一下 web 服务");
  const session = h.ai.sessionId;
  const old = h.streams.at(-1);
  old.callback({ seq: 1, type: "token", data: { content: "我先看看 Pod" } });
  // Ctrl + Enter 有草稿：先作为补充入队，服务端收下后才立即发送
  assert.equal(utils.steerNowStep("只看 prod", h.ai.queuedSteers), "enqueue");
  assert.equal(h.ai.canSteerNow, false);
  assert.equal(await h.ai.sendSteer("只看 prod"), true);
  const id = h.calls.steer[0][1];
  assert.equal(utils.steerNowStep("", h.ai.queuedSteers), "send");
  assert.equal(h.ai.canSteerNow, true);
  h.state.onSteerNow = () => {
    // 服务端：停止本轮（排队的补充保留，不标未送达），再用它开新一轮
    h.state.details.set(
      session,
      promoted(session, [
        user("q1", "查一下 web 服务"),
        assistant("a1", "我先看看 Pod\n\n任务已停止。"),
        user(id, "只看 prod", { run_id: "run-next" })
      ])
    );
    return {
      run_id: "run-next",
      status: "running",
      message: user(id, "只看 prod")
    };
  };
  const pending = h.ai.steerNow();
  assert.equal(h.ai.steeringNow, true);
  assert.equal(h.ai.canSteerNow, false);
  assert.equal(await pending, "");
  assert.deepEqual(
    h.calls.steerNow.map(args => args[0]),
    ["run-1"]
  );
  // 模型参数和批准一样由前端给
  assert.equal(h.calls.steerNow[0][1].model, "tool-model");
  assert.equal(h.calls.steerNow[0][1].api_key, "local-test-key");
  assert.equal(h.ai.activeRun.id, "run-next");
  assert.equal(h.ai.steeringNow, false);
  assert.equal(h.ai.queuedSteers.length, 0);
  assert.deepEqual(
    withoutPlaceholder(h.ai.messages).map(item => item.id),
    ["q1", "a1", id]
  );
  assert.equal(old.signal.aborted, true);
  assert.equal(h.streams.at(-1).id, "run-next");
  // 旧任务停止时发的 done（cancelled）晚到：已经换了事件流，不再处理
  old.callback({ seq: 2, type: "done", data: { status: "cancelled" } });
  await flush();
  assert.equal(h.ai.activeRun.id, "run-next");
  assert.equal(h.ai.activeRun.status, "running");
  assert.equal(h.ai.busy, true);
});

test("立即发送：没有可发送的补充时提示并刷新会话；旧版服务提示不支持，任务不存在照原样报错", async t => {
  const h = await harness(t);
  await h.ai.send("查一下 web 服务");
  const session = h.ai.sessionId;
  await h.ai.sendSteer("补充");
  h.state.steerNowError = new AIRequestError("Not Found", 404);
  await assert.rejects(h.ai.steerNow(), /AI 服务版本较旧，不支持立即发送/);
  h.state.steerNowError = new AIRequestError("任务不存在", 404, "not_found");
  await assert.rejects(h.ai.steerNow(), /任务不存在/);
  assert.equal(h.ai.activeRun.id, "run-1");
  assert.equal(h.ai.steeringNow, false);
  // 补充刚在另一个标签页被撤回：服务端已经停了本轮，以服务端为准刷新
  h.state.steerNowError = new AIRequestError(
    "没有待发送的补充",
    409,
    "nothing_queued"
  );
  h.state.details.set(session, {
    id: session,
    title: "排查",
    origin: "chat",
    messages: [user("q1", "查一下 web 服务"), assistant("a1", "任务已停止。")],
    active_run: null
  });
  const loads = h.calls.session.length;
  assert.equal(await h.ai.steerNow(), "没有待发送的补充，已刷新会话。");
  assert.ok(h.calls.session.length > loads);
  assert.equal(h.ai.activeRun, null);
  assert.equal(h.ai.busy, false);
  assert.equal(h.ai.queuedSteers.length, 0);
  assert.deepEqual(
    h.ai.messages.map(item => item.id),
    ["q1", "a1"]
  );
});

test("立即发送：会话里已有别的任务（409 run_active）时用服务端的说明提示并刷新会话", async t => {
  const h = await harness(t);
  await h.ai.send("查一下 web 服务");
  const session = h.ai.sessionId;
  await h.ai.sendSteer("补充");
  h.state.steerNowError = new AIRequestError(
    "会话里已经有进行中的任务，排队的补充没有发出",
    409,
    "run_active"
  );
  h.state.details.set(session, {
    id: session,
    title: "排查",
    origin: "chat",
    messages: [user("q1", "查一下 web 服务"), assistant("a1", "任务已停止。")],
    active_run: null
  });
  const loads = h.calls.session.length;
  assert.equal(
    await h.ai.steerNow(),
    "会话里已经有进行中的任务，排队的补充没有发出，已刷新会话。"
  );
  assert.ok(h.calls.session.length > loads);
  assert.equal(h.ai.steeringNow, false);
});

test("立即发送时本轮已经结束：提示并刷新，接上服务端已经开的新一轮", async t => {
  const h = await harness(t);
  await h.ai.send("查一下 web 服务");
  const session = h.ai.sessionId;
  await h.ai.sendSteer("再看看日志");
  const id = h.calls.steer[0][1];
  h.state.steerNowError = new AIRequestError(
    "这一轮已经结束",
    409,
    "run_finished"
  );
  h.state.details.set(
    session,
    promoted(session, [
      user("q1", "查一下 web 服务"),
      assistant("a1", "服务正常"),
      user(id, "再看看日志", { run_id: "run-next" })
    ])
  );
  assert.equal(await h.ai.steerNow(), "这一轮已经结束，已刷新会话。");
  assert.equal(h.ai.activeRun.id, "run-next");
  assert.equal(h.streams.at(-1).id, "run-next");
  assert.equal(h.ai.queuedSteers.length, 0);
  assert.deepEqual(
    withoutPlaceholder(h.ai.messages).map(item => item.id),
    ["q1", "a1", id]
  );
});

test("补充撞上本轮刚结束、服务端已经用别的补充开了新一轮：改为交给新一轮，不再新建一轮", async t => {
  const h = await harness(t);
  await h.ai.send("第一个问题");
  const session = h.ai.sessionId;
  const stream = h.streams.at(-1);
  await h.ai.sendSteer("再看看日志");
  const first = h.calls.steer[0][1];
  h.state.steerError = new AIRequestError("本轮已结束", 409, "run_finished");
  assert.equal(await h.ai.sendSteer("还有事件"), false);
  h.state.steerError = null;
  h.state.details.set(
    session,
    promoted(session, [
      user("q1", "第一个问题"),
      assistant("a1", "回答"),
      user(first, "再看看日志", { run_id: "run-next" })
    ])
  );
  stream.callback({
    seq: 1,
    type: "done",
    data: { status: "completed", next_run_id: "run-next" }
  });
  await flush();
  assert.equal(h.ai.activeRun.id, "run-next");
  assert.equal(h.calls.run.length, 1);
  assert.deepEqual(
    [h.calls.steer.at(-1)[0], h.calls.steer.at(-1)[2]],
    ["run-next", "还有事件"]
  );
  assert.deepEqual(
    h.ai.queuedSteers.map(item => [item.content, item.state]),
    [["还有事件", "queued"]]
  );
  assert.equal(h.ai.restoredInput, "");
});

// —— store：MCP 调用记录 ——

test("MCP 调用记录只能查看：不收补充、不能继续提问，打开时列表切到 MCP 视图", async t => {
  const h = await harness(t, {
    details: {
      m1: {
        id: "m1",
        title: "MCP · patch",
        origin: "mcp",
        messages: [user("u1", '{"operation":"patch"}')],
        active_run: {
          id: "run-m",
          status: "waiting_approval",
          origin: "mcp",
          event_seq: 1
        }
      },
      m2: {
        id: "m2",
        title: "MCP · pods",
        origin: "mcp",
        messages: [user("u2", '{"operation":"pods"}')],
        active_run: null
      }
    }
  });
  await h.ai.selectSession("m1");
  assert.equal(h.ai.currentIsMcp, true);
  assert.equal(h.ai.canSteer, false);
  assert.equal(h.ai.listOrigin, "mcp");
  await flush();
  assert.equal(h.calls.sessions.at(-1), "mcp");
  await assert.rejects(h.ai.sendSteer("补充"), /没有进行中的任务/);
  await h.ai.selectSession("m2");
  await assert.rejects(h.ai.send("继续问"), /外部 MCP 的调用记录/);
  assert.equal(h.calls.run.length, 0);
});

test("切到 MCP 视图只向服务端要 MCP 记录，草稿先收起；新建会话回到对话视图并放回草稿", async t => {
  const h = await harness(t, {
    lists: {
      chat: [{ id: "chat-1", title: "对话", origin: "chat" }],
      mcp: [{ id: "mcp-1", title: "MCP · pods", origin: "mcp" }]
    },
    details: {
      "mcp-1": {
        id: "mcp-1",
        title: "MCP · pods",
        origin: "mcp",
        messages: [],
        active_run: null
      }
    }
  });
  assert.deepEqual(h.calls.sessions, ["chat"]);
  await h.ai.createSession();
  const draft = h.ai.sessionId;
  assert.match(draft, /^draft:/);
  await h.ai.setListOrigin("mcp");
  assert.equal(h.calls.sessions.at(-1), "mcp");
  assert.deepEqual(
    h.ai.sessions.map(item => item.id),
    ["mcp-1"]
  );
  // 当前的草稿不在 MCP 列表里：换成列表第一个
  assert.equal(h.ai.sessionId, "mcp-1");
  await h.ai.createSession();
  assert.equal(h.ai.listOrigin, "chat");
  assert.equal(h.ai.sessionId, draft);
  await flush();
  assert.deepEqual(
    h.ai.sessions.map(item => item.id),
    [draft, "chat-1"]
  );
});

// —— store：多会话并行与后台会话 ——

test("「问 AI」在当前会话执行时也新开一个会话，原来的在后台继续", async t => {
  const h = await harness(t);
  await h.ai.send("第一个问题");
  const first = h.ai.sessionId;
  await h.ai.ask({ scope: { env: "cluster-a" }, prompt: "检查 Pod" });
  assert.notEqual(h.ai.sessionId, first);
  assert.match(h.ai.sessionId, /^draft:/);
  assert.equal(h.ai.pendingInput, "检查 Pod");
  assert.equal(h.ai.backgroundRuns[first].run_id, "run-1");
});

test("后台会话：待批准提醒一次，结束按最终状态提醒；外部 MCP 的不提醒", async t => {
  const h = await harness(t);
  const { session, run } = await backgroundRun(h);
  // 切走后开始轮询（另外还有旧事件流的重连等待，到期后自然退出）
  assert.ok(h.timers.size >= 1);
  assert.equal(h.ai.activityOf({ id: session }), "running");
  h.state.active = [
    {
      session_id: session,
      run_id: run,
      status: "waiting_approval",
      origin: "chat",
      title: "长任务"
    },
    {
      session_id: "mcp-1",
      run_id: "run-mcp",
      status: "waiting_approval",
      origin: "mcp",
      title: "MCP · patch"
    }
  ];
  await h.timers.fire();
  assert.deepEqual(
    h.ai.takeNotices().map(item => [item.sessionId, item.type, item.message]),
    [[session, "warning", "会话『长任务』有操作等待批准"]]
  );
  assert.equal(h.ai.activityOf({ id: session }), "waiting_approval");
  // 仍在等待：不重复提醒
  await h.timers.fire();
  assert.equal(h.ai.takeNotices().length, 0);
  // 结束：取最终状态提醒；列表里旧的进行中快照不再显示
  h.state.active = [];
  h.state.runDetails.set(run, {
    id: run,
    session_id: session,
    status: "completed"
  });
  await h.timers.fire();
  assert.deepEqual(
    h.ai.takeNotices().map(item => [item.sessionId, item.type, item.message]),
    [[session, "success", "会话『长任务』已完成"]]
  );
  assert.deepEqual(h.calls.runDetail, [run]);
  assert.equal(
    h.ai.activityOf({ id: session, active_status: "running" }),
    null
  );
  // 没有后台会话了：停止轮询
  assert.equal(h.timers.size, 0);
});

test("后台自动批准：只批准当前这个批准点，外部 MCP 的不批准；切回时不再重复提交", async t => {
  const h = await harness(t);
  h.ai.autoApprove = true;
  const { session, run } = await backgroundRun(h);
  h.state.active = [
    {
      session_id: session,
      run_id: run,
      status: "waiting_approval",
      origin: "chat",
      title: "长任务"
    },
    {
      session_id: "mcp-1",
      run_id: "run-mcp",
      status: "waiting_approval",
      origin: "mcp"
    }
  ];
  const pending = [
    { action_id: "a1", name: "patch" },
    { action_id: "a2", name: "patch" }
  ];
  h.state.runDetails.set(run, {
    id: run,
    session_id: session,
    status: "waiting_approval",
    origin: "chat",
    pending_actions: pending
  });
  await h.timers.fire();
  assert.deepEqual(
    h.calls.decision.map(args => args.slice(0, 3)),
    [[run, "a1", "approve"]]
  );
  assert.deepEqual(h.calls.decision[0][3], {
    base_url: "https://model.example/v1",
    api_key: "local-test-key",
    model: "tool-model",
    max_input_tokens: null,
    max_output_tokens: null,
    compression_ratio: null,
    reasoning_effort: null
  });
  assert.deepEqual(h.calls.runDetail, [run]);
  assert.deepEqual(
    h.ai.takeNotices().map(item => [item.type, item.message]),
    [["success", "会话『长任务』已自动批准：patch"]]
  );
  assert.equal(h.ai.backgroundRuns[session].status, "running");
  // 切回这个会话：服务端还没处理完时 a1 仍是待批准，当前会话的自动批准不能再提交一次
  h.state.details.set(session, {
    id: session,
    title: "长任务",
    origin: "chat",
    messages: [user("q", "跑一个长任务")],
    active_run: {
      id: run,
      status: "waiting_approval",
      origin: "chat",
      event_seq: 2,
      pending_actions: [pending[0]]
    }
  });
  await h.ai.selectSession(session);
  await flush();
  assert.equal(h.calls.decision.length, 1);
  assert.equal(h.ai.pendingTools.length, 0);
});

test("后台自动批准遇到检查点还没写好会重试；其它失败关掉自动批准并提醒", async t => {
  const h = await harness(t);
  h.ai.autoApprove = true;
  const { session, run } = await backgroundRun(h);
  h.state.active = [
    {
      session_id: session,
      run_id: run,
      status: "waiting_approval",
      origin: "chat",
      title: "长任务"
    }
  ];
  h.state.runDetails.set(run, {
    id: run,
    session_id: session,
    status: "waiting_approval",
    origin: "chat",
    pending_actions: [{ action_id: "a1", name: "patch" }]
  });
  h.state.decisionErrors = [
    new AIRequestError("检查点未写入", 409, "checkpoint_pending")
  ];
  await h.timers.fire();
  assert.equal(h.calls.decision.length, 1);
  // 等 150ms 的重试
  await h.timers.fire();
  assert.equal(h.calls.decision.length, 2);
  assert.equal(h.ai.autoApprove, true);
  h.ai.takeNotices();
  // 下一个批准点：服务端拒绝 → 关掉自动批准
  h.state.runDetails.set(run, {
    id: run,
    session_id: session,
    status: "waiting_approval",
    origin: "chat",
    pending_actions: [{ action_id: "a2", name: "delete" }]
  });
  h.state.decisionErrors = [
    new AIRequestError("没有权限", 403, "operation_forbidden")
  ];
  h.state.active = [{ ...h.state.active[0] }];
  await h.timers.fire();
  assert.equal(h.ai.autoApprove, false);
  assert.match(h.ai.error, /自动批准失败，已关闭自动批准：没有权限/);
  assert.deepEqual(
    h.ai.takeNotices().map(item => item.type),
    ["error"]
  );
});

test("后台自动批准不重复提交同一个操作；已经不需要批准时不关自动批准", async t => {
  const h = await harness(t);
  h.ai.autoApprove = true;
  const { session, run } = await backgroundRun(h);
  h.state.active = [
    {
      session_id: session,
      run_id: run,
      status: "waiting_approval",
      origin: "chat",
      title: "长任务"
    }
  ];
  h.state.runDetails.set(run, {
    id: run,
    session_id: session,
    status: "waiting_approval",
    origin: "chat",
    pending_actions: [
      { action_id: "a1", name: "patch" },
      { action_id: "a2", name: "scale" }
    ]
  });
  await h.timers.fire();
  // 服务端还没恢复完：a1 仍显示待批准，下一次只提交 a2
  await h.timers.fire();
  assert.deepEqual(
    h.calls.decision.map(args => args[1]),
    ["a1", "a2"]
  );
  await h.timers.fire();
  assert.equal(h.calls.decision.length, 2);
  // 在另一个标签页批过了：服务端回 not_pending，不算失败
  h.state.runDetails.set(run, {
    id: run,
    session_id: session,
    status: "waiting_approval",
    origin: "chat",
    pending_actions: [{ action_id: "a3", name: "delete" }]
  });
  h.state.decisionErrors = [
    new AIRequestError("任务没有等待批准", 409, "not_pending")
  ];
  await h.timers.fire();
  assert.deepEqual(
    h.calls.decision.map(args => args[1]),
    ["a1", "a2", "a3"]
  );
  assert.equal(h.ai.autoApprove, true);
  assert.equal(h.ai.error, "");
});

test("后台会话轮末开了新一轮：不报已完成，接着跟踪新任务，待批准照样提醒", async t => {
  const h = await harness(t);
  const { session, run } = await backgroundRun(h);
  h.state.active = [
    {
      session_id: session,
      run_id: run,
      status: "running",
      origin: "chat",
      title: "长任务"
    }
  ];
  await h.timers.fire();
  assert.equal(h.ai.takeNotices().length, 0);
  // 服务端在轮末用剩下的补充开了新一轮：旧任务从结果里消失，同一会话出现新任务
  h.state.active = [
    {
      session_id: session,
      run_id: "run-next",
      status: "waiting_approval",
      origin: "chat",
      title: "长任务"
    }
  ];
  await h.timers.fire();
  assert.deepEqual(
    h.ai.takeNotices().map(item => [item.sessionId, item.type, item.message]),
    [[session, "warning", "会话『长任务』有操作等待批准"]]
  );
  assert.deepEqual(h.calls.runDetail, []);
  assert.equal(h.ai.backgroundRuns[session].run_id, "run-next");
  assert.equal(h.ai.activityOf({ id: session }), "waiting_approval");
  // 新一轮结束才提醒
  h.state.active = [];
  h.state.runDetails.set("run-next", {
    id: "run-next",
    session_id: session,
    status: "completed"
  });
  await h.timers.fire();
  assert.deepEqual(
    h.ai.takeNotices().map(item => [item.type, item.message]),
    [["success", "会话『长任务』已完成"]]
  );
  assert.deepEqual(h.calls.runDetail, ["run-next"]);
});

test("后台会话轮末开的新一轮进入待批准：勾了自动批准照样自动批准", async t => {
  const h = await harness(t);
  h.ai.autoApprove = true;
  const { session, run } = await backgroundRun(h);
  h.state.active = [
    {
      session_id: session,
      run_id: "run-next",
      status: "waiting_approval",
      origin: "chat",
      title: "长任务"
    }
  ];
  h.state.runDetails.set("run-next", {
    id: "run-next",
    session_id: session,
    status: "waiting_approval",
    origin: "chat",
    pending_actions: [{ action_id: "a1", name: "patch" }]
  });
  await h.timers.fire();
  assert.deepEqual(
    h.calls.decision.map(args => args.slice(0, 3)),
    [["run-next", "a1", "approve"]]
  );
  assert.deepEqual(
    h.ai.takeNotices().map(item => [item.type, item.message]),
    [["success", "会话『长任务』已自动批准：patch"]]
  );
  // 旧任务没有当成结束去取最终状态
  assert.ok(!h.calls.runDetail.includes(run));
});

test("旧版 AI 服务没有进行中任务接口：停止轮询，不影响切换会话", async t => {
  const h = await harness(t);
  h.state.activeError = new AIRequestError("Not Found", 404);
  const { session } = await backgroundRun(h);
  await h.timers.fire();
  assert.equal(h.timers.size, 0);
  // 徽标停在离开时的状态
  assert.equal(h.ai.activityOf({ id: session }), "running");
  await h.ai.selectSession(session);
  await h.ai.selectSession("other");
  assert.equal(h.timers.size, 0);
});
