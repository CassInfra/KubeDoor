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
  const originalRequire = instance.require.bind(instance);
  instance.require = id =>
    Object.hasOwn(overrides, id) ? overrides[id] : originalRequire(id);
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

const componentPath = path.resolve(
  __dirname,
  "../src/components/AI/AISessionListExportDialog.vue"
);
const { descriptor } = parse(fs.readFileSync(componentPath, "utf8"));
const source = compileScript(descriptor, {
  id: "ai-session-list-export-test"
}).content;

function mount(t) {
  const exported = [];
  const searched = [];
  const sessions = [
    {
      id: "new",
      title: "新会话",
      username: "alice",
      updated_at: new Date().toISOString(),
      tags: [{ tag: "dns", source: "user" }]
    },
    {
      id: "old",
      title: "旧会话",
      username: "bob",
      updated_at: new Date(Date.now() - 8 * 86400000).toISOString()
    }
  ];
  const api = {
    sessions: async (query, all) => {
      searched.push({ query, all });
      return { sessions: query ? [] : sessions };
    },
    exportSessions: async ids => {
      exported.push([...ids]);
      return { blob: new Blob(["zip"]), filename: "sessions.zip" };
    }
  };
  const component = compile(source, componentPath, {
    "element-plus": {
      ElMessage: {
        warning: () => {},
        error: () => {},
        success: () => {}
      }
    },
    "@/api/ai": { aiApi: api },
    "@/api/aiQuality": {
      normalizeAITags: value => (Array.isArray(value) ? value : []),
      sessionTagLabel: value => value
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
  const state = reactive({ visible: false });
  const app = renderer.createApp({
    render: () =>
      h(component, {
        modelValue: state.visible,
        "onUpdate:modelValue": value => (state.visible = value),
        all: true,
        currentName: "张三",
        currentUsername: "alice",
        userNames: { alice: "张三", bob: "李四" }
      })
  });
  const root = {};
  app.mount(root);
  const view = root._vnode.component.subTree.component.setupState;
  t.after(() => app.unmount());
  return { state, view, exported, searched };
}

test("导出对话框默认最近 7 天，可搜索、多选并导出选中的会话", async t => {
  const previousWindow = global.window;
  const previousDocument = global.document;
  const previousCreate = global.URL.createObjectURL;
  const previousRevoke = global.URL.revokeObjectURL;
  global.window = global;
  global.document = { createElement: () => ({ click() {} }) };
  global.URL.createObjectURL = () => "blob:test";
  global.URL.revokeObjectURL = () => {};
  t.after(() => {
    global.window = previousWindow;
    global.document = previousDocument;
    global.URL.createObjectURL = previousCreate;
    global.URL.revokeObjectURL = previousRevoke;
  });

  const h = mount(t);
  h.state.visible = true;
  await flush();

  assert.equal(h.searched[0].query, "");
  assert.equal(h.searched[0].all, true);
  assert.equal(h.view.baseSessions.length, 2);
  // 默认最近 7 天：8 天前的会话被过滤掉
  assert.deepEqual(
    h.view.filtered.map(item => item.id),
    ["new"]
  );
  assert.equal(h.view.ownerLabel(h.view.baseSessions[0]), "张三");

  h.view.range = [
    new Date(Date.now() - 10 * 86400000),
    new Date(Date.now() + 86400000)
  ];
  h.view.query = "李四";
  await h.view.runSearch();
  await flush();
  assert.equal(h.searched.at(-1).query, "李四");
  assert.equal(h.view.filtered.length, 1);
  assert.equal(h.view.filtered[0].id, "old");

  h.view.onSelectionChange([h.view.filtered[0]]);
  assert.deepEqual(h.view.selected, ["old"]);
  await h.view.exportSelected();
  assert.deepEqual(h.exported, [["old"]]);
});
