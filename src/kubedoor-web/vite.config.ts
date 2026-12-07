import { getPluginsList } from "./build/plugins";
import { include, exclude } from "./build/optimize";
import { type UserConfigExport, type ConfigEnv, loadEnv } from "vite";
import {
  root,
  alias,
  wrapperEnv,
  pathResolve,
  __APP_INFO__
} from "./build/utils";

export default ({ mode }: ConfigEnv): UserConfigExport => {
  const { VITE_CDN, VITE_PORT, VITE_COMPRESSION, VITE_PUBLIC_PATH } =
    wrapperEnv(loadEnv(mode, root));
  return {
    base: VITE_PUBLIC_PATH,
    root,
    resolve: {
      alias
    },
    // 服务端渲染
    server: {
      // 端口号
      port: VITE_PORT,
      host: "0.0.0.0",
      // 本地跨域代理 https://cn.vitejs.dev/config/server-options.html#server-proxy
      // 指向一套已部署的 KubeDoor Web（由它的 Nginx 再转发给 master / ai），请改成自己的地址，
      // 例如先执行 kubectl -n kubedoor port-forward svc/kubedoor-web 8080:80
      proxy: {
        "/setup-api": {
          target: "http://127.0.0.1:8080",
          // 安装接口核对 Origin 与 Host，同源开发代理保留浏览器 Host。
          changeOrigin: false
        },
        "/setup-status.json": {
          target: "http://127.0.0.1:8080",
          changeOrigin: true
        },
        "/api": {
          target: "http://127.0.0.1:8080",
          changeOrigin: true
        },
        "/ws": {
          target: "ws://127.0.0.1:8080",
          changeOrigin: true,
          ws: true
        }
      },
      // 预热文件以提前转换和缓存结果，降低启动期间的初始页面加载时长并防止转换瀑布
      warmup: {
        clientFiles: ["./index.html", "./src/{views,components}/*"]
      }
    },
    plugins: getPluginsList(VITE_CDN, VITE_COMPRESSION),
    // https://cn.vitejs.dev/config/dep-optimization-options.html#dep-optimization-options
    optimizeDeps: {
      include,
      exclude
    },
    build: {
      // https://cn.vitejs.dev/guide/build.html#browser-compatibility
      // es2020:对象展开、async/await、可选链等保持原生写法,不再降级转译(产物更小、执行更快)
      target: "es2020",
      sourcemap: false,
      // 消除打包大小超过500kb警告
      chunkSizeWarningLimit: 4000,
      // Vite 8 起打包器是 Rolldown,配置项名从 rollupOptions 改成 rolldownOptions
      rolldownOptions: {
        input: {
          index: pathResolve("./index.html", import.meta.url)
        },
        // 静态资源分类打包
        output: {
          chunkFileNames: "static/js/[name]-[hash].js",
          entryFileNames: "static/js/[name]-[hash].js",
          assetFileNames: "static/[ext]/[name]-[hash].[ext]"
        }
      }
    },
    // Web Worker(Monaco 编辑器的 worker,见 utils/monaco.ts)单独打包,默认输出到 assets/;
    // 和其他 js 一样放 static/js,文件名带 hash,nginx 按 /static/ 长期缓存
    worker: {
      rolldownOptions: {
        output: {
          entryFileNames: "static/js/[name]-[hash].js",
          chunkFileNames: "static/js/[name]-[hash].js",
          assetFileNames: "static/[ext]/[name]-[hash].[ext]"
        }
      }
    },
    define: {
      __INTLIFY_PROD_DEVTOOLS__: false,
      __APP_INFO__: JSON.stringify(__APP_INFO__)
    }
  };
};
