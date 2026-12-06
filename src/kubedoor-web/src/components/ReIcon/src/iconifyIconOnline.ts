import { h, defineComponent } from "vue";
import { Icon as IconifyIcon } from "@iconify/vue";
import { Icon as OfflineIcon } from "@iconify/vue/dist/offline";
import { offlineIconNames } from "./offlineIcon";

// Iconify Icon在Vue里在线使用（用于外网环境）
// 已在 offlineIcon.ts 注册的图标改用离线渲染,不请求公网的 Iconify 接口;没注册的才在线获取
export default defineComponent({
  name: "IconifyIconOnline",
  components: { IconifyIcon },
  props: {
    icon: {
      type: String,
      default: ""
    }
  },
  render() {
    const attrs = this.$attrs;
    const Icon = offlineIconNames.has(this.icon) ? OfflineIcon : IconifyIcon;
    return h(
      Icon,
      {
        icon: `${this.icon}`,
        style: attrs?.style
          ? Object.assign(attrs.style, { outline: "none" })
          : { outline: "none" },
        ...attrs
      },
      {
        default: () => []
      }
    );
  }
});
