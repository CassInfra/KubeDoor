const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const { createRenderer, h, nextTick, reactive } = require("vue");
const { parse, compileScript } = require("vue/compiler-sfc");
const { transformSync } = Module.createRequire(
  require.resolve("vite/package.json")
)("esbuild");

function compile(source, filename, overrides = {}) {
  const instance = new Module(filename, module);
  instance.paths = Module._nodeModulePaths(path.dirname(filename));
  const original = instance.require.bind(instance);
  instance.require = id =>
    Object.hasOwn(overrides, id) ? overrides[id] : original(id);
  instance._compile(
    transformSync(source, { loader: "ts", format: "cjs", target: "es2020" })
      .code,
    filename
  );
  return instance.exports;
}

// ---------- api module with a stubbed http ----------
let requests = [];
let reply = () => ({ success: true });
const reset = responder => {
  requests = [];
  reply = responder || (() => ({ success: true }));
};
const http = {
  request: async (method, url, param, config) => {
    requests.push({ method, url, param, config });
    return reply(method, url, param);
  }
};
const apiPath = path.resolve(__dirname, "../src/api/aiQuality.ts");
const api = compile(fs.readFileSync(apiPath, "utf8"), apiPath, {
  "@/utils/http": { http }
});

// ---------- component harness (same approach as ai-memory.test.cjs) ----------
async function flush() {
  await nextTick();
  await new Promise(resolve => setImmediate(resolve));
  await nextTick();
}

function mount(t, filename, props) {
  const errors = [];
  const toasts = [];
  const componentPath = path.resolve(
    __dirname,
    "../src/components/AI",
    filename
  );
  const descriptor = parse(fs.readFileSync(componentPath, "utf8")).descriptor;
  const script = compileScript(descriptor, {
    id: `quality-${filename}`
  }).content;
  const component = compile(script, componentPath, {
    "@/api/aiQuality": api,
    "element-plus": {
      ElMessage: {
        error: value => errors.push(value),
        success: value => toasts.push(value)
      }
    }
  }).default;
  component.render = () => null;
  const renderer = createRenderer({
    insert() {},
    remove() {},
    patchProp() {},
    createElement: () => ({}),
    createText: () => ({}),
    createComment: () => ({}),
    setText() {},
    setElementText() {},
    parentNode: () => null,
    nextSibling: () => null
  });
  const state = reactive({ ...props });
  const events = [];
  const root = {};
  const app = renderer.createApp({
    render: () =>
      h(component, {
        ...state,
        onUpdate: value => events.push(value)
      })
  });
  app.mount(root);
  const view = root._vnode.component.subTree.component.setupState;
  t.after(() => app.unmount());
  return { state, view, events, errors, toasts };
}

// ---------- api ----------
test("setMessageFeedback posts a normalized body to the encoded message path and stays silent", async () => {
  reset(() => ({
    success: true,
    feedback: { rating: -1, reason: "wrong_tool" }
  }));
  const response = await api.setMessageFeedback("m/1", {
    rating: -1,
    reason: "wrong_tool",
    comment: "   "
  });
  assert.equal(requests[0].method, "post");
  assert.equal(requests[0].url, "/api/ai/messages/m%2F1/feedback");
  // 空白备注不传:后端要求 comment 要么没有、要么 1~2000 字
  assert.deepEqual(requests[0].param, {
    data: { rating: -1, reason: "wrong_tool" }
  });
  assert.equal(requests[0].config.silent, true);
  assert.equal(response.feedback.reason, "wrong_tool");

  await api.setMessageFeedback("m/1", { rating: 1, comment: "  很有帮助  " });
  assert.deepEqual(requests[1].param, {
    data: { rating: 1, comment: "很有帮助" }
  });
});

test("clearMessageFeedback deletes the feedback and a success:false body throws", async () => {
  reset(() => ({ success: true }));
  await api.clearMessageFeedback("m 1");
  assert.equal(requests[0].method, "delete");
  assert.equal(requests[0].url, "/api/ai/messages/m%201/feedback");
  assert.equal(requests[0].param, undefined);
  assert.equal(requests[0].config.silent, true);

  reset(() => ({ success: false, message: "无权操作" }));
  await assert.rejects(api.setMessageFeedback("m1", { rating: 1 }), /无权操作/);
  await assert.rejects(api.clearMessageFeedback("m1"), /无权操作/);
  await assert.rejects(api.setSessionTags("s1", ["dns"]), /无权操作/);
});

