// 本地(离线)图标。路由菜单和页面里写成 "ep:xxx" 这类字符串的图标,在这里注册后就不再请求公网的
// Iconify 接口(内网环境请求不通时图标空白,还会重试最多 5 秒)。iconifyIconOnline.ts 引用了本文件,
// main.ts 全局注册图标组件时就会加载。
// 新用到一个 "前缀:名字" 图标时在这里补上:ep / ri 从 @iconify-icons 包引入,mdi 写在 mdiIcons.ts。
import { addIcon } from "@iconify/vue/dist/offline";
import { mdiIcons } from "./mdiIcons";

import EpBell from "@iconify-icons/ep/bell";
import EpBox from "@iconify-icons/ep/box";
import EpCalendar from "@iconify-icons/ep/calendar";
import EpCollection from "@iconify-icons/ep/collection";
import EpCompass from "@iconify-icons/ep/compass";
import EpConnection from "@iconify-icons/ep/connection";
import EpCpu from "@iconify-icons/ep/cpu";
import EpDataAnalysis from "@iconify-icons/ep/data-analysis";
import EpDataLine from "@iconify-icons/ep/data-line";
import EpDocument from "@iconify-icons/ep/document";
import EpGrid from "@iconify-icons/ep/grid";
import EpGuide from "@iconify-icons/ep/guide";
import EpHistogram from "@iconify-icons/ep/histogram";
import EpHomeFilled from "@iconify-icons/ep/home-filled";
import EpInfoFilled from "@iconify-icons/ep/info-filled";
import EpList from "@iconify-icons/ep/list";
import EpLollipop from "@iconify-icons/ep/lollipop";
import EpMagicStick from "@iconify-icons/ep/magic-stick";
import EpMonitor from "@iconify-icons/ep/monitor";
import EpMuteNotification from "@iconify-icons/ep/mute-notification";
import EpOdometer from "@iconify-icons/ep/odometer";
import EpPieChart from "@iconify-icons/ep/pie-chart";
import EpPlace from "@iconify-icons/ep/place";
import EpScaleToOriginal from "@iconify-icons/ep/scale-to-original";
import EpSetUp from "@iconify-icons/ep/set-up";
import EpSetting from "@iconify-icons/ep/setting";
import EpVideoCameraFilled from "@iconify-icons/ep/video-camera-filled";
import RiInformationLine from "@iconify-icons/ri/information-line";
import RiSearchLine from "@iconify-icons/ri/search-line";

/** 已注册的离线图标名,IconifyIconOnline 遇到这些名字时改用离线渲染 */
export const offlineIconNames = new Set<string>();

function register(name: string, data: Parameters<typeof addIcon>[1]) {
  addIcon(name, data);
  offlineIconNames.add(name);
}

register("ep:bell", EpBell);
register("ep:box", EpBox);
register("ep:calendar", EpCalendar);
register("ep:collection", EpCollection);
register("ep:compass", EpCompass);
register("ep:connection", EpConnection);
register("ep:cpu", EpCpu);
register("ep:data-analysis", EpDataAnalysis);
register("ep:data-line", EpDataLine);
register("ep:document", EpDocument);
register("ep:grid", EpGrid);
register("ep:guide", EpGuide);
register("ep:histogram", EpHistogram);
register("ep:home-filled", EpHomeFilled);
register("ep:info-filled", EpInfoFilled);
register("ep:list", EpList);
register("ep:lollipop", EpLollipop);
register("ep:magic-stick", EpMagicStick);
register("ep:monitor", EpMonitor);
register("ep:mute-notification", EpMuteNotification);
register("ep:odometer", EpOdometer);
register("ep:pie-chart", EpPieChart);
register("ep:place", EpPlace);
register("ep:scale-to-original", EpScaleToOriginal);
register("ep:set-up", EpSetUp);
register("ep:setting", EpSetting);
register("ep:video-camera-filled", EpVideoCameraFilled);
register("ri:information-line", RiInformationLine);
register("ri:search-line", RiSearchLine);
for (const [name, data] of Object.entries(mdiIcons)) register(name, data);
