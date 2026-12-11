const { VITE_HIDE_HOME } = import.meta.env;
const Layout = () => import("@/layout/index.vue");
import { $t } from "@/plugins/i18n";

// 资源页开 keepAlive:离开时缓存页面(组件 defineOptions 的 name 要和路由 name 一致),回来不用重新加载;
// usePathKey:按 path 缓存,这些页面不读 query,带不同 query(如 ?ai_session=)进来也只缓存一份

export default {
  path: "/",
  redirect: "/monit/overview",
  component: Layout,
  meta: {
    icon: "ep:monitor",
    title: $t("menus.resourceMonit"),
    rank: 1
  },
  children: [
    {
      path: "/monit/overview",
      name: "K8sOverview",
      component: () => import("@/views/monit/overview/index.vue"),
      meta: {
        keepAlive: true,
        usePathKey: true,
        title: $t("menus.k8sOverview"),
        icon: "ep:odometer",
        showLink: VITE_HIDE_HOME === "true" ? false : true
      }
    },
    {
      path: "/monit/pod",
      name: "PodManager",
      component: () => import("@/views/monit/pod/index.vue"),
      meta: {
        keepAlive: true,
        usePathKey: true,
        title: "Pods",
        icon: "ep:box",
        showLink: VITE_HIDE_HOME === "true" ? false : true
      }
    },
    {
      path: "/monit/index",
      name: "Monit",
      component: () => import("@/views/monit/index.vue"),
      meta: {
        keepAlive: true,
        usePathKey: true,
        title: $t("menus.RealtimeResource"),
        icon: "ep:data-analysis",
        showLink: VITE_HIDE_HOME === "true" ? false : true
      }
    },
    {
      path: "/monit/configmap",
      name: "ConfigMapManager",
      component: () => import("@/views/monit/configmap/index.vue"),
      meta: {
        title: "ConfigMap",
        icon: "ep:document",
        showLink: VITE_HIDE_HOME === "true" ? false : true
      }
    },
    {
      path: "/monit/service",
      name: "ServiceManager",
      component: () => import("@/views/monit/service/index.vue"),
      meta: {
        keepAlive: true,
        usePathKey: true,
        title: "Service",
        icon: "ep:connection",
        showLink: VITE_HIDE_HOME === "true" ? false : true
      }
    },
    {
      path: "/monit/ingress",
      name: "IngressManager",
      component: () => import("@/views/monit/ingress/index.vue"),
      meta: {
        title: "Ingress",
        icon: "ep:guide",
        showLink: VITE_HIDE_HOME === "true" ? false : true
      }
    },
    {
      path: "/monit/statefulset",
      name: "StatefulSetManager",
      component: () => import("@/views/monit/stateful/index.vue"),
      meta: {
        keepAlive: true,
        usePathKey: true,
        title: "StatefulSet",
        icon: "ep:grid",
        showLink: VITE_HIDE_HOME === "true" ? false : true
      }
    },

    {
      path: "/monit/daemonset",
      name: "DaemonSetManager",
      component: () => import("@/views/monit/daemon/index.vue"),
      meta: {
        keepAlive: true,
        usePathKey: true,
        title: "DaemonSet",
        icon: "ep:collection",
        showLink: VITE_HIDE_HOME === "true" ? false : true
      }
    },
    {
      path: "/monit/coredns",
      name: "CoreDnsManager",
      component: () => import("@/views/monit/coredns/index.vue"),
      meta: {
        title: "CoreDNS",
        icon: "ep:compass",
        showLink: VITE_HIDE_HOME === "true" ? false : true
      }
    },
    {
      path: "/monit/nodemanager",
      name: "NodeManager",
      component: () => import("@/views/monit/nodemanager/index.vue"),
      meta: {
        title: "Nodes",
        icon: "ep:cpu",
        showLink: VITE_HIDE_HOME === "true" ? false : true
      }
    },
    {
      // ISTIO管理:全局 VirtualService 管理,放在「资源管理」最后
      path: "/istio",
      redirect: "/istio/level1-vs",
      meta: {
        icon: "ep:connection",
        title: $t("menus.istioManagement")
      },
      children: [
        {
          path: "/istio/level1-vs",
          name: "Level1VirtualService",
          component: () => import("@/views/istio/level1-vs/index.vue"),
          meta: {
            title: $t("menus.istioManagement"),
            // 切换组只改 ?group=,按 path 复用页面不重建;地址栏变化在页面里 watch 处理
            usePathKey: true
          }
        },
        {
          path: "/istio/level1-vs/detail/:id",
          name: "Level1VirtualServiceDetail",
          component: () => import("@/views/istio/level1-vs/detail.vue"),
          meta: {
            title: "VirtualService详情",
            showLink: false,
            activePath: "/istio/level1-vs"
          }
        }
      ]
    }
  ]
} satisfies RouteConfigsTable;