test("setSessionTags puts the deduplicated tag list to the encoded session path", async () => {
  reset(() => ({ success: true, tags: [{ tag: "dns", source: "user" }] }));
  const response = await api.setSessionTags("s/1", ["dns", "dns", "", "istio"]);
  assert.equal(requests[0].method, "put");
  assert.equal(requests[0].url, "/api/ai/sessions/s%2F1/tags");
  assert.deepEqual(requests[0].param, { data: { tags: ["dns", "istio"] } });
  assert.equal(requests[0].config.silent, true);
  assert.deepEqual(response.tags, [{ tag: "dns", source: "user" }]);
});

test("label helpers and normalizeAITags tolerate unknown values", () => {
  assert.equal(api.sessionTagLabel("istio"), "Istio 路由");
  assert.equal(api.sessionTagLabel("whatever"), "whatever");
  assert.equal(api.feedbackReasonLabel("wrong_tool"), "工具用错");
  assert.equal(api.feedbackReasonLabel("custom"), "custom");
  assert.equal(api.FEEDBACK_REASONS.length, 6);
  assert.equal(api.SESSION_TAGS.length, 15);
  assert.deepEqual(
    api.normalizeAITags([
      "dns",
      { tag: "istio", source: "rule", confidence: 0.8 },
      { tag: "" },
      null,
      { tag: "custom", source: "weird" }
    ]),
    [
      { tag: "dns", source: "user", confidence: null },
      { tag: "istio", source: "rule", confidence: 0.8 },
      { tag: "custom", source: "user", confidence: null }
    ]
  );
  assert.deepEqual(api.normalizeAITags(null), []);
});

test("aiQualityErrorText picks the most useful message from http errors", () => {
  assert.equal(
    api.aiQualityErrorText({
      response: { status: 500, data: { message: "数据库挂了" } }
    }),
    "数据库挂了"
  );
  assert.equal(
    api.aiQualityErrorText({
      response: {
        status: 422,
        data: { detail: [{ loc: ["body", "rating"], msg: "rating 必填" }] }
      }
    }),
    "rating 必填"
  );
  assert.equal(
    api.aiQualityErrorText({ response: { status: 502, data: "<html>" } }),
    "请求失败（HTTP 502）"
  );
  assert.equal(api.aiQualityErrorText(new Error("网络中断")), "网络中断");
  assert.equal(api.aiQualityErrorText(undefined), "操作失败，请稍后重试");
});

// ---------- AIMessageFeedback ----------
test("thumbs up submits immediately, emits the server feedback and a second click clears it", async t => {
  reset((method, url) =>
    url.endsWith("/feedback") && method === "post"
      ? { success: true, feedback: { rating: 1, comment: null } }
      : { success: true }
  );
  const { state, view, events, toasts } = mount(t, "AIMessageFeedback.vue", {
    messageId: "m1",
    feedback: null
  });
  assert.equal(view.current, null);
  assert.equal(view.busy, false);

  await view.toggle(1);
  assert.equal(requests[0].method, "post");
  assert.equal(requests[0].url, "/api/ai/messages/m1/feedback");
  assert.deepEqual(requests[0].param, { data: { rating: 1 } });
  assert.equal(view.panel, null);
  assert.deepEqual(events, [{ rating: 1, comment: null }]);
  assert.deepEqual(toasts, ["已记录，谢谢反馈"]);

  // 父组件把最新反馈传回来之后,再点一次 👍 就是取消
  state.feedback = events[0];
  await flush();
  assert.equal(view.current.rating, 1);
  await view.toggle(1);
  assert.equal(requests[1].method, "delete");
  assert.deepEqual(events[1], null);
  assert.equal(state.feedback.rating, 1);
});

test("savedFeedback：后端直接返回反馈那一行，旧约定包在 feedback 里的也认", () => {
  const row = { id: "f1", message_id: "m1", rating: -1, reason: "wrong_tool" };
  assert.deepEqual(api.savedFeedback(row), row);
  assert.deepEqual(
    api.savedFeedback({ success: true, feedback: { rating: 1 } }),
    { rating: 1 }
  );
  assert.equal(api.savedFeedback({ success: true }), null);
  assert.equal(api.savedFeedback({ rating: 2 }), null);
  assert.equal(api.savedFeedback(null), null);
});

