import { onBeforeUnmount, ref } from "vue";
import { ElMessage } from "element-plus";
import { loadMonaco, type MonacoApi } from "@/utils/monaco";

/**
 * 页面弹窗里的 Monaco 编辑器按需加载,每个编辑器在 setup 顶层各调用一次。
 *
 * load() 等 Monaco 下载完成后返回它;下面几种情况返回 null,调用方不要再创建编辑器:
 * - 等待期间又调用了一次 load()(连点两次、关了又开):只有最后一次调用拿得到
 * - 页面已卸载
 * - 下载失败(已弹出提示)
 *
 * 弹窗是否还开着、编辑器容器是不是原来那个,由调用方拿到之后自己判断。
 * loading 在等待期间为 true,给编辑器容器的 v-loading 用。
 */
export function useMonacoLoader() {
  const loading = ref(false);
  let seq = 0;

  // 页面卸载后,还在等待的那次一律作废
  onBeforeUnmount(() => {
    seq++;
  });

  async function load(): Promise<MonacoApi | null> {
    const current = ++seq;
    loading.value = true;
    try {
      const monaco = await loadMonaco();
      return current === seq ? monaco : null;
    } catch (error) {
      if (current === seq) {
        console.error("Monaco 编辑器加载失败:", error);
        ElMessage.error("编辑器加载失败,请检查网络后重试");
      }
      return null;
    } finally {
      if (current === seq) loading.value = false;
    }
  }

  return { loading, load };
}
