const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const { test } = require("node:test");
const { createRenderer, h, nextTick, ref } = require("vue");
const { parse, compileScript } = require("vue/compiler-sfc");
const { transformSync } = Module.createRequire(
  require.resolve("vite/package.json")
)("esbuild");

function compileTs(filename) {
  const target = path.resolve(__dirname, filename);
  const source = fs.readFileSync(target, "utf8");
  const instance = new Module(target, module);
  instance.paths = Module._nodeModulePaths(path.dirname(target));
  instance._compile(
    transformSync(source, {
      loader: "ts",
      target: "es2018",
      format: "cjs"
    }).code,
    target
  );
  return instance.exports;
}

function compileVue(filename, overrides = {}) {
  const target = path.resolve(__dirname, filename);
  const source = fs.readFileSync(target, "utf8");
  const { descriptor } = parse(source, { filename: target });
  const compiled = compileScript(descriptor, {
    id: "image-updates-test"
  }).content;
  const instance = new Module(target, module);
  instance.paths = Module._nodeModulePaths(path.dirname(target));
  const original = instance.require.bind(instance);
  instance.require = id =>
    Object.hasOwn(overrides, id) ? overrides[id] : original(id);
  instance._compile(
    transformSync(compiled, {
      loader: "ts",
      target: "es2018",
      format: "cjs"
    }).code,
    target
  );
  return instance.exports;
}

const { buildUpdateAllTasks } = compileTs(
  "../src/layout/components/lay-image-update/update-all.ts"
);

function component(key, canUpdate = true) {
  return {
    key,
    component: key,
    label: `kubedoor-${key}`,
    can_update: canUpdate
  };
}

function payload({ localEnv = "local", master = true, rows } = {}) {
  return {
    local_env: localEnv,
    rows: rows ?? [
      component("master", master),
      component("ai"),
      component("alarm"),
      component("web"),
      component("setup", false),
      {
        key: "kubedoor-agent",
        component: "kubedoor-agent",
        label: "kubedoor-agent",
        can_update: true,
        agent_summary: {
          clusters: [
            { env: "remote-a", status: "update_available", online: true },
            { env: "remote-b", status: "update_available", online: true },
            { env: "remote-off", status: "update_available", online: false },
            { env: "remote-unknown", status: "unknown", online: true },
            ...(localEnv
              ? [{ env: localEnv, status: "update_available", online: true }]
              : [])
          ]
        }
      }
    ]
  };
}

test("一键更新：业务 agent → 非 master 组件 → 本集群 agent → master 最后", () => {
  const tasks = buildUpdateAllTasks(payload());
  assert.deepEqual(tasks, [
    { kind: "agents", envs: ["remote-a", "remote-b"], local: false },
    { kind: "component", component: "ai", master: false },
    { kind: "component", component: "alarm", master: false },
    { kind: "component", component: "web", master: false },
    { kind: "agents", envs: ["local"], local: true },
    { kind: "component", component: "master", master: true }
  ]);
  assert.equal(tasks.at(-1).master, true);
});

test("一键更新：master 不可更新时不排 master，其他组件照常更新", () => {
  const tasks = buildUpdateAllTasks(payload({ master: false }));
  assert.equal(
    tasks.some(task => task.kind === "component" && task.master),
    false
  );
  assert.deepEqual(
    tasks.filter(task => task.kind === "component").map(task => task.component),
    ["ai", "alarm", "web"]
  );
});

test("一键更新：没有可更新组件时返回空列表", () => {
  const tasks = buildUpdateAllTasks({
    local_env: "local",
    rows: [
      component("master", false),
      component("ai", false),
      {
        key: "kubedoor-agent",
        component: "kubedoor-agent",
        can_update: false,
        agent_summary: {
          clusters: [{ env: "local", status: "up_to_date", online: true }]
        }
      }
    ]
  });
  assert.deepEqual(tasks, []);
});

test("一键更新：local_env 为空时所有可更新 agent 都按业务集群处理", () => {
  const tasks = buildUpdateAllTasks(payload({ localEnv: "" }));
  assert.deepEqual(tasks[0], {
    kind: "agents",
    envs: ["remote-a", "remote-b"],
    local: false
  });
  assert.equal(
    tasks.some(task => task.kind === "agents" && task.local),
    false
  );
  assert.equal(tasks.at(-1).master, true);
});

