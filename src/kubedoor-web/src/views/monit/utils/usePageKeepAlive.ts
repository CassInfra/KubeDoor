import {
  type ComponentInternalInstance,
  type VNode,
  getCurrentInstance,
  onActivated,
  onDeactivated
} from "vue";

/** 遍历组件树里的所有组件实例(含表格展开行里的子表格) */
function walk(
  vnode: VNode | null | undefined,
  visit: (instance: ComponentInternalInstance) => void
) {
  if (!vnode) return;
  if (vnode.component) {
    visit(vnode.component);
    walk(vnode.component.subTree, visit);
    return;
  }
  if (vnode.suspense) {
    walk(vnode.suspense.activeBranch, visit);
    return;
  }
  if (Array.isArray(vnode.children)) {
    for (const child of vnode.children) walk(child as VNode, visit);
  }
}

type TableInstance = ComponentInternalInstance & { $ready?: boolean };

/**
 * 页面停用时让里面的 el-table 不响应尺寸变化。keep-alive 停用页面时会把 DOM 移出文档,
 * el-table 的 ResizeObserver 看到宽度变成 0 就重算列宽、改写每个单元格的样式(200 行的表要卡两三百毫秒,
 * 还会拖慢下一个页面的首次绘制),回来时宽度恢复又重算一遍。
 * Element Plus(2.14.9 table/src/table/style-helper)的尺寸回调在 table.$ready 为 false 时直接返回:
 * 停用时置为 false,回来后恢复,宽度和离开前一样就不会重算;离开期间窗口改过大小的,回来时照常重算。
 * 以后这个内部字段变了,也只是退回到每次都重算,不会出错。
 */
function freezeTables(
  root: ComponentInternalInstance | null,
  frozen: Set<TableInstance>
) {
  if (!root) return;
  walk(root.subTree, instance => {
    const table = instance as TableInstance;
    if (
      (instance.type as { name?: string }).name === "ElTable" &&
      table.$ready
    ) {
      table.$ready = false;
      frozen.add(table);
    }
  });
}

/**
 * 页面开了 keep-alive(路由 meta.keepAlive)时的离开 / 返回处理,在页面 setup 顶层调用一次。
 *
 * - onLeave:离开页面时调用(组件被缓存,不卸载,onBeforeUnmount 不会执行):
 *   停掉长连接、定时器,关掉弹窗
 * - onReturn:回到页面时调用:恢复连接,同步全局的集群 / 命名空间
 *
 * 第一次挂载时 Vue 也会调用 onActivated,这时页面的 onMounted 还在初始化,这里跳过,
 * 只有真正离开过再回来才调 onReturn,避免第一次进入页面时重复请求。
 * 页面没被缓存时(keep-alive 关掉、缓存被清掉)两个钩子都不会调用,onMounted / onBeforeUnmount 照常工作。
 * 另外会在离开时冻结页面里的 el-table、回来时解冻,见 freezeTables。
 */
export function usePageKeepAlive(handlers: {
  onLeave?: () => void;
  onReturn?: () => void;
}) {
  const instance = getCurrentInstance();
  const frozen = new Set<TableInstance>();
  let left = false;
  onDeactivated(() => {
    left = true;
    freezeTables(instance, frozen);
    handlers.onLeave?.();
  });
  onActivated(() => {
    for (const table of frozen) table.$ready = true;
    frozen.clear();
    if (!left) return;
    left = false;
    handlers.onReturn?.();
  });
}