test("后端直接返回反馈那一行（真实格式）：照样回传给父组件，按钮能高亮，再点是取消", async t => {
  reset((method, url) =>
    url.endsWith("/feedback") && method === "post"
      ? {
          id: "f1",
          session_id: "s1",
          message_id: "m1",
          username: "ops",
          rating: 1,
          reason: null,
          comment: null
        }
      : { success: true }
  );
  const { state, view, events } = mount(t, "AIMessageFeedback.vue", {
    messageId: "m1",
    feedback: null
  });
  await view.toggle(1);
  assert.equal(events.length, 1);
  assert.equal(events[0].rating, 1);
  state.feedback = events[0];
  await flush();
  assert.equal(view.current.rating, 1);
  await view.toggle(1);
  assert.equal(requests[1].method, "delete");
  assert.deepEqual(events[1], null);
});

test("thumbs down opens the reason panel, prefills an existing rating and submits reason + trimmed comment", async t => {
  reset(() => ({
    success: true,
    feedback: { rating: -1, reason: "wrong_tool", comment: "看错了日志" }
  }));
  const { view, events } = mount(t, "AIMessageFeedback.vue", {
    messageId: "m2",
    feedback: { rating: -1, reason: "too_slow", comment: "旧备注" }
  });
  // 已有 👎:点「编辑」打开面板,带入旧原因和备注
  view.open(-1);
  assert.equal(view.panel, -1);
  assert.equal(view.reason, "too_slow");
  assert.equal(view.comment, "旧备注");
  // 再点一次同一个 chip 是取消选择
  view.pick("wrong_tool");
  assert.equal(view.reason, "wrong_tool");
  view.pick("wrong_tool");
  assert.equal(view.reason, "");
  view.pick("wrong_tool");
  view.comment = "  看错了日志  ";
  assert.equal(requests.length, 0);
  await view.submitPanel();
  assert.deepEqual(requests[0].param, {
    data: { rating: -1, reason: "wrong_tool", comment: "看错了日志" }
  });
  assert.equal(view.panel, null);
  assert.equal(view.reason, "");
  assert.deepEqual(events, [
    { rating: -1, reason: "wrong_tool", comment: "看错了日志" }
  ]);
});

test("thumbs down without an existing rating does not submit until the panel is confirmed", async t => {
  reset(() => ({ success: true, feedback: { rating: -1 } }));
  const { view, events } = mount(t, "AIMessageFeedback.vue", {
    messageId: "m3"
  });
  await view.toggle(-1);
  assert.equal(requests.length, 0);
  assert.equal(view.panel, -1);
  view.close();
  assert.equal(view.panel, null);
  await view.toggle(-1);
  // 只写备注、不选原因也能提交
  view.comment = "路由规则没看";
  await view.submitPanel();
  assert.deepEqual(requests[0].param, {
    data: { rating: -1, comment: "路由规则没看" }
  });
  assert.deepEqual(events, [{ rating: -1 }]);
});

test("feedback failures keep the panel open, toast the server message and emit nothing", async t => {
  reset(() => {
    throw { response: { status: 500, data: { message: "数据库挂了" } } };
  });
  const { view, events, errors } = mount(t, "AIMessageFeedback.vue", {
    messageId: "m4"
  });
  await view.open(-1);
  view.reason = "other";
  await view.submitPanel();
  assert.deepEqual(errors, ["数据库挂了"]);
  assert.deepEqual(events, []);
  assert.equal(view.panel, -1);
  assert.equal(view.saving, false);
  // 取消失败同样只提示、不 emit
  await view.submit(1, {});
  assert.equal(errors.length, 2);
  assert.deepEqual(events, []);
});

test("disabled feedback ignores every interaction", async t => {
  reset(() => ({ success: true, feedback: { rating: 1 } }));
  const { view, events } = mount(t, "AIMessageFeedback.vue", {
    messageId: "m5",
    disabled: true
  });
  await view.toggle(1);
  await view.toggle(-1);
  view.open(-1);
  await view.submit(1, {});
  assert.equal(requests.length, 0);
  assert.equal(view.panel, null);
  assert.deepEqual(events, []);
});

test("changing messageId closes an open panel", async t => {
  reset(() => ({ success: true }));
  const { state, view } = mount(t, "AIMessageFeedback.vue", {
    messageId: "m6"
  });
  view.open(-1);
  view.comment = "草稿";
  state.messageId = "m7";
  await flush();
  assert.equal(view.panel, null);
  assert.equal(view.comment, "");
});

