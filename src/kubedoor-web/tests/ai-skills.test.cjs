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
  const originalRequire = instance.require.bind(instance);
  instance.require = id =>
    Object.hasOwn(overrides, id) ? overrides[id] : originalRequire(id);
  instance._compile(
    transformSync(fs.readFileSync(target, "utf8"), {
      loader: "ts",
      target: "es2015",
      format: "cjs"
    }).code,
    target
  );
  return instance.exports;
}

const utils = compile("../src/utils/ai.ts");

const flush = async () => {
  for (let i = 0; i < 3; i++) {
    await nextTick();
    await new Promise(resolve => setImmediate(resolve));
  }
};

function harness(t, skills) {
  const previousWindow = global.window;
  const previousStorage = global.localStorage;
  const storage = new Map();
  global.window = { setTimeout, clearTimeout };
  global.localStorage = {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key)
  };
  const state = { username: "alice", skills };
  const runs = [];
  const api = {
    bootstrap: async () => ({
      enabled: true,
      username: state.username,
      permission: "rw",
      skills: state.skills,
      clusters: [{ env: "cluster-a", online: true }]
    }),
    sessions: async () => ({ sessions: [] }),
    session: async id => ({
      id,
      title: "新会话",
      messages: [],
      active_run: null
    }),
    createSession: async () => ({
      id: "session-1",
      title: "新会话",
      messages: [],
      active_run: null
    }),
    run: async (id, body) => {
      runs.push({ id, body });
      return { run_id: "run-1", status: "running" };
    },
    generateSessionTitle: async () => ({
      title: "新会话",
      generated: true
    }),
    summarizeMemory: async () => ({ title: "经验", content: "内容" }),
    decision: async () => ({ status: "running" }),
    cancel: async () => ({ status: "cancelled" })
  };
  const pinia = createPinia();
  const ai = compile("../src/store/modules/ai.ts", {
    "@/store": { store: pinia },
    "@/utils/ai": utils,
    "@/api/ai": {
      aiApi: api,
      AIRequestError: class AIRequestError extends Error {},
      // 让发送后的流保持 pending；这里只断言 run 请求体
      streamAIEvents: () => new Promise(() => {})
    }
  }).useAIStore(pinia);
  t.after(async () => {
    ai.$dispose();
    await flush();
    global.window = previousWindow;
    global.localStorage = previousStorage;
  });
  return { ai, state, runs };
}

const skills = [{ id: "skill-1", name: "Skill One" }, { name: "Skill Two" }];

test("bootstrap selects every available skill once and keeps later manual choices", async t => {
  const { ai } = harness(t, skills);
  await ai.open();
  assert.deepEqual(ai.skillIds, ["skill-1", "Skill Two"]);
  ai.skillIds = ["skill-1"];
  await ai.refreshBootstrap();
  assert.deepEqual(ai.skillIds, ["skill-1"]);
});

test("changing accounts resets the selection and selects the new account's skills", async t => {
  const { ai, state } = harness(t, [
    { id: "alice-skill", name: "Alice Skill" }
  ]);
  await ai.open();
  assert.deepEqual(ai.skillIds, ["alice-skill"]);
  state.username = "bob";
  state.skills = [
    { id: "bob-skill", name: "Bob Skill" },
    { id: "bob-skill-2", name: "Bob Skill 2" }
  ];
  await ai.refreshBootstrap();
  assert.deepEqual(ai.skillIds, ["bob-skill", "bob-skill-2"]);
});

test("default selection sends every available skill id", async t => {
  const { ai, runs } = harness(t, skills);
  await ai.open();
  ai.saveProvider({
    base_url: "https://model.example/v1",
    model: "tool-model",
    api_key: "local-test-key"
  });
  await ai.send("看看服务状态");
  assert.equal(runs.length, 1);
  assert.deepEqual(runs[0].body.skill_ids, ["skill-1", "Skill Two"]);
});

test("cancelling every skill sends an empty skill_ids list", async t => {
  const { ai, runs } = harness(t, skills);
  await ai.open();
  ai.saveProvider({
    base_url: "https://model.example/v1",
    model: "tool-model",
    api_key: "local-test-key"
  });
  ai.skillIds = [];
  await ai.send("看看服务状态");
  assert.equal(runs.length, 1);
  assert.deepEqual(runs[0].body.skill_ids, []);
});
