import { cdn } from "./cdn";
import vue from "@vitejs/plugin-vue";
import { pathResolve } from "./utils";
import { viteBuildInfo } from "./info";
import svgLoader from "vite-svg-loader";
import type { Plugin, PluginOption } from "vite";
import checker from "vite-plugin-checker";
import vueJsx from "@vitejs/plugin-vue-jsx";
import Inspector from "vite-plugin-vue-inspector";
import { configCompressPlugin } from "./compress";
import removeNoMatch from "vite-plugin-router-warn";
import { visualizer } from "rollup-plugin-visualizer";
import removeConsole from "vite-plugin-remove-console";
import VueI18nPlugin from "@intlify/unplugin-vue-i18n/vite";
import { vitePluginFakeServer } from "vite-plugin-fake-server";

/**
 * 只让插件处理项目源码:vite-plugin-remove-console 没有限定文件的选项,会用 AST 改写逐个处理
 * node_modules 里的模块(Monaco 这种几 MB 的文件也不例外),Vite 8 下占了整个构建一半的时间
 */
function srcOnly(option: PluginOption): PluginOption {
  const plugin = option as Plugin;
  const hook = plugin?.transform;
  if (!hook) return option;
  const handler = typeof hook === "function" ? hook : hook.handler;
  // Vite 的模块 id 统一是正斜杠(Windows 上是 E:/... 这种形式)
  const isSource = (id: string) =>
    !id.includes("/node_modules/") && id.includes("/src/");
  plugin.transform = function (code, id, ...rest) {
    // 绝大多数源码文件里没有 console,不用做 AST 改写
    if (!isSource(id) || !code.includes("console.")) return null;
    return handler.call(this, code, id, ...rest);
  };
  return plugin;
}

export function getPluginsList(
  VITE_CDN: boolean,
  VITE_COMPRESSION: ViteCompression
): PluginOption[] {
  const lifecycle = process.env.npm_lifecycle_event;
  return [
    vue(),
    // jsx、tsx语法支持
    vueJsx(),
    VueI18nPlugin({
      jitCompilation: false,
      include: [pathResolve("../locales/**")]
    }),
    checker({
      typescript: true,
      vueTsc: false,
      eslint: {
        lintCommand: `eslint ${pathResolve("../{src,mock,build}/**/*.{vue,js,ts,tsx}")}`,
        useFlatConfig: true
      },
      terminal: false,
      enableBuild: false
    }),
    // 按下Command(⌘)+Shift(⇧)，然后点击页面元素会自动打开本地IDE并跳转到对应的代码位置
    Inspector(),
    viteBuildInfo(),
    /**
     * 开发环境下移除非必要的vue-router动态路由警告No match found for location with path
     * 非必要具体看 https://github.com/vuejs/router/issues/521 和 https://github.com/vuejs/router/issues/359
     * vite-plugin-router-warn只在开发环境下启用，只处理vue-router文件并且只在服务启动或重启时运行一次，性能消耗可忽略不计
     */
    removeNoMatch(),
    // mock 只在开发环境用;生产包不注入(enableProd 会把 xhook 拦截层打进主包,所有 XHR / fetch 都要多包一层)
    vitePluginFakeServer({
      logger: false,
      include: "mock",
      infixName: false,
      enableProd: false
    }),
    // svg组件化支持
    svgLoader(),
    VITE_CDN ? cdn : null,
    configCompressPlugin(VITE_COMPRESSION),
    // 线上环境删除console
    srcOnly(removeConsole({ external: ["src/assets/iconfont/iconfont.js"] })),
    // 打包分析
    lifecycle === "report"
      ? visualizer({ open: true, brotliSize: true, filename: "report.html" })
      : (null as any)
  ];
}