test("一键更新：本集群 agent 没有更新时不生成 local agent 任务", () => {
  const tasks = buildUpdateAllTasks(
    payload({
      rows: [
        component("master"),
        component("ai"),
        {
          key: "kubedoor-agent",
          component: "kubedoor-agent",
          can_update: true,
          agent_summary: {
            clusters: [
              { env: "remote-a", status: "update_available", online: true },
              { env: "local", status: "up_to_date", online: true }
            ]
          }
        }
      ]
    })
  );
  assert.deepEqual(
    tasks.filter(task => task.kind === "agents"),
    [{ kind: "agents", envs: ["remote-a"], local: false }]
  );
  assert.equal(tasks.at(-1).master, true);
});

async function mountUpdatePanel(t, overrides = {}) {
  const calls = { checks: 0, agents: [], components: [], gets: 0 };
  const api = {
    checkImageUpdates: async () => {
      calls.checks += 1;
      return { success: true, data: payload() };
    },
    applyAgentImageUpdates: async envs => {
      calls.agents.push([...envs]);
      return {
        success: true,
        data: envs.map(env => ({ env, success: true }))
      };
    },
    applyImageUpdate: async component => {
      calls.components.push(component);
      return { success: true, data: {} };
    },
    getImageUpdates: async () => {
      calls.gets += 1;
      return { success: true, data: payload() };
    },
    ...overrides.api
  };
  const component = compileVue(
    "../src/layout/components/lay-image-update/index.vue",
    {
      "@/api/image-updates": api,
      "@/utils/usePermission": {
        usePermission: () => ({ isAdmin: ref(true) })
      },
      "vue-i18n": {
        useI18n: () => ({
          t: (key, params) =>
            params ? `${key}:${JSON.stringify(params)}` : key
        })
      },
      "element-plus": {
        ElMessage: {
          success() {},
          error() {},
          warning() {},
          info() {}
        },
        ElMessageBox: { confirm: async () => {} }
      },
      "@iconify-icons/ri/download-cloud-2-line": {},
      "./update-all": { buildUpdateAllTasks }
    }
  ).default;
  const renderer = createRenderer({
    createElement: () => ({}),
    createText: () => ({}),
    createComment: () => ({}),
    setText() {},
    setElementText() {},
    parentNode: () => null,
    nextSibling: () => null,
    insert() {},
    remove() {},
    patchProp() {}
  });
  const container = {};
  const vnode = h({ ...component, render: () => null });
  renderer.render(vnode, container);
  t.after(() => renderer.render(null, container));
  for (let i = 0; i < 3; i++) {
    await nextTick();
    await new Promise(resolve => setImmediate(resolve));
  }
  return { vm: vnode.component.setupState, calls };
}

test("一键更新：先检查，再按业务 agent → 组件 → 本地 agent → master 的顺序执行", async t => {
  const { vm, calls } = await mountUpdatePanel(t);
  await vm.handleUpdateAll();
  assert.equal(calls.checks, 1);
  assert.deepEqual(calls.agents, [["remote-a", "remote-b"], ["local"]]);
  assert.deepEqual(calls.components, ["ai", "alarm", "web", "master"]);
  assert.equal(calls.components.at(-1), "master");
  assert.equal(vm.updateAllRunning, false);
});

test("一键更新：检查失败时不执行任何更新", async t => {
  let checks = 0;
  const { vm, calls } = await mountUpdatePanel(t, {
    api: {
      checkImageUpdates: async () => {
        checks += 1;
        return { success: false, error: "检查失败" };
      }
    }
  });
  await vm.handleUpdateAll();
  assert.equal(checks, 1);
  assert.deepEqual(calls.agents, []);
  assert.deepEqual(calls.components, []);
  assert.equal(vm.updateAllRunning, false);
});

test("一键更新：没有可更新组件时只检查，不调用更新接口", async t => {
  const { vm, calls } = await mountUpdatePanel(t, {
    api: {
      checkImageUpdates: async () => ({
        success: true,
        data: payload({ master: false, rows: [component("master", false)] })
      })
    }
  });
  await vm.handleUpdateAll();
  assert.deepEqual(calls.agents, []);
  assert.deepEqual(calls.components, []);
  assert.equal(vm.updateAllRunning, false);
});

test("一键更新：某个 agent 失败也继续更新，master 仍然最后", async t => {
  const { vm, calls } = await mountUpdatePanel(t, {
    api: {
      applyAgentImageUpdates: async envs => ({
        success: true,
        data: envs.map(env => ({
          env,
          success: env !== "local",
          error: env === "local" ? "本地 agent 更新失败" : undefined
        }))
      })
    }
  });
  await vm.handleUpdateAll();
  assert.deepEqual(calls.components, ["ai", "alarm", "web", "master"]);
  assert.equal(calls.components.at(-1), "master");
  assert.equal(vm.updateAllRunning, false);
});
