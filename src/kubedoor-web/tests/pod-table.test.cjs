const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const { test } = require("node:test");

const { transformSync } = Module.createRequire(require.resolve("vite/package.json"))("esbuild");

function compileTs(file) {
  const sourcePath = path.resolve(__dirname, "../src/views/monit/pod", file);
  const output = transformSync(fs.readFileSync(sourcePath, "utf8"), {
    loader: "ts",
    target: "es2020",
    format: "cjs"
  });
  const loaded = new Module(sourcePath, module);
  loaded.paths = Module._nodeModulePaths(path.dirname(sourcePath));
  loaded._compile(output.code, sourcePath);
  return loaded.exports;
}
const { layoutColumns } = compileTs("table-layout.ts");

const SPECS = [
  { key: "selection", width: 48 },
  { key: "namespace", minWidth: 100 },
  { key: "name", minWidth: 200 },
  { key: "status", width: 100 },
  { key: "operation", minWidth: 180 }
];
const sum = widths => Object.values(widths).reduce((a, b) => a + b, 0);

test("表格比各列宽:只有 minWidth 的列按比例分多出来的宽度,正好铺满", () => {
  const { widths, overflow } = layoutColumns(SPECS, 1000);
  assert.equal(overflow, false);
  assert.equal(sum(widths), 1000);
  // 固定宽度的列不变
  assert.equal(widths.selection, 48);
  assert.equal(widths.status, 100);
  // 多出 372:name 分 floor(200 * 372 / 480) = 155,operation 分 floor(180 * 372 / 480) = 139,余下的给第一列
  assert.equal(widths.name, 355);
  assert.equal(widths.operation, 319);
  assert.equal(widths.namespace, 100 + 372 - 155 - 139);
});

test("表格比各列窄:都按最小宽度,要横向滚动", () => {
  const { widths, overflow } = layoutColumns(SPECS, 500);
  assert.equal(overflow, true);
  assert.deepEqual(widths, { selection: 48, namespace: 100, name: 200, status: 100, operation: 180 });
});

test("宽度正好相等时不滚动、不分配;小数宽度向下取整", () => {
  assert.equal(layoutColumns(SPECS, 628).overflow, false);
  assert.equal(sum(layoutColumns(SPECS, 628).widths), 628);
  const { widths, overflow } = layoutColumns(SPECS, 700.9);
  assert.equal(overflow, false);
  assert.equal(sum(widths), 700);
});

test("没有可伸缩的列时宽度不变;两样都没写的列按 80", () => {
  const fixed = [{ key: "a", width: 50 }, { key: "b", width: 60 }];
  assert.deepEqual(layoutColumns(fixed, 1000), { widths: { a: 50, b: 60 }, overflow: false });
  assert.deepEqual(layoutColumns([{ key: "x" }], 50), { widths: { x: 80 }, overflow: true });
  assert.deepEqual(layoutColumns([{ key: "x" }], 100).widths, { x: 100 });
});

test("写了 grow 时按 grow 的比例分", () => {
  const specs = [
    { key: "ns", minWidth: 100, grow: 1 },
    { key: "name", minWidth: 180, grow: 3 },
    { key: "ip", minWidth: 100, grow: 1 },
    { key: "op", width: 184 }
  ];
  const { widths, overflow } = layoutColumns(specs, 864);
  assert.equal(overflow, false);
  // 多出 300:name 分 floor(3 * 300 / 5) = 180,ip 分 60,ns 拿剩下的 60
  assert.deepEqual(widths, { ns: 160, name: 360, ip: 160, op: 184 });
});
