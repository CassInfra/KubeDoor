const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const { test } = require("node:test");
const { transformSync } = Module.createRequire(
  require.resolve("vite/package.json")
)("esbuild");

function compile(filename) {
  const target = path.resolve(__dirname, filename);
  const source = fs.readFileSync(target, "utf8");
  const instance = new Module(target, module);
  instance.paths = Module._nodeModulePaths(path.dirname(target));
  instance._compile(
    transformSync(source, { loader: "ts", target: "es2020", format: "cjs" }).code,
    target
  );
  return instance.exports;
}

const utils = compile("../src/views/system/vmagent-jobs/vmagent-jobs-utils.ts");

test("空文本和注释通过", () => {
  assert.equal(utils.yamlJobsError(""), "");
  assert.equal(utils.yamlJobsError("   \n"), "");
  assert.equal(utils.yamlJobsError("# 只有注释\n"), "");
});

test("YAML 数组和 scrape_configs 对象通过", () => {
  assert.equal(
    utils.yamlJobsError('- job_name: a\n  static_configs:\n  - targets: ["a:1"]\n'),
    ""
  );
  assert.equal(
    utils.yamlJobsError('scrape_configs:\n- job_name: a\n'),
    ""
  );
});

test("YAML 语法错误返回原因", () => {
  const message = utils.yamlJobsError("- job_name: [\n");
  assert.match(message, /^YAML 语法错误：/);
});

test("不支持的顶层结构返回原因", () => {
  assert.equal(
    utils.yamlJobsError("global:\n  scrape_interval: 10s\n"),
    "只支持 YAML 数组，或带 scrape_configs 的对象"
  );
  assert.equal(
    utils.yamlJobsError("scrape_configs:\n  job_name: a\n"),
    "scrape_configs 必须是数组"
  );
});

test("状态和 vmagent 文案", () => {
  assert.equal(utils.syncLabel(true), "已同步");
  assert.equal(utils.syncLabel(false), "待下发");
  assert.equal(utils.syncTagType(true), "success");
  assert.equal(utils.syncTagType(false), "warning");
  assert.equal(utils.vmagentLabel("install"), "已安装");
  assert.equal(utils.vmagentLabel("reuse"), "不安装");
  assert.equal(utils.vmagentLabel("unknown"), "未知");
  assert.equal(utils.vmagentTagType("install"), "success");
  assert.equal(utils.vmagentTagType("reuse"), "info");
  assert.equal(utils.vmagentTagType("unknown"), "warning");
  assert.equal(utils.PUSH_STATUS_LABEL.success, "成功");
  assert.equal(utils.PUSH_STATUS_LABEL.skipped, "已跳过");
  assert.equal(utils.PUSH_STATUS_LABEL.error, "失败");
  assert.equal(utils.PUSH_STATUS_TYPE.skipped, "warning");
  assert.equal(utils.clusterConfigLabel({ has_config: false, cluster_synced: true }), "未配置");
  assert.equal(utils.clusterConfigLabel({ has_config: false, cluster_synced: false }), "待下发");
  assert.equal(utils.clusterConfigLabel({ has_config: true, cluster_synced: true }), "已同步");
  assert.equal(utils.clusterConfigTagType({ has_config: false, cluster_synced: true }), "info");
  assert.equal(utils.clusterConfigTagType({ has_config: false, cluster_synced: false }), "warning");
  assert.equal(utils.clusterConfigTagType({ has_config: true, cluster_synced: true }), "success");
  assert.equal(utils.builtinLabel({ builtin_synced: false, builtin_pushed_at: null }), "未下发");
  assert.equal(utils.builtinLabel({ builtin_synced: true, builtin_pushed_at: "t" }), "已同步");
  assert.equal(utils.builtinLabel({ builtin_synced: false, builtin_pushed_at: "t" }), "待下发");
  assert.equal(utils.builtinTagType({ builtin_synced: false, builtin_pushed_at: null }), "info");
  assert.equal(utils.builtinTagType({ builtin_synced: true, builtin_pushed_at: "t" }), "success");
  assert.equal(utils.builtinTagType({ builtin_synced: false, builtin_pushed_at: "t" }), "warning");
});
