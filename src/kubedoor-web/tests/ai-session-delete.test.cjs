const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const { createRenderer, h, reactive, ref, nextTick } = require("vue");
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

async function flush() {
  await nextTick();
  await new Promise(resolve => setImmediate(resolve));
  await nextTick();
}

function mount(t, { admin = false } = {}) {
  const confirms = [];
  const prompts = [];
  const deleted = [];
  const purged = [];
  const regenerated = [];
  const errors = [];
  const session = {
    id: "s1",
    title: "测试会话",
    username: "alice",
    messages: []
  };
  const ai = reactive({
    bootstrap: {
      username: "alice",
      is_admin: admin,
      clusters: [],
      skills: []
    },
    visible: false,
    sessionId: "s1",
    sessions: [session],
    messages: [],
    pendingTools: [],
    pendingInput: "",
    busy: false,
    sessionReady: true,
    sessionLoading: false,
    configured: true,
    provider: {},
    currentSession: session,
    scope: { env: null, namespace: null, deployment: null, pod: null },
    readOnly: false,
    globalWritable: true,
    clusterPermission: () => true,
    autoApprove: false,
    // 多会话并行 / 执行中补充 / MCP 视图
    listOrigin: "chat",
    currentIsMcp: false,
    canSteer: false,
    queuedSteers: [],
    restoredInput: "",
    notices: [],
    takeNotices: () => [],
    activityOf: () => null,
    setListOrigin: async () => {},
    deleteSession: async id => {
      deleted.push(id);
    },
    purgeSession: async id => {
      purged.push(id);
    },
    regenerateSessionTitle: async id => {
      regenerated.push(id);
      return "AI 新标题";
    },
    opsTip: async () => "",
    refreshBootstrap: async () => {},
    refreshSessions: async () => {},
    selectSession: async () => {}
  });
  const componentPath = path.resolve(
    __dirname,
    "../src/components/AI/AIChatDialog.vue"
  );
  const descriptor = parse(fs.readFileSync(componentPath, "utf8")).descriptor;
  const script = compileScript(descriptor, {
    id: "ai-session-delete"
  }).content;
  const component = compile(script, componentPath, {
    "@vueuse/core": { useMediaQuery: () => ref(false) },
    "element-plus": {
      ElMessage: {
        error: value => errors.push(value),
        success: () => {},
        warning: () => {}
      },
      ElMessageBox: {
        confirm: async (message, title) => {
          confirms.push({ message, title });
        },
        prompt: async (message, title) => {
          prompts.push({ message, title });
          return { value: "测试会话" };
        }
      }
    },
    "@/store/modules/ai": { useAIStoreHook: () => ai },
    "@/store/modules/user": {
      useUserStoreHook: () => ({ username: "alice", nickname: "张三" })
    },
    "@/utils/ai": {
      CONTEXT_HINT_RATIO: 0.6,
      aiRoleLabel: () => "",
      contextShare: () => 0,
      formatAIElapsed: () => "",
      formatAIStatus: () => "",
      normalizeAIMessages: value => value || [],
      shareLink: () => ""
    },
    "@/utils/clipboard": { copyText: async () => {} },
    "@/api/ai": {
      aiApi: {
        sessions: async () => ({ sessions: [] }),
        session: async () => session,
        purgeSession: async () => ({ success: true })
      }
    },
    "@/api/system": { getUsers: async () => ({ data: [] }) },
    "./AIScopeSelector.vue": { render: () => null },
    "./AIProviderDialog.vue": { render: () => null },
    "./AIMcpDialog.vue": { render: () => null },
    "./AIToolGroup.vue": { render: () => null },
    "./AIMarkdown.vue": { render: () => null },
    "./AIMemoryDialog.vue": { render: () => null },
    "./AIMemoryEditor.vue": { render: () => null },
    "./AIMemoryAttachments.vue": { render: () => null },
    "./AIBrandAvatar.vue": { render: () => null },
    "./AISessionExportDialog.vue": { render: () => null },
    "./AISessionListExportDialog.vue": { render: () => null },
    "./AIMessageFeedback.vue": { render: () => null },
    "./AISessionTags.vue": { render: () => null },
    "./AIShareDialog.vue": { render: () => null }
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
  const root = {};
  const app = renderer.createApp({ render: () => h(component) });
  app.mount(root);
  const view = root._vnode.component.subTree.component.setupState;
  t.after(() => app.unmount());
  return {
    ai,
    view,
    confirms,
    prompts,
    deleted,
    purged,
    regenerated,
    errors
  };
}

test("普通用户删除自己的会话：确认框只说删除，走软删除", async t => {
  const h = mount(t);
  await h.view.remove();
  await flush();
  assert.deepEqual(h.confirms, [
    {
      message: "删除会话“测试会话”？",
      title: "删除会话"
    }
  ]);
  assert.deepEqual(h.prompts, []);
  assert.deepEqual(h.deleted, ["s1"]);
  assert.deepEqual(h.purged, []);
  assert.deepEqual(h.errors, []);
});

test("管理员没勾选全量视图：删除自己的会话和普通用户一样软删除", async t => {
  const h = mount(t, { admin: true });
  await h.view.remove();
  await flush();
  assert.deepEqual(h.confirms, [
    {
      message: "删除会话“测试会话”？",
      title: "删除会话"
    }
  ]);
  assert.deepEqual(h.deleted, ["s1"]);
  assert.deepEqual(h.purged, []);
});

test("管理员勾选全量视图后：删除自己的会话走彻底删除", async t => {
  const h = mount(t, { admin: true });
  h.view.allSessions = true;
  await flush();
  await h.view.remove();
  await flush();
  assert.deepEqual(
    h.confirms.map(item => item.message),
    [
      "确定彻底删除会话“测试会话”？会话、消息、工具调用记录、运行记录都会从数据库删除，且不可恢复。"
    ]
  );
  assert.deepEqual(h.prompts, []);
  assert.deepEqual(h.deleted, []);
  assert.deepEqual(h.purged, ["s1"]);
});

test("更新名称：调用 AI 重新生成标题并同步全量列表", async t => {
  const h = mount(t);
  h.view.allList = [{ id: "s1", title: "测试会话", username: "alice" }];
  await h.view.updateTitle();
  await flush();
  assert.deepEqual(h.regenerated, ["s1"]);
  assert.equal(h.view.allList[0].title, "AI 新标题");
});

test("管理员在全量视图里删除他人的会话仍然彻底删除", async t => {
  const h = mount(t, { admin: true });
  h.view.allSessions = true;
  await flush();
  h.view.readOnlySession = {
    id: "s2",
    title: "他人会话",
    username: "bob",
    messages: []
  };
  h.view.readOnlyActive = true;
  await h.view.remove();
  await flush();
  assert.deepEqual(h.deleted, []);
  assert.deepEqual(h.purged, ["s2"]);
});
