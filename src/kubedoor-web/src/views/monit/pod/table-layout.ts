/**
 * Pod 页虚拟表格(el-table-v2)的列宽,按 el-table 的 width / min-width 规则分配:
 * - 写了 width 的列宽度固定;只写了 minWidth 的列,表格比各列加起来宽时分多出来的宽度,
 *   默认按 minWidth 的比例(写了 grow 就按 grow 的比例),除不尽的像素都给第一列
 *   (同 el-table 的 updateColumnsWidth)
 * - 各列加起来比表格宽时都按最小宽度排,表格横向滚动(overflow 为 true)
 *
 * 纯函数,单测见 tests/pod-table.test.cjs(单文件编译,这里不能 import 其他模块)
 */

export interface PodColumnSpec {
  key: string;
  /** 固定宽度 */
  width?: number;
  /** 最小宽度,参与分配多出来的宽度 */
  minWidth?: number;
  /** 分多出来的宽度时的比例;不写时按 minWidth */
  grow?: number;
}

export interface PodColumnLayout {
  /** 每列的实际宽度 */
  widths: Record<string, number>;
  /** 各列加起来比表格宽:要横向滚动 */
  overflow: boolean;
}

const baseWidth = (spec: PodColumnSpec) => spec.width ?? spec.minWidth ?? 80;
const growOf = (spec: PodColumnSpec) => spec.grow ?? baseWidth(spec);

export function layoutColumns(
  specs: PodColumnSpec[],
  available: number
): PodColumnLayout {
  const widths: Record<string, number> = {};
  let total = 0;
  for (const spec of specs) {
    widths[spec.key] = baseWidth(spec);
    total += widths[spec.key];
  }
  const room = Math.floor(available);
  const flexible = specs.filter(spec => spec.width === undefined);
  const extra = room - total;
  if (extra > 0 && flexible.length) {
    const growTotal = flexible.reduce((sum, spec) => sum + growOf(spec), 0);
    let rest = extra;
    for (const spec of flexible.slice(1)) {
      const add = Math.floor((growOf(spec) * extra) / growTotal);
      widths[spec.key] += add;
      rest -= add;
    }
    widths[flexible[0].key] += rest;
  }
  return { widths, overflow: total > room };
}