// ---------- AISessionTags ----------
test("session tags show user tags, surface suggestions once and adopt them with the user tags", async t => {
  reset(() => ({
    success: true,
    tags: [
      { tag: "database", source: "user" },
      { tag: "dns", source: "user" },
      { tag: "istio", source: "rule" }
    ]
  }));
  const { state, view, events } = mount(t, "AISessionTags.vue", {
    sessionId: "s1",
    tags: [
      { tag: "database", source: "user" },
      { tag: "istio", source: "rule" }
    ],
    suggestions: [
      { tag: "dns", source: "rule" },
      { tag: "istio", source: "rule" }
    ]
  });
  assert.deepEqual(view.userValues, ["database"]);
  // istio 在 tags 和 suggestions 里都有,只出现一次
  assert.deepEqual(
    view.suggested.map(item => item.tag),
    ["istio", "dns"]
  );
  const taken = new Set(["database", "istio", "dns"]);
  assert.deepEqual(
    view.options.map(item => item.value),
    api.SESSION_TAGS.map(item => item.value).filter(v => !taken.has(v))
  );

  await view.add("dns");
  assert.equal(requests[0].method, "put");
  assert.equal(requests[0].url, "/api/ai/sessions/s1/tags");
  // 只提交用户标签 + 新采用的一条;规则建议 istio 由后端保留
  assert.deepEqual(requests[0].param, { data: { tags: ["database", "dns"] } });
  assert.deepEqual(
    events[0].map(item => `${item.tag}:${item.source}`),
    ["database:user", "dns:user", "istio:rule"]
  );
  // 父组件把服务端返回的标签传回来之后,重复添加同一个标签不发请求
  state.tags = events[0];
  await flush();
  assert.deepEqual(view.userValues, ["database", "dns"]);

  assert.equal(await view.add("dns"), false);
  assert.equal(requests.length, 1);
});

test("removing a tag re-puts the remaining user tags and the dropdown resets after picking", async t => {
  reset(() => ({ success: true, tags: [] }));
  const { state, view, events } = mount(t, "AISessionTags.vue", {
    sessionId: "s1",
    tags: [
      { tag: "database", source: "user" },
      { tag: "jvm", source: "user" },
      { tag: "istio", source: "rule" }
    ]
  });
  await view.remove("database");
  assert.deepEqual(requests[0].param, { data: { tags: ["jvm"] } });
  assert.deepEqual(events[0], []);

  state.tags = [{ tag: "jvm", source: "user" }];
  await flush();
  // 后端没返回 tags 字段时用本地结果兜底
  reset(() => ({ success: true }));
  view.adding = "network";
  await view.pick("network");
  // reset 清空了请求记录,这里是 pick 发出的那一条
  assert.equal(requests.length, 1);
  assert.deepEqual(requests[0].param, { data: { tags: ["jvm", "network"] } });
  assert.equal(view.adding, "");
  assert.deepEqual(
    events[1].map(item => item.tag),
    ["jvm", "network"]
  );
});

test("tag failures toast the server message, emit nothing and release the busy state", async t => {
  reset(() => {
    throw {
      response: { status: 403, data: { message: "只能修改自己的会话" } }
    };
  });
  const { view, events, errors } = mount(t, "AISessionTags.vue", {
    sessionId: "s1",
    tags: [{ tag: "database", source: "user" }]
  });
  assert.equal(await view.add("dns"), false);
  assert.equal(await view.remove("database"), false);
  assert.deepEqual(errors, ["只能修改自己的会话", "只能修改自己的会话"]);
  assert.deepEqual(events, []);
  assert.equal(view.saving, false);
});

test("disabled tags never call the api", async t => {
  reset(() => ({ success: true, tags: [] }));
  const { view, events } = mount(t, "AISessionTags.vue", {
    sessionId: "s1",
    tags: [
      { tag: "database", source: "user" },
      { tag: "dns", source: "model" }
    ],
    disabled: true
  });
  assert.equal(await view.add("dns"), false);
  assert.equal(await view.remove("database"), false);
  assert.equal(requests.length, 0);
  assert.deepEqual(events, []);
  assert.deepEqual(
    view.suggested.map(item => [item.tag, item.source]),
    [["dns", "model"]]
  );
});
