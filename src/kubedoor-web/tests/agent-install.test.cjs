const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const { test } = require("node:test");
const { parse, compileScript } = require("@vue/compiler-sfc");
const { createRenderer, h, nextTick } = require("vue");
const { transformSync } = Module.createRequire(
  require.resolve("vite/package.json")
)("esbuild");

function compile(filename, overrides = {}, vue = false) {
  const target = path.resolve(__dirname, filename);
  let source = fs.readFileSync(target, "utf8");
  if (vue) {
    const { descriptor } = parse(source, { filename: target });
    source = compileScript(descriptor, { id: "agent-install-test" }).content;
  }
  const instance = new Module(target, module);
  instance.paths = Module._nodeModulePaths(path.dirname(target));
  const original = instance.require.bind(instance);
  instance.require = id =>
    Object.hasOwn(overrides, id) ? overrides[id] : original(id);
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

const utils = compile("../src/views/workbench/install-utils.ts");
const notifyUtils = compile(
  "../src/views/system/notification/notification-utils.ts"
);
const options = (extra = {}) => ({
  env: "production",
  namespace: "kubedoor",
  master_url: "https://kubedoor.example.com",
  mode: "agent",
  agent_tag: "2.3.0",
  vmagent: "reuse",
  ksm: "auto",
  node_exporter: "auto",
  ...extra
});
// 服务端返回的安装参数还带着对话框里没有的集群别名、镜像拉取 Secret（旧任务里还可能有镜像仓库、地址）
const served = (extra = {}) =>
  options({
    aliases: ["生产"],
    image_repo: "registry.example.com/kubedoor",
    image_pull_secret: "pull-key",
    oss_url: "https://objects.example.com",
    remote_write_url: "https://metrics.example.com/write",
    ...extra
  });
// 正在使用的通用配置（地址已脱敏）
const settings = (extra = {}) => ({
  metrics_write_url: "http://monit:******@vm.example.com:8428/api/v1/write",
  oss_url: "",
  image_repo: "swr.cn-south-1.myhuaweicloud.com/starsl.cn",
  kubedoor_exturl: "https://kubedoor.example.com",
  ...extra
});
const task = (extra = {}) => ({
  id: "installation-1",
  status: "draft",
  revision: 1,
  context: "production",
  contexts: [{ name: "production", server: "https://k8s.example.com" }],
  options: served(),
  ...extra
});
// 消息通知的已保存配置：production 集群已有单独配置
const notificationSettings = (extra = {}) => ({
  default: {
    type: "dingding",
    at: "",
    configured: true,
    token_hint: "****cdef"
  },
  clusters: [
    {
      env: "production",
      type: "wecom",
      at: "zhangsan",
      configured: true,
      token_hint: "****a1b2"
    }
  ],
  envs: ["production"],
  ...extra
});
const WECOM_URL =
  "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=a1b2c3d4-0000-4bc4-97a0-0ec2c3f5a1b2";

const deferred = () => {
  let resolve;
  const promise = new Promise(yes => (resolve = yes));
  return { promise, resolve };
};
async function flush() {
  for (let i = 0; i < 3; i++) {
    await nextTick();
    await new Promise(resolve => setImmediate(resolve));
  }
}

async function harness(
  t,
  overrides = {},
  elementPlus = {},
  notification = {},
  props = {}
) {
  const oldStorage = global.localStorage;
  const oldWindow = global.window;
  const saved = new Map();
  const opened = [];
  const storageReads = [];
  global.localStorage = {
    getItem: key => {
      storageReads.push(key);
      return saved.get(key) || null;
    },
    setItem: (key, value) => saved.set(key, value),
    removeItem: key => saved.delete(key)
  };
  global.window = { open: (...args) => opened.push(args) };
  const calls = { start: 0, inspect: 0, inspected: [], test: [] };
  const api = {
    defaults: async () => ({
      ...served(),
      metrics_available: true,
      settings: settings()
    }),
    list: async () => [],
    inspect: async () => task(),
    repair: async () => ({
      task: null,
      message: "这个集群还没有 AI Kubeconfig"
    }),
    preflight: async (id, context, selected) =>
      task({ id, context, options: selected, status: "ready", revision: 2 }),
    start: async id => {
      calls.start++;
      return task({ id, status: "succeeded" });
    },
    get: async id => task({ id }),
    ...overrides
  };
  const inspect = api.inspect;
  api.inspect = (...args) => {
    calls.inspect++;
    calls.inspected.push(args);
    return inspect(...args);
  };
  const notifyApi = {
    getNotificationSettings: async () => ({
      success: true,
      data: notificationSettings()
    }),
    testNotification: async request => {
      calls.test.push(request);
      return { success: true, data: { ok: true, message: "发送成功" } };
    },
    ...notification
  };
  const component = compile(
    "../src/views/workbench/AgentInstallDialog.vue",
    {
      "@/api/agent-install": { agentInstallApi: api },
      "@/api/notification": notifyApi,
      "@/store/modules/user": {
        useUserStoreHook: () => ({ username: "alice" })
      },
      "@/views/system/notification/NotifyChannelFields.vue": { default: {} },
      "@/views/system/notification/notification-utils": notifyUtils,
      "./install-utils": utils,
      "element-plus": { ...elementPlus }
    },
    true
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
  const vnode = h(
    { ...component, render: () => null },
    { modelValue: true, ...props }
  );
  renderer.render(vnode, container);
  const vm = vnode.component.setupState;
  t.after(() => {
    renderer.render(null, container);
    global.localStorage = oldStorage;
    global.window = oldWindow;
  });
  await flush();
  return { vm, api, calls, saved, opened, storageReads };
}

test("每个安装参数和 context 的变更都会使已检测的计划失效", () => {
  const before = utils.installFingerprint("production", options());
  for (const [key, value] of Object.entries({
    env: "other",
    namespace: "other",
    master_url: "https://other.example.com",
    mode: "full",
    agent_tag: "new",
    vmagent: "install",
    ksm: "reuse",
    node_exporter: "install"
  }))
    assert.notEqual(
      before,
      utils.installFingerprint("production", options({ [key]: value })),
      key
    );
  assert.notEqual(before, utils.installFingerprint("staging", options()));
  // 参数以外的内容（通知配置、通用配置）变了也要重新检测；不再是对话框参数的地址不算
  assert.notEqual(
    before,
    utils.installFingerprint("production", options(), ["wecom"])
  );
  assert.equal(
    before,
    utils.installFingerprint(
      "production",
      options({ oss_url: "https://objects.example.com" })
    )
  );
});

test("对话框不提交别名、镜像仓库、镜像拉取 Secret 和地址，服务端返回的这几项也不带回去", async t => {
  const sent = [];
  const { vm } = await harness(t, {
    list: async () => [task()],
    preflight: async (id, context, selected) => {
      sent.push(selected);
      return task({ id, context, status: "ready", revision: 2 });
    }
  });
  assert.deepEqual({ ...vm.options }, options());
  await vm.preflight();
  assert.deepEqual(sent, [{ ...options(), notification: null }]);
  // 任务原样带回这几项也不影响「参数没改过」的判断
  assert.equal(vm.canInstall, true);
  vm.newInstall();
  assert.deepEqual({ ...vm.options }, options());
});

test("安装方式只决定三个采集组件的默认值，以前没有 vmagent 的任务按安装方式推", () => {
  assert.deepEqual(utils.collectorPreset("full"), {
    vmagent: "install",
    ksm: "auto",
    node_exporter: "auto"
  });
  assert.deepEqual(utils.collectorPreset("agent"), {
    vmagent: "reuse",
    ksm: "reuse",
    node_exporter: "reuse"
  });
  // 新建安装默认是完整安装
  assert.deepEqual(
    { ...utils.emptyInstallOptions(), env: "x" },
    {
      env: "x",
      namespace: "kubedoor",
      master_url: "",
      mode: "full",
      agent_tag: "",
      vmagent: "install",
      ksm: "auto",
      node_exporter: "auto"
    }
  );
  const pick = source => {
    const { vmagent, ksm, node_exporter } = utils.pickInstallOptions(source);
    return [vmagent, ksm, node_exporter];
  };
  // 以前的仅安装 Agent 什么采集组件都不装；以前的完整接入装 vmagent，另外两个保留检测出的结果
  assert.deepEqual(
    pick({ mode: "agent", ksm: "auto", node_exporter: "auto" }),
    ["reuse", "reuse", "reuse"]
  );
  assert.deepEqual(
    pick({ mode: "full", ksm: "install", node_exporter: "reuse" }),
    ["install", "install", "reuse"]
  );
  // 新任务按保存的原样恢复：仅安装 kubedoor-agent 也可以单独装某个组件
  assert.deepEqual(
    pick({
      mode: "agent",
      vmagent: "reuse",
      ksm: "reuse",
      node_exporter: "install"
    }),
    ["reuse", "reuse", "install"]
  );
  assert.deepEqual(
    utils.COLLECTOR_CHOICES.component.map(item => item.label),
    ["自动检测", "安装", "不安装"]
  );
  assert.deepEqual(
    utils.COLLECTOR_CHOICES.vmagent.map(item => item.value),
    ["install", "reuse"]
  );
});

test("集群唯一标识的说明里显示 external_labels 要有的实际键值对", async t => {
  assert.equal(
    utils.clusterLabelPair("cluster", " tx-flink-prod "),
    "cluster: tx-flink-prod"
  );
  assert.equal(
    utils.clusterLabelPair(undefined, ""),
    "origin_prometheus: <集群唯一标识>"
  );
  const { vm } = await harness(t, {
    defaults: async () => ({
      ...served(),
      metrics_available: true,
      settings: settings({ prom_k8s_tag_key: "origin_prometheus" })
    })
  });
  vm.options.env = "tx-flink-prod";
  assert.equal(vm.labelPair, "origin_prometheus: tx-flink-prod");
});

test("切换安装方式时三个采集组件换成默认值，之后每个还能单独改并随检测提交", async t => {
  const sent = [];
  const { vm } = await harness(t, {
    list: async () => [task()],
    preflight: async (id, context, selected) => {
      sent.push(selected);
      return task({
        id,
        context,
        options: selected,
        status: "ready",
        revision: 2
      });
    }
  });
  vm.changeMode("full");
  assert.deepEqual(
    [
      vm.options.mode,
      vm.options.vmagent,
      vm.options.ksm,
      vm.options.node_exporter
    ],
    ["full", "install", "auto", "auto"]
  );
  // 选了自动检测就说明怎么判断：kube-state-metrics 看 Service，node-exporter 看每个节点的 9100
  assert.equal(vm.autoDetecting, true);
  assert.match(
    utils.AUTO_DETECT_HINT,
    /app\.kubernetes\.io\/name=kube-state-metrics 标签、端口 8080 的 Service/
  );
  assert.match(
    utils.AUTO_DETECT_HINT,
    /每个 Linux 节点上都有使用主机网络、声明 9100 端口的运行中 Pod/
  );
  assert.match(vm.collectorHint, /^vmagent 把指标写入通用配置里的远程写地址/);
  vm.changeMode("agent");
  assert.deepEqual(
    [
      vm.options.mode,
      vm.options.vmagent,
      vm.options.ksm,
      vm.options.node_exporter
    ],
    ["agent", "reuse", "reuse", "reuse"]
  );
  assert.equal(vm.autoDetecting, false);
  assert.match(
    vm.collectorHint,
    /^不安装 vmagent 时用已有的 Prometheus \/ vmagent 采集/
  );
  vm.options.node_exporter = "install";
  await vm.preflight();
  assert.deepEqual(
    [sent[0].mode, sent[0].vmagent, sent[0].ksm, sent[0].node_exporter],
    ["agent", "reuse", "reuse", "install"]
  );
  assert.equal(vm.canInstall, true);
  // 改了任何一个组件都要重新检测
  vm.options.vmagent = "install";
  assert.equal(vm.canInstall, false);
});

test("检查地址和命名空间，不能将带口令的 master URL 当作普通连接地址", () => {
  assert.equal(utils.installValidation(options()), "");
  for (const address of [
    "",
    "file:///etc/passwd",
    "https://user:secret@example.com",
    "http://"
  ])
    assert.notEqual(
      utils.installValidation(options({ master_url: address })),
      ""
    );
  for (const namespace of ["Bad_Name", "a".repeat(64), "-invalid"])
    assert.notEqual(utils.installValidation(options({ namespace })), "");
});

test("恢复未完成任务优先选择记住的任务，不恢复已过期或成功任务", () => {
  const tasks = [
    task({ id: "success", status: "succeeded", updated_at: "2026-11-03" }),
    task({ id: "expired", status: "expired", updated_at: "2026-11-03" }),
    task({ id: "old", status: "running", updated_at: "2026-11-01" }),
    task({ id: "new", status: "failed", updated_at: "2026-11-02" })
  ];
  assert.equal(utils.recoverableInstall(tasks).id, "new");
  assert.equal(utils.recoverableInstall(tasks, "old").id, "old");
  assert.equal(utils.recoverableInstall(tasks.slice(0, 2)), undefined);
});

test("向导必须先检测，修改参数后再次禁止安装", async t => {
  const { vm, calls } = await harness(t, { list: async () => [task()] });
  await vm.start(false);
  assert.equal(calls.start, 0);
  await vm.preflight();
  assert.equal(vm.canInstall, true);
  vm.options.agent_tag = "other";
  await vm.start(false);
  assert.equal(vm.canInstall, false);
  assert.equal(calls.start, 0);
  await vm.preflight();
  await vm.start(false);
  assert.equal(calls.start, 1);
  assert.equal(vm.task.status, "succeeded");
});

const TAKEOVER = [
  {
    kind: "Deployment",
    name: "kubedoor-agent",
    namespace: "kubedoor",
    reason: "属于另一项安装：安装记录不在当前控制端，或集群名称不同"
  }
];
const OLD_RECORD = {
  kind: "InstallationRecord",
  id: "old-record",
  name: "production",
  reason:
    "旧安装记录（Agent 已上线，2026-11-13 19:53），Agent 已离线，可删除后重装"
};

function takeoverPreflight(preflights) {
  return async (id, context, selected, force) => {
    preflights.push(force);
    return force
      ? task({ id, context, options: selected, status: "ready", revision: 3 })
      : task({
          id,
          context,
          options: selected,
          status: "draft",
          revision: 2,
          takeover: TAKEOVER,
          checks: [
            {
              name: "安装预检",
              status: "error",
              message: "目标集群已有 Agent 资源，不会直接覆盖",
              forceable: true
            }
          ]
        });
  };
}

test("预检报目标集群已有 Agent 资源时，确认后带 force 重新检测再安装", async t => {
  const preflights = [];
  const confirms = [];
  const { vm, calls } = await harness(
    t,
    { list: async () => [task()], preflight: takeoverPreflight(preflights) },
    {
      ElMessageBox: {
        confirm: async (...args) => {
          confirms.push(args);
          return "confirm";
        }
      }
    }
  );
  await vm.preflight();
  assert.equal(vm.forceable, true);
  assert.equal(vm.canInstall, false);
  await vm.forcePreflight();
  assert.equal(confirms.length, 1);
  assert.equal(confirms[0][1], "强制覆盖安装");
  assert.deepEqual(preflights, [false, true]);
  assert.equal(vm.forceable, false);
  assert.equal(vm.canInstall, true);
  await vm.start(false);
  assert.equal(calls.start, 1);
});

test("预检报控制端有旧安装记录时，确认框列出记录并带 force 重新检测", async t => {
  const preflights = [];
  const confirms = [];
  const { vm } = await harness(
    t,
    {
      list: async () => [task()],
      preflight: async (id, context, selected, force) => {
        preflights.push(force);
        return force
          ? task({ id, context, options: selected, status: "ready", revision: 3 })
          : task({
              id,
              context,
              options: selected,
              status: "draft",
              revision: 2,
              takeover: [OLD_RECORD],
              checks: [
                {
                  name: "安装预检",
                  status: "error",
                  message:
                    "控制端有旧的安装记录：production（旧安装记录（Agent 已上线，2026-11-13 19:53），Agent 已离线，可删除后重装）。确认删除旧安装记录后，选择「强制覆盖安装」",
                  forceable: true
                }
              ]
            });
      }
    },
    {
      ElMessageBox: {
        confirm: async (...args) => {
          confirms.push(args);
          return "confirm";
        }
      }
    }
  );
  await vm.preflight();
  assert.equal(vm.forceable, true);
  assert.match(vm.takeoverText, /旧的安装记录/);
  await vm.forcePreflight();
  assert.equal(confirms[0][1], "删除旧安装记录");
  assert.equal(confirms[0][2].confirmButtonText, "删除旧记录并重新检测");
  const texts = confirms[0][0].children.map(child => child.children);
  assert.equal(
    texts[0],
    "将删除控制端里这些旧的安装记录（只删除记录，不会删除集群里正在运行的 Agent）："
  );
  assert.deepEqual(preflights, [false, true]);
});

test("强制覆盖的确认框点取消时不重新检测，普通检测不会带 force", async t => {
  const preflights = [];
  const { vm } = await harness(
    t,
    { list: async () => [task()], preflight: takeoverPreflight(preflights) },
    {
      ElMessageBox: {
        confirm: async () => {
          throw new Error("cancel");
        }
      }
    }
  );
  await vm.preflight();
  await vm.forcePreflight();
  // 检测按钮的点击事件不会被当成 force 传进去
  await vm.preflight({ type: "click" });
  assert.deepEqual(preflights, [false, false]);
  assert.equal(vm.canInstall, false);
});

test("向导只保存 task id，不将上传的 kubeconfig 写入浏览器存储", async t => {
  const { vm, saved } = await harness(t);
  await vm.upload({
    target: {
      files: [
        { name: "config", size: 10, text: async () => "secret-kubeconfig" }
      ],
      value: ""
    }
  });
  assert.deepEqual(
    [...saved],
    [["kubedoor-agent-install:alice", "installation-1"]]
  );
  assert.equal(vm.stage, 0);
  assert.equal(vm.selectedContext, "production");
});

test("超大上传不会调用后端，切换任务后旧请求不能覆盖新状态", async t => {
  const pending = deferred();
  const { vm, calls } = await harness(t, { inspect: () => pending.promise });
  await vm.upload({
    target: { files: [{ size: utils.MAX_KUBECONFIG_BYTES + 1 }], value: "" }
  });
  assert.equal(calls.inspect, 0);
  assert.match(vm.error, /1 MiB/);
  const uploading = vm.upload({
    target: {
      files: [{ name: "config", size: 10, text: async () => "secret" }],
      value: ""
    }
  });
  await vm.selectTask("another-task");
  pending.resolve(task({ id: "stale-upload" }));
  await uploading;
  assert.equal(vm.task.id, "another-task");
});

test("API 将后端业务错误显示为失败，并将预检 revision 用于安装", async () => {
  const requests = [];
  let fail = false;
  const api = compile("../src/api/agent-install.ts", {
    "@/utils/http": {
      http: {
        request: async (...args) => {
          requests.push(args);
          return fail
            ? { success: false, message: "权限不足" }
            : { success: true, data: task() };
        }
      }
    }
  }).agentInstallApi;
  await api.start("id/with/slashes", 7);
  assert.equal(
    requests[0][1],
    "/api/admin/agent-installations/id%2Fwith%2Fslashes/start"
  );
  assert.deepEqual(requests[0][2].data, { revision: 7 });
  fail = true;
  await assert.rejects(api.inspect("secret"), /权限不足/);
});

test("通用配置缺的项给出提醒，没有远程写地址时只能仅安装 kubedoor-agent", () => {
  assert.deepEqual(utils.missingSettings(settings()), [
    { key: "oss_url", label: "对象存储上传地址", required: false }
  ]);
  assert.deepEqual(
    utils
      .missingSettings(settings({ metrics_write_url: " " }))
      .map(item => [item.key, item.required]),
    [
      ["metrics_write_url", true],
      ["oss_url", false]
    ]
  );
  assert.equal(utils.missingSettings(undefined).length, 2);
  assert.equal(
    utils.settingsReminder("远程写地址"),
    "通用配置里还没有远程写地址。在系统管理 → 通用配置填写一次，以后安装 Agent 自动使用"
  );
  assert.equal(utils.GENERAL_SETTINGS_URL, "#/system/general-settings");
});

test("没有远程写地址：完整安装不可选；去通用配置填写后「重新读取」，计划要重新检测", async t => {
  let current = {
    ...served({ mode: "full" }),
    metrics_available: false,
    settings: settings({ metrics_write_url: "" })
  };
  const { vm, opened } = await harness(t, {
    defaults: async () => current,
    list: async () => [task()],
    preflight: async (id, context, selected) =>
      task({ id, context, options: selected, status: "ready", revision: 2 })
  });
  assert.equal(vm.metricsAvailable, false);
  assert.deepEqual(
    vm.missing.map(item => item.key),
    ["metrics_write_url", "oss_url"]
  );
  vm.newInstall();
  assert.equal(vm.options.mode, "agent");
  vm.openGeneralSettings();
  assert.deepEqual(opened, [
    ["#/system/general-settings", "_blank", "noopener"]
  ]);

  vm.options.env = "production";
  vm.options.master_url = "https://kubedoor.example.com";
  vm.task = task();
  await vm.preflight();
  assert.equal(vm.canInstall, true);
  // 在通用配置填好远程写地址后重新读取：完整安装可选，已检测的计划失效
  current = { ...current, metrics_available: true, settings: settings() };
  await vm.reloadDefaults();
  assert.equal(vm.metricsAvailable, true);
  assert.deepEqual(
    vm.missing.map(item => item.key),
    ["oss_url"]
  );
  assert.equal(vm.canInstall, false);
  // 又被删掉了：正在选的完整安装退回仅安装 kubedoor-agent，vmagent 跟着不装
  vm.changeMode("full");
  assert.equal(vm.options.vmagent, "install");
  current = {
    ...current,
    metrics_available: false,
    settings: settings({ metrics_write_url: "" })
  };
  await vm.reloadDefaults();
  assert.equal(vm.options.mode, "agent");
  assert.deepEqual(
    [vm.options.vmagent, vm.options.ksm, vm.options.node_exporter],
    ["reuse", "reuse", "reuse"]
  );
});

test("通知配置：填了就随检测提交，机器人地址只在服务端，重新检测留空沿用", async t => {
  const sent = [];
  const { vm } = await harness(t, {
    list: async () => [task()],
    preflight: async (id, context, selected) => {
      sent.push(selected);
      const { notification, ...rest } = selected;
      return task({
        id,
        context,
        status: "ready",
        revision: 2,
        options: {
          ...rest,
          notification: notification && {
            type: notification.type,
            at: notification.at,
            configured: true
          }
        }
      });
    }
  });
  // 这个集群已有单独配置：说明留空保持不变
  assert.equal(
    vm.existingText,
    "该集群已有单独配置：企业微信（****a1b2），留空保持不变，填写则覆盖"
  );
  // 只填了 @ 人没填地址：提示补地址，不发请求
  vm.notify.at = "lisi";
  await vm.preflight();
  assert.equal(sent.length, 0);
  assert.equal(vm.error, "通知配置请填写机器人地址");
  assert.ok(vm.expanded.includes("notify"));

  vm.notify.token = ` ${WECOM_URL} `;
  await vm.preflight();
  assert.deepEqual(sent.at(-1).notification, {
    type: "wecom",
    token: WECOM_URL,
    at: "lisi"
  });
  // 检测之后表单里不留机器人地址，显示「已填写」，留空重新检测沿用
  assert.equal(vm.notify.token, "");
  assert.deepEqual(vm.notifyKept, {
    type: "wecom",
    at: "lisi",
    configured: true
  });
  assert.equal(vm.notifyPlaceholder, "这次安装已填写，留空沿用");
  assert.equal(vm.canInstall, true);
  await vm.preflight();
  assert.deepEqual(sent.at(-1).notification, {
    type: "wecom",
    token: "",
    at: "lisi"
  });

  // 换了 IM 类型：计划失效，没填新地址不能检测
  vm.notify.type = "dingding";
  assert.equal(vm.canInstall, false);
  assert.equal(vm.notifyPlaceholder, "换了 IM 类型，请重新填写钉钉机器人地址");
  const count = sent.length;
  await vm.preflight();
  assert.equal(sent.length, count);
  assert.equal(vm.error, "通知配置换了 IM 类型，请重新填写机器人地址");

  // 不配置通知
  vm.clearNotification();
  assert.equal(vm.notifyKept, null);
  await vm.preflight();
  assert.equal(sent.at(-1).notification, null);
});

test("发送测试消息：填了地址用填的，没填测这个集群已有的单独配置，上次检测填的地址测不了", async t => {
  const { vm, calls } = await harness(t, { list: async () => [task()] });
  await vm.testNotify();
  // 没填地址、IM 类型和已有的单独配置一样：用已保存的
  assert.deepEqual(calls.test.at(-1), {
    env: "production",
    type: "wecom",
    token: "",
    at: ""
  });
  assert.deepEqual(vm.notifyTest.result, { type: "success", text: "发送成功" });

  vm.notify.type = "feishu";
  vm.notify.token = "hook-token";
  vm.notify.at = "ou_1";
  await vm.testNotify();
  assert.deepEqual(calls.test.at(-1), {
    env: "production",
    type: "feishu",
    token: "hook-token",
    at: "ou_1"
  });

  vm.notify.token = "";
  await vm.testNotify();
  assert.equal(calls.test.length, 2);
  assert.deepEqual(vm.notifyTest.result, {
    type: "warning",
    text: "集群 production 换了 IM 类型，请重新填写机器人地址"
  });

  vm.notifyKept = { type: "feishu", at: "", configured: true };
  await vm.testNotify();
  assert.equal(calls.test.length, 2);
  assert.match(vm.notifyTest.result.text, /发送测试消息请重新填写/);

  vm.options.env = "";
  vm.notify.token = "hook-token";
  await vm.testNotify();
  assert.equal(calls.test.length, 2);
  assert.equal(vm.notifyTest.result.text, "请先填写集群唯一标识");
});

test("测试接口出错时显示原因；读不到消息通知配置不影响安装", async t => {
  const { vm, calls } = await harness(
    t,
    { list: async () => [task()] },
    {},
    {
      getNotificationSettings: async () => {
        throw new Error("Network Error");
      },
      testNotification: async () => {
        throw { response: { status: 429, data: { success: false } } };
      }
    }
  );
  assert.equal(vm.existingText, "");
  assert.equal(vm.error, "");
  vm.notify.token = "abc123";
  await vm.testNotify();
  assert.deepEqual(vm.notifyTest.result, {
    type: "warning",
    text: "操作太频繁，请稍后再试"
  });
  assert.equal(vm.notifyTest.testing, false);
  assert.equal(calls.test.length, 0);
});

test("恢复带通知配置的任务：表单显示已填写，未改动时可以直接安装", async t => {
  const ready = task({
    status: "ready",
    options: {
      ...served(),
      notification: { type: "slack", at: "U012AB3CD", configured: true }
    }
  });
  const { vm } = await harness(t, { list: async () => [ready] });
  assert.equal(vm.task.id, "installation-1");
  assert.deepEqual(
    { ...vm.notify },
    { type: "slack", token: "", at: "U012AB3CD" }
  );
  assert.ok(vm.expanded.includes("notify"));
  assert.equal(vm.canInstall, true);
  vm.notify.at = "U999";
  assert.equal(vm.canInstall, false);
});

const layout = compile("../src/views/workbench/table-layout.ts");

test("Agent 管理表格列宽：表头一行放得下，可排序和带问号的另加图标宽度", () => {
  // 中文按字号 14px 算：6 个字 84，加左右内边距 24、边框 2
  assert.equal(layout.headerWidth("采集历史数据"), 110);
  // 可排序的再加排序图标 24（以前 110 宽，排序图标被挤到第二行）
  assert.equal(layout.headerWidth("新服务免确认", { sortable: true }), 134);
  assert.equal(
    layout.headerWidth("别名", { hint: true }),
    layout.headerWidth("别名") + 18
  );
  // 英文按大致宽度估算，宁大勿小
  assert.ok(layout.headerWidth("K8S", { sortable: true }) >= 3 * 9 + 48);
});

test("Agent 管理表格列宽：K8S 列按最长的集群名完整显示，不比表头窄，太长的截断", () => {
  const header = layout.headerWidth("K8S", { sortable: true });
  // 没有数据时用表头宽度
  assert.equal(layout.fitColumnWidth([], header), header);
  // 用传入的测量函数：最长的一项 + 内边距 24 + 边框 2
  const measure = text => text.length * 8;
  assert.equal(
    layout.fitColumnWidth(
      ["a", "production-apollo-ops", "beta"],
      header,
      measure
    ),
    21 * 8 + 26
  );
  // 空值不参与计算
  assert.equal(layout.fitColumnWidth(["", "ab"], 10, measure), 16 + 26);
  // 超过上限的截断（悬停看全名）
  assert.equal(
    layout.fitColumnWidth(["x".repeat(200)], header, measure),
    layout.NAME_COLUMN_MAX
  );
  assert.equal(layout.fitColumnWidth(["x".repeat(30)], 50, measure, 100), 100);
  // 默认用估算：中文按字号，比英文宽
  assert.ok(
    layout.estimateTextWidth("生产集群") > layout.estimateTextWidth("prod")
  );
});

// ---------------------------------------------------------------- 修复 Agent
const healthUtils = compile("../src/views/workbench/health-utils.ts");
// 服务端用保存的 AI Kubeconfig 建的修复任务：参数已预填（集群标识固定、命名空间固定 kubedoor、Agent 版本为推荐版本）
const repairTask = (extra = {}) =>
  task({
    id: "repair-1",
    context: "kubedoor-agent",
    contexts: [{ name: "kubedoor-agent", server: "https://k8s.example.com" }],
    repair: { env: "production", source: "ai-connection" },
    options: served({ namespace: "kubedoor", agent_tag: "2.6.0" }),
    ...extra
  });
const upload = text => ({
  target: {
    files: [{ name: "config", size: 10, text: async () => text }],
    value: ""
  }
});

test("修复：有 AI Kubeconfig 时直接到确认信息，集群标识不能改，检测提交的就是这个集群", async t => {
  const repairs = [];
  const sent = [];
  const { vm, calls, saved, storageReads } = await harness(
    t,
    {
      list: async () => {
        throw new Error("修复时不列出别的安装任务");
      },
      repair: async env => {
        repairs.push(env);
        return { task: repairTask(), message: "" };
      },
      preflight: async (id, context, selected) => {
        sent.push({ id, context, selected });
        // 服务端把命名空间定为现有 Agent 所在的，检测结果多一行「现有 Agent」
        return repairTask({
          status: "ready",
          revision: 2,
          options: { ...selected, namespace: "kubedoor" },
          checks: [
            {
              name: "现有 Agent",
              status: "success",
              message: "kubedoor/kubedoor-agent"
            }
          ]
        });
      }
    },
    {},
    {},
    {
      repairEnv: "production",
      repairConnection: { origin: "agent-install", context: "kubedoor-agent" }
    }
  );
  assert.deepEqual(repairs, ["production"]);
  assert.equal(vm.error, "");
  assert.equal(vm.task.id, "repair-1");
  assert.equal(vm.stage, 1);
  assert.equal(vm.isRepair, true);
  assert.equal(vm.identityLocked, true);
  assert.equal(vm.dialogTitle, "修复 Agent：production");
  assert.equal(vm.usingSavedConnection, true);
  assert.match(
    vm.repairText,
    /^用保存的 AI Kubeconfig（自动配置）连接集群，覆盖安装集群 production 的 Agent；集群唯一标识沿用现有的，命名空间固定为 kubedoor/
  );
  // 服务端预填的参数原样显示
  assert.deepEqual(
    [vm.options.env, vm.options.namespace, vm.options.agent_tag],
    ["production", "kubedoor", "2.6.0"]
  );
  await vm.preflight();
  assert.equal(sent.length, 1);
  assert.deepEqual(
    [sent[0].id, sent[0].context, sent[0].selected.env],
    ["repair-1", "kubedoor-agent", "production"]
  );
  assert.equal(vm.canInstall, true);
  await vm.start(false);
  assert.equal(calls.start, 1);
  assert.equal(calls.inspect, 0);
  // 修复不读也不写浏览器里记住的安装任务
  assert.deepEqual(storageReads, []);
  assert.equal(saved.size, 0);
});

test("修复：没有可用的 AI Kubeconfig 时停在上传，上传的 kubeconfig 建这个集群的修复任务", async t => {
  const { vm, calls } = await harness(
    t,
    {
      repair: async () => ({
        task: null,
        message: "这个集群还没有 AI Kubeconfig。"
      }),
      inspect: async (raw, repairEnv) =>
        repairTask({
          id: "repair-2",
          context: "admin@prod",
          contexts: [{ name: "admin@prod" }],
          repair: { env: repairEnv, source: "upload" }
        })
    },
    {},
    {},
    { repairEnv: "production" }
  );
  assert.equal(vm.stage, 0);
  assert.equal(vm.task, undefined);
  assert.equal(vm.repairMessage, "这个集群还没有 AI Kubeconfig。");
  // 服务端的原因后面接「请上传」，句号不重复
  assert.equal(
    vm.uploadForRepair,
    "这个集群还没有 AI Kubeconfig。请上传集群 production 的 kubeconfig（要能在集群里创建、修改 Agent 的资源），用它覆盖安装。"
  );
  assert.equal(vm.dialogTitle, "修复 Agent：production");
  await vm.upload(upload("secret-kubeconfig"));
  assert.deepEqual(calls.inspected, [["secret-kubeconfig", "production"]]);
  assert.equal(vm.task.repair.source, "upload");
  assert.equal(vm.repairMessage, "");
  assert.equal(vm.usingSavedConnection, false);
  assert.equal(vm.stage, 0);
  vm.continueToOptions();
  assert.equal(vm.stage, 1);
  assert.equal(vm.options.env, "production");
  assert.equal(vm.identityLocked, true);
  assert.match(
    vm.repairText,
    /^用上传的 kubeconfig 连接集群，覆盖安装集群 production 的 Agent/
  );
});

test("普通安装不恢复修复任务；在任务列表里选中修复任务按修复显示，也不记进浏览器存储", async t => {
  const repairing = repairTask({ status: "failed", updated_at: "2026-11-15" });
  const normal = task({
    id: "normal",
    status: "draft",
    updated_at: "2026-11-01"
  });
  assert.equal(
    utils.recoverableInstall([repairing, normal], "repair-1").id,
    "normal"
  );
  assert.equal(utils.recoverableInstall([repairing]), undefined);
  const { vm, saved, calls } = await harness(t, {
    list: async () => [repairing],
    get: async () => repairing
  });
  assert.equal(vm.task, undefined);
  assert.equal(vm.isRepair, false);
  assert.equal(vm.dialogTitle, "安装 Agent");
  assert.equal(vm.identityLocked, false);
  await vm.selectTask("repair-1");
  assert.equal(vm.isRepair, true);
  assert.equal(vm.dialogTitle, "修复 Agent：production");
  assert.equal(vm.identityLocked, true);
  assert.equal(saved.get("kubedoor-agent-install:alice"), undefined);
  // 「安装新集群」回到普通安装，普通上传不带要修复的集群
  vm.newInstall();
  assert.equal(vm.isRepair, false);
  await vm.upload(upload("kc"));
  assert.deepEqual(calls.inspected, [["kc", undefined]]);
});

test("修复时目标集群里没有找到这个集群的 Agent：确认 kubeconfig 连对了集群再强制覆盖", async t => {
  const preflights = [];
  const confirms = [];
  // master 给的没找到 Agent 的那一项（不是要接管的资源，命名空间为空）
  const missing = {
    kind: "Agent",
    name: "production",
    namespace: "",
    reason:
      "目标集群里没有找到集群 production 的 Agent，请确认 kubeconfig 连的是集群 production"
  };
  const { vm } = await harness(
    t,
    {
      repair: async () => ({ task: repairTask(), message: "" }),
      preflight: async (id, context, selected, force) => {
        preflights.push(force);
        return force
          ? repairTask({ status: "ready", revision: 3, options: selected })
          : repairTask({
              status: "draft",
              revision: 2,
              options: selected,
              takeover: [missing],
              checks: [
                {
                  name: "安装预检",
                  status: "error",
                  message: missing.reason,
                  forceable: true
                }
              ]
            });
      }
    },
    {
      ElMessageBox: {
        confirm: async (...args) => {
          confirms.push(args);
          return "confirm";
        }
      }
    },
    {},
    { repairEnv: "production" }
  );
  await vm.preflight();
  assert.equal(vm.forceable, true);
  assert.match(vm.takeoverText, /^目标集群里没有找到集群 production 的 Agent/);
  await vm.forcePreflight();
  assert.equal(confirms[0][1], "强制覆盖安装");
  // 确认框只说明没找到 Agent（服务端的原因）和确认后的结果，不显示成「Agent/production（）：…」那种接管资源的清单
  const texts = confirms[0][0].children.map(child => child.children);
  assert.equal(texts.length, 2);
  assert.equal(texts[0], missing.reason);
  assert.equal(
    texts[1],
    "确认后会在这个集群里重新安装 Agent，以 production 的名义接入控制端。"
  );
  assert.ok(texts.every(text => typeof text === "string"));
  assert.deepEqual(preflights, [false, true]);
  assert.equal(vm.canInstall, true);
  // 拆分：kind 为 Agent 的是没找到 Agent，其余是要接管的资源
  assert.deepEqual(utils.takeoverParts(undefined), {
    missing: [],
    records: [],
    resources: []
  });
  assert.deepEqual(
    utils.takeoverParts([missing, ...TAKEOVER]).resources,
    TAKEOVER
  );
  assert.deepEqual(utils.takeoverParts([OLD_RECORD]).records, [OLD_RECORD]);
  // AI Kubeconfig 的称呼和 Agent 列表那一列一样
  assert.equal(utils.connectionLabel({ origin: "agent-install" }), "自动配置");
  assert.equal(
    utils.connectionLabel({ origin: "upload", context: "admin@prod" }),
    "admin@prod"
  );
  assert.equal(utils.connectionLabel(null, "kubedoor-agent"), "kubedoor-agent");
});

test("修复相关接口：健康检查、开始修复，上传时带上要修复的集群", async () => {
  const requests = [];
  const api = compile("../src/api/agent-install.ts", {
    "@/utils/http": {
      http: {
        request: async (...args) => {
          requests.push(args);
          return { success: true, data: { task: null, message: "" } };
        }
      }
    }
  }).agentInstallApi;
  await api.health("prod");
  assert.deepEqual(requests[0].slice(0, 3), [
    "get",
    "/api/admin/agent-health",
    { params: { env: "prod" } }
  ]);
  assert.equal(requests[0][3].silent, true);
  // 检查最坏要 20~30 秒：不能用 http 默认的 10 秒超时
  assert.equal(requests[0][3].timeout, 60000);
  await api.repair("prod");
  assert.deepEqual(requests[1].slice(0, 3), [
    "post",
    "/api/admin/agent-installations/repair",
    { data: { env: "prod" } }
  ]);
  await api.inspect("kc", "prod");
  assert.deepEqual(requests[2][2].data, {
    kubeconfig: "kc",
    repair_env: "prod"
  });
  await api.inspect("kc");
  assert.deepEqual(requests[3][2].data, { kubeconfig: "kc" });
});

test("删除安装记录接口：按记录 id 或按集群标识", async () => {
  const requests = [];
  const api = compile("../src/api/agent-install.ts", {
    "@/utils/http": {
      http: {
        request: async (...args) => {
          requests.push(args);
          return { success: true, data: { deleted: [], running: [] } };
        }
      }
    }
  }).agentInstallApi;
  await api.delete("old-id");
  assert.deepEqual(requests[0].slice(0, 3), [
    "delete",
    "/api/admin/agent-installations/old-id",
    { params: undefined }
  ]);
  await api.deleteEnv("prod");
  assert.deepEqual(requests[1].slice(0, 3), [
    "delete",
    "/api/admin/agent-installations",
    { params: { env: "prod" } }
  ]);
});

const check = (key, group, status, name = key) => ({
  key,
  group,
  name,
  status,
  message: ""
});
const CHECKS = [
  check("connection", "agent", "success", "连接控制端"),
  check("events", "data", "warning", "K8S 事件上报"),
  check("component:vmagent", "component", "error", "vmagent"),
  check("kubeconfig", "repair", "success", "AI Kubeconfig"),
  check("future", "new-group", "skipped", "以后加的检查"),
  check("version", "agent", "warning", "Agent 版本")
];

test("修复弹框：检查项按分组显示，汇总说明离线 / 异常 / 需要注意 / 全部正常", () => {
  assert.deepEqual(
    healthUtils
      .groupChecks(CHECKS)
      .map(group => [group.label, group.checks.map(item => item.key)]),
    [
      ["Agent 与连接", ["connection", "version"]],
      ["组件", ["component:vmagent"]],
      ["数据上报", ["events"]],
      ["修复", ["kubeconfig"]],
      ["其他", ["future"]]
    ]
  );
  assert.deepEqual(healthUtils.groupChecks([]), []);
  assert.deepEqual(
    ["success", "warning", "error", "skipped"].map(healthUtils.healthTagType),
    ["success", "warning", "danger", "info"]
  );
  // Agent 离线时先说离线
  const offline = healthUtils.healthSummary({ online: false, checks: CHECKS });
  assert.equal(offline.type, "error");
  assert.match(offline.title, /^Agent 离线/);
  assert.deepEqual(
    healthUtils.healthSummary({ online: true, checks: CHECKS }),
    {
      type: "error",
      title: "发现 1 项异常：vmagent"
    }
  );
  const noErrors = CHECKS.filter(item => item.status !== "error");
  assert.deepEqual(
    healthUtils.healthSummary({ online: true, checks: noErrors }),
    { type: "warning", title: "有 2 项需要注意：K8S 事件上报、Agent 版本" }
  );
  const fine = CHECKS.filter(item =>
    ["success", "skipped"].includes(item.status)
  );
  assert.deepEqual(healthUtils.healthSummary({ online: true, checks: fine }), {
    type: "success",
    title: "全部检查通过（1 项跳过）"
  });
  assert.equal(
    healthUtils.healthSummary({ online: true, checks: [] }).type,
    "info"
  );
  // 修复说明：有 AI Kubeconfig 直接用，没有要上传，还没查到时两种都说
  const hints = [
    healthUtils.repairHint({
      configured: true,
      origin: "agent-install",
      context: "kubedoor-agent"
    }),
    healthUtils.repairHint({
      configured: true,
      origin: "upload",
      context: "admin@prod"
    }),
    healthUtils.repairHint({ configured: false }),
    healthUtils.repairHint(undefined)
  ];
  for (const hint of hints) assert.match(hint, /集群唯一标识和命名空间不变/);
  assert.match(hints[0], /保存的 AI Kubeconfig（自动配置）打开修复弹框/);
  assert.match(hints[0], /补装 vmagent/);
  assert.match(hints[1], /保存的 AI Kubeconfig（admin@prod）/);
  assert.match(hints[2], /还没有 AI Kubeconfig，需要上传/);
  assert.match(
    hints[3],
    /有 AI Kubeconfig 时直接用它打开修复弹框，没有时要上传/
  );
  assert.equal(healthUtils.formatCheckedAt("not a time"), "not a time");
  assert.equal(healthUtils.formatCheckedAt(""), "");
  assert.match(
    healthUtils.formatCheckedAt("2026-11-15T08:00:00Z"),
    /^2026-11-1[45] \d{2}:00:00$/
  );
});

test("修复弹框：打开就检查，检查失败也能点「修复（覆盖安装）」", async t => {
  const asked = [];
  let fail = true;
  const health = async env => {
    asked.push(env);
    if (fail)
      throw { response: { data: { message: "集群 production 没有接入" } } };
    return {
      env,
      online: true,
      version: "2.5.2",
      recommended_version: "2.6.0",
      namespace: "kubedoor",
      checked_at: "2026-11-15T08:00:00Z",
      checks: CHECKS.filter(item => item.status !== "error"),
      kubeconfig: { configured: true, origin: "agent-install" }
    };
  };
  const component = compile(
    "../src/views/workbench/AgentHealthDialog.vue",
    {
      "@/api/agent-install": { agentInstallApi: { health } },
      "./install-utils": utils,
      "./health-utils": healthUtils
    },
    true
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
  const events = { repair: [], visible: [] };
  const container = {};
  const vnode = h(
    { ...component, render: () => null },
    {
      modelValue: true,
      env: "production",
      onRepair: (env, configured) => events.repair.push([env, configured]),
      "onUpdate:modelValue": value => events.visible.push(value)
    }
  );
  renderer.render(vnode, container);
  t.after(() => renderer.render(null, container));
  const vm = vnode.component.setupState;
  await flush();
  assert.deepEqual(asked, ["production"]);
  assert.equal(vm.error, "集群 production 没有接入");
  assert.equal(vm.health, undefined);
  assert.equal(vm.loading, false);
  assert.match(vm.hint, /有 AI Kubeconfig 时直接用它/);
  // 重新检查
  fail = false;
  await vm.load();
  assert.equal(vm.error, "");
  assert.equal(vm.summary.type, "warning");
  assert.deepEqual(
    vm.groups.map(group => group.key),
    ["agent", "data", "repair", "other"]
  );
  assert.match(vm.hint, /保存的 AI Kubeconfig（自动配置）/);
  vm.repair();
  assert.deepEqual(events.repair, [["production", true]]);
  assert.deepEqual(events.visible, [false]);
});

// ---------------------------------------------------------------- 批量修复
const batchTask = (env, extra = {}) => ({
  id: `repair-${env}`,
  status: "draft",
  revision: 0,
  context: `${env}-ctx`,
  contexts: [{ name: `${env}-ctx` }],
  options: { ...options({ env }), notification: null },
  ...extra
});

function mountBatchRepair(t, rows, api) {
  const component = compile(
    "../src/views/workbench/AgentBatchRepairDialog.vue",
    {
      "@/api/agent-install": { agentInstallApi: api },
      "./install-utils": utils
    },
    true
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
  const events = { changed: 0 };
  const vnode = h(
    { ...component, render: () => null },
    {
      modelValue: true,
      rows,
      onChanged: () => events.changed++
    }
  );
  renderer.render(vnode, {});
  t.after(() => renderer.render(null, {}));
  return { vm: vnode.component.setupState, events };
}

test("批量修复：有 AI Kubeconfig 的建任务并开始，没有的跳过，结果直接显示", async t => {
  const calls = { repair: [], preflight: [], start: [], get: [] };
  const api = {
    defaults: async () => ({ agent_tag: "2.7.0" }),
    repair: async env => {
      calls.repair.push(env);
      if (env === "no-kube")
        return { task: null, message: "这个集群还没有 AI Kubeconfig。" };
      return { task: batchTask(env), message: "" };
    },
    preflight: async (id, context, opts, force) => {
      calls.preflight.push({ id, context, env: opts.env, force });
      return batchTask(opts.env, { status: "ready", revision: 2 });
    },
    start: async (id, revision) => {
      calls.start.push({ id, revision });
      return batchTask(id.replace("repair-", ""), {
        status: "running",
        revision
      });
    },
    get: async id => {
      calls.get.push(id);
      return batchTask(id.replace("repair-", ""), { status: "succeeded" });
    }
  };
  const { vm, events } = mountBatchRepair(
    t,
    [
      { key: "prod-a", online: true },
      { key: "no-kube", online: true }
    ],
    api
  );
  assert.deepEqual(
    vm.items.map(item => [item.env, item.status]),
    [
      ["prod-a", "pending"],
      ["no-kube", "pending"]
    ]
  );
  vm.confirmed = true;
  await vm.start();
  assert.deepEqual(calls.repair, ["prod-a", "no-kube"]);
  assert.deepEqual(calls.preflight, [
    { id: "repair-prod-a", context: "prod-a-ctx", env: "prod-a", force: true }
  ]);
  assert.deepEqual(calls.start, [{ id: "repair-prod-a", revision: 2 }]);
  assert.deepEqual(calls.get, ["repair-prod-a"]);
  assert.deepEqual(
    vm.items.map(item => [item.env, item.status]),
    [
      ["prod-a", "succeeded"],
      ["no-kube", "skipped"]
    ]
  );
  assert.equal(vm.items[0].message, "修复完成");
  assert.match(vm.items[1].message, /没有 AI Kubeconfig/);
  assert.equal(vm.percentage, 100);
  assert.equal(vm.progressStatus, "success");
  assert.equal(vm.summary, "成功 1，跳过 1");
  assert.equal(vm.version, "2.7.0");
  assert.equal(events.changed, 1);
});

test("批量修复：勾选补装 vmagent 时覆盖上次安装的采集选项", async t => {
  const calls = { preflight: [] };
  const api = {
    defaults: async () => ({ agent_tag: "2.7.0", metrics_available: true }),
    repair: async env => ({ task: batchTask(env), message: "" }),
    preflight: async (id, context, opts, force) => {
      calls.preflight.push({
        vmagent: opts.vmagent,
        ksm: opts.ksm,
        node_exporter: opts.node_exporter
      });
      return batchTask(opts.env, { status: "ready", revision: 2 });
    },
    start: async (id, revision) =>
      batchTask(id.replace("repair-", ""), {
        status: "running",
        revision
      }),
    get: async id =>
      batchTask(id.replace("repair-", ""), { status: "succeeded" })
  };
  const { vm } = mountBatchRepair(t, [{ key: "prod-e", online: true }], api);
  vm.installCollectors = true;
  vm.confirmed = true;
  await vm.start();
  assert.deepEqual(calls.preflight, [
    { vmagent: "install", ksm: "auto", node_exporter: "auto" }
  ]);
});

test("批量修复：通用配置没有远程写地址时不能补装 vmagent", async t => {
  const api = {
    defaults: async () => ({ agent_tag: "2.7.0", metrics_available: false }),
    repair: async env => ({ task: batchTask(env), message: "" })
  };
  const { vm } = mountBatchRepair(t, [{ key: "prod-f", online: true }], api);
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(vm.metricsAvailable, false);
  assert.equal(vm.installCollectors, false);
});

test("批量修复：预检要强制覆盖时先失败，勾选后重试并显示结果", async t => {
  const calls = { repair: [], preflight: [], start: [] };
  let allowForce = false;
  const api = {
    defaults: async () => ({ agent_tag: "2.7.0" }),
    repair: async env => {
      calls.repair.push(env);
      return { task: batchTask(env), message: "" };
    },
    preflight: async (id, context, opts, force) => {
      calls.preflight.push(force);
      if (!force)
        return batchTask(opts.env, {
          status: "draft",
          checks: [
            {
              name: "现有 Agent",
              status: "error",
              message: "脚本安装的 Agent",
              forceable: true
            }
          ]
        });
      allowForce = true;
      return batchTask(opts.env, { status: "ready", revision: 3 });
    },
    start: async (id, revision) => {
      calls.start.push({ id, revision });
      return batchTask(id.replace("repair-", ""), {
        status: "running",
        revision
      });
    },
    get: async id =>
      batchTask(id.replace("repair-", ""), { status: "succeeded" })
  };
  const { vm } = mountBatchRepair(t, [{ key: "prod-b", online: true }], api);
  vm.force = false;
  vm.confirmed = true;
  await vm.start();
  assert.equal(vm.items[0].status, "failed");
  assert.match(vm.items[0].message, /需要勾选「强制覆盖」/);
  assert.equal(calls.start.length, 0);
  assert.equal(vm.retryable, true);

  vm.force = true;
  await vm.start();
  assert.equal(allowForce, true);
  assert.deepEqual(calls.preflight, [false, true]);
  assert.deepEqual(calls.start, [{ id: "repair-prod-b", revision: 3 }]);
  assert.equal(vm.items[0].status, "succeeded");
  assert.equal(vm.items[0].message, "修复完成");
});

test("批量修复：这个集群正在安装或修复时接着等结果，不重复建任务", async t => {
  const calls = { repair: [], preflight: [], start: [] };
  const api = {
    defaults: async () => ({ agent_tag: "2.7.0" }),
    repair: async env => {
      calls.repair.push(env);
      return {
        task: batchTask(env, { status: "running", revision: 1 }),
        message: "这个集群正在安装或修复，下面是当前进度"
      };
    },
    preflight: async () => {
      calls.preflight.push(true);
      throw new Error("不应该预检");
    },
    start: async () => {
      calls.start.push(true);
      throw new Error("不应该再次开始");
    },
    get: async id =>
      batchTask(id.replace("repair-", ""), { status: "succeeded" })
  };
  const { vm } = mountBatchRepair(t, [{ key: "prod-c", online: true }], api);
  vm.confirmed = true;
  await vm.start();
  assert.deepEqual(calls.repair, ["prod-c"]);
  assert.deepEqual(calls.preflight, []);
  assert.deepEqual(calls.start, []);
  assert.equal(vm.items[0].status, "succeeded");
  assert.equal(vm.items[0].message, "修复完成");
});

test("批量修复：任务失败时把失败原因直接显示在这一行", async t => {
  const api = {
    defaults: async () => ({ agent_tag: "2.7.0" }),
    repair: async env => ({ task: batchTask(env), message: "" }),
    preflight: async (id, context, opts) =>
      batchTask(opts.env, { status: "ready", revision: 2 }),
    start: async (id, revision) =>
      batchTask(id.replace("repair-", ""), { status: "running", revision }),
    get: async id =>
      batchTask(id.replace("repair-", ""), {
        status: "failed",
        error: "Agent 未连接控制端"
      })
  };
  const { vm } = mountBatchRepair(t, [{ key: "prod-d", online: true }], api);
  vm.confirmed = true;
  await vm.start();
  assert.equal(vm.items[0].status, "failed");
  assert.equal(vm.items[0].message, "Agent 未连接控制端");
  assert.equal(vm.retryable, true);
});


const componentUtils = compile("../src/views/workbench/component-utils.ts");

test("组件列的简称和异常计数", () => {
  assert.equal(componentUtils.componentLabel("kubedoor-agent"), "agent");
  assert.equal(componentUtils.componentLabel("kube-state-metrics"), "ksm");
  assert.equal(componentUtils.componentLabel("vmagent"), "vmagent");
  assert.equal(componentUtils.componentLabel("custom"), "custom");

  const summary = status => ({
    env: "prod",
    status,
    summary: "",
    components: [],
    checked_at: ""
  });
  assert.equal(componentUtils.hasComponentIssue(undefined), false);
  assert.equal(componentUtils.hasComponentIssue(summary("success")), false);
  assert.equal(componentUtils.hasComponentIssue(summary("warning")), true);
  assert.equal(componentUtils.hasComponentIssue(summary("error")), true);
  assert.equal(componentUtils.componentIssueCount({ a: summary("success"), b: summary("warning") }), 1);
  assert.equal(componentUtils.componentChipTone("error"), "error");
  assert.equal(componentUtils.componentChipTone("unknown"), "unknown");

  const chips = componentUtils.componentChips({
    env: "prod",
    status: "warning",
    summary: "2 套 vmagent",
    components: [
      { name: "vmagent", status: "warning", message: "", workloads: 2, ready: 2, total: 2, namespaces: [], duplicate: true },
      { name: "kube-state-metrics", status: "success", message: "", workloads: 1, ready: 1, total: 1, namespaces: [], duplicate: false }
    ],
    checked_at: ""
  });
  assert.deepEqual(chips.map(chip => [chip.label, chip.workloads]), [["vmagent", 2], ["ksm", 1]]);

  // 后端检查失败时只返回 summary、没有 components：不能抛错，单元格要能显示汇总
  assert.deepEqual(componentUtils.componentChips(undefined), []);
  // 清理只给 vmagent / kube-state-metrics，而且 kubedoor 命名空间里确实有它的那一行
  const row = (name, namespaces) => ({ name, namespaces, status: "success", message: "", workloads: 1, ready: 1, total: 1, duplicate: false });
  assert.equal(componentUtils.cleanableComponent(row("vmagent", ["kubedoor", "ops-monit"])), true);
  assert.equal(componentUtils.cleanableComponent(row("kube-state-metrics", ["kubedoor"])), true);
  assert.equal(componentUtils.cleanableComponent(row("vmagent", ["ops-monit"])), false);
  assert.equal(componentUtils.cleanableComponent(row("node-exporter", ["kubedoor"])), false);
  assert.equal(componentUtils.cleanableComponent(row("kubedoor-agent", ["kubedoor"])), false);
  assert.match(componentUtils.cleanupHint(row("vmagent", ["kubedoor", "ops-monit"])), /ops-monit 里还有/);
  assert.match(componentUtils.cleanupHint(row("vmagent", ["kubedoor"])), /只有这一套/);
  assert.deepEqual(
    componentUtils.componentChips({
      env: "prod",
      status: "error",
      summary: "检查失败：TimeoutError"
    }),
    []
  );
});

// ---------------------------------------------------------------- 清理重复组件
const componentRow = (name, workloads, namespaces = ["kubedoor"]) => ({
  name,
  status: workloads > 1 ? "warning" : "success",
  message: "",
  workloads,
  ready: workloads,
  total: workloads,
  namespaces,
  duplicate: workloads > 1
});
const componentSummary = (env, rows, extra = {}) => ({
  env,
  status: rows.some(row => row.duplicate) ? "warning" : "success",
  summary: "",
  components: rows,
  checked_at: "2026-12-03T08:00:00Z",
  ...extra
});
const dedupeItem = (extra = {}) => ({
  component: "vmagent",
  namespace: "kubedoor",
  kind: "Deployment",
  name: "vmagent",
  uid: "uid-vmagent",
  workload: "Deployment/vmagent",
  backup: false,
  state: "planned",
  ...extra
});
const dedupeResult = (env, extra = {}) => ({
  env,
  scope: "kubedoor",
  dry_run: true,
  items: [],
  skipped: [],
  warnings: [],
  actions: [],
  backups: [],
  stale: [],
  summary: "",
  ...extra
});

test("清理重复组件：按组件检查结果判断重复、生成摘要和跳过原因", () => {
  const duplicated = componentSummary("prod", [
    componentRow("kubedoor-agent", 1),
    componentRow("vmagent", 2, ["kubedoor", "monitoring"]),
    componentRow("kube-state-metrics", 2, ["kubedoor", "monitoring"]),
    componentRow("node-exporter", 1)
  ]);
  assert.deepEqual(
    componentUtils.duplicateComponents(duplicated).map(row => row.name),
    ["vmagent", "kube-state-metrics"]
  );
  assert.equal(componentUtils.hasDuplicateComponents(duplicated), true);
  // 用组件列的简称
  assert.equal(
    componentUtils.duplicateSummary(duplicated),
    "vmagent ×2、ksm ×2"
  );
  assert.equal(componentUtils.dedupeSkipReason(duplicated), "");

  const clean = componentSummary("test", [componentRow("vmagent", 1)]);
  assert.equal(componentUtils.hasDuplicateComponents(clean), false);
  assert.equal(componentUtils.duplicateSummary(clean), "");
  assert.equal(componentUtils.dedupeSkipReason(clean), "没有重复组件，跳过");
  // 没检查过、Agent 离线、检查失败（只有 summary）都跳过，并说明原因
  assert.equal(componentUtils.hasDuplicateComponents(undefined), false);
  assert.match(
    componentUtils.dedupeSkipReason(undefined),
    /还没有组件检查结果/
  );
  assert.equal(
    componentUtils.dedupeSkipReason(
      componentSummary("off", [], { status: "skipped" })
    ),
    "Agent 离线，跳过"
  );
  assert.equal(
    componentUtils.dedupeSkipReason({
      env: "bad",
      status: "error",
      summary: "检查超时（15 秒）"
    }),
    "组件检查没有结果（检查超时（15 秒）），跳过"
  );
  // 只有 kubedoor-agent 重复也算（后端说明不处理的原因）
  assert.equal(
    componentUtils.hasDuplicateComponents(
      componentSummary("agent2", [
        componentRow("kubedoor-agent", 2, ["kubedoor", "old"])
      ])
    ),
    true
  );
});

test("非 kubedoor 组件：判断集群、摘要和跳过原因", () => {
  const foreign = componentSummary("prod", [
    componentRow("kubedoor-agent", 1),
    componentRow("vmagent", 2, ["kubedoor", "monitoring"]),
    componentRow("kube-state-metrics", 1, ["ops"]),
    componentRow("node-exporter", 1, ["kubedoor"])
  ]);
  assert.deepEqual(
    componentUtils.foreignNamespaces(foreign),
    ["monitoring", "ops"]
  );
  assert.equal(componentUtils.hasForeignComponents(foreign), true);
  assert.equal(
    componentUtils.foreignSummary(foreign),
    "vmagent（monitoring）、ksm（ops）"
  );
  assert.equal(componentUtils.foreignSkipReason(foreign), "");

  const clean = componentSummary("clean", [
    componentRow("vmagent", 1, ["kubedoor"])
  ]);
  assert.equal(componentUtils.hasForeignComponents(clean), false);
  assert.equal(
    componentUtils.foreignSkipReason(clean),
    "没有非 kubedoor 命名空间的采集组件，跳过"
  );
  assert.match(
    componentUtils.foreignSkipReason(undefined),
    /还没有组件检查结果/
  );
});

test("清理重复组件：资源说明、Helm、状态标签和检查 / 清理结果的汇总", () => {
  // 工作负载自己不写「属于」；ConfigMap 先备份，执行后显示备份名
  assert.deepEqual(componentUtils.dedupeItemNotes(dedupeItem()), []);
  assert.deepEqual(
    componentUtils.dedupeItemNotes(
      dedupeItem({ kind: "ConfigMap", name: "vmagent-config", backup: true })
    ),
    ["属于 Deployment/vmagent", "删除前先备份"]
  );
  assert.deepEqual(
    componentUtils.dedupeItemNotes(
      dedupeItem({
        kind: "ConfigMap",
        name: "vmagent-config",
        backup: true,
        backup_name: "kubedoor-backup-configmap-vmagent-config-20261203-080000",
        state: "deleted"
      })
    ),
    [
      "属于 Deployment/vmagent",
      "已备份为 kubedoor-backup-configmap-vmagent-config-20261203-080000"
    ]
  );
  // Helm 装的：工作负载那一行提醒会被装回来，同一套的其他资源只写属于谁
  assert.deepEqual(
    componentUtils.dedupeItemNotes(dedupeItem({ helm: "kube-prom" })),
    ["下次 helm upgrade 会装回来"]
  );
  assert.deepEqual(
    componentUtils.dedupeItemNotes(
      dedupeItem({ helm: "kube-prom", kind: "Service" })
    ),
    ["属于 Deployment/vmagent"]
  );
  assert.deepEqual(
    componentUtils.dedupeHelmReleases([
      dedupeItem({ helm: "kube-prom" }),
      dedupeItem({ helm: "kube-prom", kind: "Service" }),
      dedupeItem({ helm: "a-ksm" }),
      dedupeItem()
    ]),
    ["a-ksm", "kube-prom"]
  );
  assert.deepEqual(componentUtils.dedupeHelmReleases(undefined), []);

  assert.deepEqual(
    ["planned", "deleted", "failed", "skipped"].map(state => [
      componentUtils.DEDUPE_STATE_TEXT[state],
      componentUtils.dedupeStateType(state)
    ]),
    [
      ["待删除", "warning"],
      ["已删除", "success"],
      ["失败", "danger"],
      ["跳过", "info"]
    ]
  );
  assert.deepEqual(
    ["planned", "done", "failed"].map(state => [
      componentUtils.DEDUPE_ACTION_TEXT[state],
      componentUtils.dedupeActionType(state)
    ]),
    [
      ["将执行", "info"],
      ["已完成", "success"],
      ["失败", "danger"]
    ]
  );

  // 检查结果：待删除几项
  const plan = dedupeResult("prod", {
    items: [
      dedupeItem(),
      dedupeItem({ uid: "uid-cm", kind: "ConfigMap", backup: true })
    ]
  });
  assert.deepEqual(
    componentUtils.dedupePlanned(plan).map(item => item.uid),
    ["uid-vmagent", "uid-cm"]
  );
  assert.deepEqual(componentUtils.dedupePlanned(null), []);
  assert.deepEqual(componentUtils.dedupeOutcome(plan), {
    type: "warning",
    text: "将删除 2 项"
  });
  assert.deepEqual(componentUtils.dedupeOutcome(dedupeResult("prod")), {
    type: "info",
    text: "没有要删除的资源"
  });
  // 清理结果：删了几项、失败几项、跳过几项；后续操作失败也算失败
  const done = (items, actions = []) =>
    dedupeResult("prod", { dry_run: false, items, actions });
  assert.deepEqual(
    componentUtils.dedupeOutcome(
      done([
        dedupeItem({ state: "deleted" }),
        dedupeItem({ state: "deleted", uid: "b" })
      ])
    ),
    { type: "success", text: "已删除 2 项" }
  );
  assert.deepEqual(
    componentUtils.dedupeOutcome(
      done([
        dedupeItem({ state: "deleted" }),
        dedupeItem({ state: "failed", uid: "b", error: "HTTP 403" }),
        dedupeItem({ state: "skipped", uid: "c" })
      ])
    ),
    { type: "danger", text: "已删除 1 项，失败 1 项，跳过 1 项" }
  );
  assert.deepEqual(
    componentUtils.dedupeOutcome(
      done(
        [dedupeItem({ state: "deleted" })],
        [{ key: "repin_ksm", message: "改抓", state: "failed", error: "x" }]
      )
    ),
    { type: "danger", text: "已删除 1 项，1 个后续操作失败" }
  );
  assert.deepEqual(componentUtils.dedupeOutcome(done([])), {
    type: "info",
    text: "没有删除任何资源"
  });
  assert.equal(
    componentUtils.dedupeStaleText(
      dedupeResult("prod", { dry_run: false, stale: ["a", "b"] })
    ),
    "2 项检查之后集群有变化，没有处理"
  );
  assert.equal(componentUtils.dedupeStaleText(null), "");
});

test("清理重复组件接口：检查不带 confirm，清理带上核对过的 uid", async () => {
  const requests = [];
  const api = compile("../src/api/agent-install.ts", {
    "@/utils/http": {
      http: {
        request: async (...args) => {
          requests.push(args);
          return { success: true, data: dedupeResult("prod") };
        }
      }
    }
  }).agentInstallApi;
  await api.dedupeComponents("prod", "others", true);
  assert.deepEqual(requests[0].slice(0, 3), [
    "post",
    "/api/admin/agent-installations/components/dedupe",
    { data: { env: "prod", scope: "others", dry_run: true } }
  ]);
  assert.equal(requests[0][3].silent, true);
  await api.dedupeComponents("prod", "kubedoor", false, ["u1", "u2"]);
  assert.deepEqual(requests[1][2].data, {
    env: "prod",
    scope: "kubedoor",
    dry_run: false,
    confirm: ["u1", "u2"]
  });
});

function mountDedupe(t, rows, components, api, extra = {}) {
  const component = compile(
    "../src/views/workbench/AgentDedupeDialog.vue",
    {
      "@/api/agent-install": { agentInstallApi: api },
      "./install-utils": utils,
      "./component-utils": componentUtils
    },
    true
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
  const events = { changed: [] };
  const container = {};
  const dialog = { ...component, render: () => null };
  const props = {
    modelValue: true,
    rows,
    components,
    onChanged: envs => events.changed.push(envs),
    ...extra
  };
  const vnode = h(dialog, props);
  renderer.render(vnode, container);
  t.after(() => renderer.render(null, container));
  // 改 props（例如关闭弹框）：同一个容器重新渲染
  const update = extra =>
    renderer.render(h(dialog, { ...props, ...extra }), container);
  return { vm: vnode.component.setupState, events, update };
}

const DEDUPE_COMPONENTS = {
  "prod-a": componentSummary("prod-a", [
    componentRow("vmagent", 2, ["kubedoor", "monitoring"]),
    componentRow("kube-state-metrics", 2, ["kubedoor", "monitoring"])
  ]),
  "prod-b": componentSummary("prod-b", [
    componentRow("node-exporter", 2, ["kubedoor", "monitoring"])
  ]),
  clean: componentSummary("clean", [componentRow("vmagent", 1)])
};
const DEDUPE_ROWS = [
  { key: "prod-a", online: true },
  { key: "prod-b", online: true },
  { key: "clean", online: true },
  { key: "unknown", online: true }
];

test("清理非 kubedoor 组件弹框：默认 foreign 范围，只检查有非 kubedoor 组件的集群", async t => {
  const calls = [];
  const api = {
    dedupeComponents: async (env, scope, dryRun, confirm) => {
      calls.push({ env, scope, dryRun, confirm });
      return dedupeResult(env, {
        scope,
        items: [
          dedupeItem({
            component: "node-exporter",
            namespace: "monitoring",
            kind: "DaemonSet",
            name: "prometheus-node-exporter",
            uid: "uid-node",
            workload: "DaemonSet/prometheus-node-exporter"
          })
        ]
      });
    }
  };
  const { vm } = mountDedupe(
    t,
    DEDUPE_ROWS,
    DEDUPE_COMPONENTS,
    api,
    { initialScope: "foreign" }
  );
  await flush();
  assert.equal(vm.scope, "foreign");
  assert.deepEqual(
    vm.skippedEntries.map(entry => entry.env),
    ["clean", "unknown"]
  );
  assert.deepEqual(
    vm.activeViews.map(row => [row.entry.env, row.duplicates]),
    [
      ["prod-a", "非 kubedoor：vmagent（monitoring）、ksm（monitoring）"],
      ["prod-b", "非 kubedoor：node-exporter（monitoring）"]
    ]
  );
  assert.equal(
    vm.overview,
    "共 4 个集群：2 个有非 kubedoor 组件，2 个跳过"
  );
  await vm.check();
  assert.deepEqual(
    calls.map(call => [call.env, call.scope, call.dryRun]),
    [
      ["prod-a", "foreign", true],
      ["prod-b", "foreign", true]
    ]
  );
  assert.equal(vm.entries[0].phase, "checked");
  assert.equal(vm.plannedTotal, 2);
});

test("清理重复组件弹框：没有重复组件的集群跳过，选范围后检查、核对确认再清理", async t => {
  const calls = [];
  const api = {
    dedupeComponents: async (env, scope, dryRun, confirm) => {
      calls.push({ env, scope, dryRun, confirm });
      if (env === "prod-b" && dryRun)
        throw {
          response: { data: { message: "这个集群还没有保存 AI Kubeconfig" } }
        };
      if (dryRun)
        return dedupeResult(env, {
          scope,
          items: [
            dedupeItem(),
            dedupeItem({
              uid: "uid-cm",
              kind: "ConfigMap",
              name: "vmagent-config",
              backup: true
            })
          ],
          warnings: [
            "删了 KubeDoor 的 vmagent 后，指标只靠 monitoring 里的采集器"
          ],
          actions: [
            { key: "options", message: "更新安装选项", state: "planned" }
          ]
        });
      return dedupeResult(env, {
        scope,
        dry_run: false,
        items: [
          dedupeItem({ state: "deleted" }),
          dedupeItem({
            uid: "uid-cm",
            kind: "ConfigMap",
            name: "vmagent-config",
            backup: true,
            backup_name: "kubedoor-backup-configmap-vmagent-config-x",
            state: "deleted"
          })
        ],
        actions: [{ key: "options", message: "更新安装选项", state: "done" }],
        summary: "已删除 2 个资源"
      });
    }
  };
  const { vm, events } = mountDedupe(t, DEDUPE_ROWS, DEDUPE_COMPONENTS, api);
  await flush();
  // 没有重复组件 / 没有组件检查结果的不发请求
  assert.deepEqual(
    vm.skippedEntries.map(entry => entry.env),
    ["clean", "unknown"]
  );
  assert.deepEqual(
    vm.activeViews.map(row => [row.entry.env, row.duplicates, row.tag.text]),
    [
      ["prod-a", "重复：vmagent ×2、ksm ×2", "待检查"],
      ["prod-b", "重复：node-exporter ×2", "待检查"]
    ]
  );
  assert.equal(vm.overview, "共 4 个集群：2 个有重复组件，2 个跳过");
  // 没选范围不能检查
  await vm.check();
  assert.equal(calls.length, 0);

  vm.scope = "kubedoor";
  await flush();
  await vm.check();
  assert.deepEqual(
    calls.map(call => [call.env, call.scope, call.dryRun]),
    [
      ["prod-a", "kubedoor", true],
      ["prod-b", "kubedoor", true]
    ]
  );
  assert.deepEqual(
    vm.entries.map(entry => [entry.env, entry.phase]),
    [
      ["prod-a", "checked"],
      ["prod-b", "check-failed"],
      ["clean", "idle"],
      ["unknown", "idle"]
    ]
  );
  assert.equal(vm.entries[1].error, "这个集群还没有保存 AI Kubeconfig");
  assert.deepEqual([...vm.expanded], ["prod-a", "prod-b"]);
  assert.equal(vm.activeViews[0].tag.text, "将删除 2 项");
  assert.equal(vm.plannedTotal, 2);
  assert.equal(
    vm.overview,
    "检查结果：1 个集群共要删除 2 项，1 个集群检查失败，2 个跳过"
  );
  // 没勾选「已核对」不能清理
  assert.equal(vm.canStart, false);
  await vm.start();
  assert.equal(calls.length, 2);

  vm.confirmed = true;
  assert.equal(vm.canStart, true);
  await vm.start();
  // 只清理检查成功、有待删除资源的集群，confirm 是核对过的 uid
  assert.deepEqual(calls.slice(2), [
    {
      env: "prod-a",
      scope: "kubedoor",
      dryRun: false,
      confirm: ["uid-vmagent", "uid-cm"]
    }
  ]);
  assert.equal(vm.entries[0].phase, "done");
  assert.equal(vm.activeViews[0].tag.text, "已删除 2 项");
  assert.equal(vm.overview, "清理结果：已删除 2 项");
  assert.equal(vm.confirmed, false);
  assert.equal(vm.plannedTotal, 0);
  // 结束后让页面刷新清理过的集群
  assert.deepEqual(events.changed, [["prod-a"]]);
});

test("清理重复组件弹框：改范围清空检查结果；清理失败可以重新确认后重试", async t => {
  const calls = [];
  let failRun = true;
  const api = {
    dedupeComponents: async (env, scope, dryRun, confirm) => {
      calls.push({ env, scope, dryRun, confirm });
      if (dryRun)
        return dedupeResult(env, {
          scope,
          items: [dedupeItem({ uid: `${env}-uid` })]
        });
      if (failRun) throw new Error("请求超时");
      return dedupeResult(env, {
        scope,
        dry_run: false,
        items: [dedupeItem({ uid: `${env}-uid`, state: "deleted" })],
        stale: []
      });
    }
  };
  const { vm, events } = mountDedupe(t, DEDUPE_ROWS, DEDUPE_COMPONENTS, api);
  await flush();
  vm.scope = "others";
  await flush();
  await vm.check();
  assert.equal(vm.plannedTotal, 2);
  // 改范围：检查结果清空，要重新检查
  vm.scope = "kubedoor";
  await flush();
  assert.deepEqual(
    vm.entries.map(entry => entry.phase),
    ["idle", "idle", "idle", "idle"]
  );
  assert.equal(vm.plannedTotal, 0);
  assert.deepEqual([...vm.expanded], []);
  await vm.check();
  vm.confirmed = true;
  await vm.start();
  assert.deepEqual(
    vm.entries.slice(0, 2).map(entry => [entry.phase, entry.error]),
    [
      ["run-failed", "请求超时"],
      ["run-failed", "请求超时"]
    ]
  );
  assert.equal(vm.overview, "清理结果：已删除 0 项，2 个集群清理失败");
  // 请求失败时可能已经删了一部分：也让页面刷新
  assert.deepEqual(events.changed, [["prod-a", "prod-b"]]);
  // 重新勾选后重试失败的集群
  failRun = false;
  assert.equal(vm.plannedTotal, 2);
  vm.confirmed = true;
  await vm.start();
  assert.deepEqual(
    calls
      .filter(call => !call.dryRun)
      .map(call => [call.env, call.scope, call.confirm]),
    [
      ["prod-a", "kubedoor", ["prod-a-uid"]],
      ["prod-b", "kubedoor", ["prod-b-uid"]],
      ["prod-a", "kubedoor", ["prod-a-uid"]],
      ["prod-b", "kubedoor", ["prod-b-uid"]]
    ]
  );
  assert.deepEqual(
    vm.entries.slice(0, 2).map(entry => entry.phase),
    ["done", "done"]
  );
});

test("清理重复组件弹框：关闭后旧请求不再改列表，已经清理过的集群照样通知页面刷新", async t => {
  const pending = deferred();
  const api = {
    dedupeComponents: async (env, scope, dryRun) => {
      if (dryRun)
        return dedupeResult(env, {
          scope,
          items: [dedupeItem({ uid: `${env}-uid` })]
        });
      return pending.promise;
    }
  };
  const rows = [{ key: "prod-a", online: true }];
  const { vm, events, update } = mountDedupe(t, rows, DEDUPE_COMPONENTS, api);
  await flush();
  vm.scope = "kubedoor";
  await flush();
  await vm.check();
  vm.confirmed = true;
  const running = vm.start();
  await flush();
  assert.equal(vm.entries[0].phase, "running");
  // 清理中不能改范围
  assert.equal(vm.busy, true);
  // 关闭弹框：列表停止更新
  update({ modelValue: false });
  await flush();
  pending.resolve(
    dedupeResult("prod-a", {
      dry_run: false,
      items: [dedupeItem({ uid: "prod-a-uid", state: "deleted" })]
    })
  );
  await running;
  assert.equal(vm.entries[0].phase, "running");
  assert.equal(vm.entries[0].result, null);
  // 但清理已经发生：马上通知页面刷新这个集群
  assert.deepEqual(events.changed, [["prod-a"]]);
});
