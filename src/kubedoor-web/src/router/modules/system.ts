const { VITE_HIDE_HOME } = import.meta.env;
import { $t } from "@/plugins/i18n";

// 系统管理:Agent 管理、用户与权限、人员和AI权限与审批、MCP权限与审批、LDAP、通用配置、镜像管理、采集任务配置、AI助手、获取代码接口、获取运行配置接口、消息通知、事件告警规则、AI 用量看板、操作审计,只对管理员开放(后端 /api/admin/* 同样只认管理员)
export default {
  path: "/system",
  redirect: "/system/users",
  meta: {
    icon: "ep:setting",
    title: "系统管理",
    rank: 65,
    roles: ["admin"]
  },
  children: [
    {
      // Agent 管理:维护集群、安装 Agent(原一级菜单,按产品要求移到系统管理第一个)
      path: "/workbench/index",
      name: "workbench",
      component: () => import("@/views/workbench/index.vue"),
      meta: {
        title: $t("menus.resourceWorkbench"),
        roles: ["admin"],
        showLink: VITE_HIDE_HOME === "true" ? false : true
      }
    },
    {
      path: "/system/users",
      name: "SystemUsers",
      component: () => import("@/views/system/users/index.vue"),
      meta: {
        title: "用户与权限",
        roles: ["admin"]
      }
    },
    {
      path: "/system/permissions",
      name: "SystemPermissions",
      component: () => import("@/views/system/permissions/index.vue"),
      meta: {
        title: "人员和AI权限与审批",
        roles: ["admin"]
      }
    },
    {
      // 外部 MCP（Claude Desktop、Cursor 等）的工具类别、审批和 Skill 权限，和「人员和AI权限与审批」相互独立
      path: "/system/mcp-permissions",
      name: "SystemMcpPermissions",
      component: () => import("@/views/system/mcp-permissions/index.vue"),
      meta: {
        title: "MCP权限与审批",
        roles: ["admin"]
      }
    },
    {
      path: "/system/ldap",
      name: "SystemLdap",
      component: () => import("@/views/system/ldap/index.vue"),
      meta: {
        title: "LDAP 设置",
        roles: ["admin"]
      }
    },
    {
      // 时序库、访问地址、对象存储、Agent 安装镜像、数据保留、登录与安全等运行配置(存数据库,保存后马上生效)
      path: "/system/general-settings",
      name: "SystemGeneralSettings",
      component: () => import("@/views/system/general-settings/index.vue"),
      meta: {
        title: "通用配置",
        roles: ["admin"]
      }
    },
    {
      path: "/system/image-settings",
      name: "SystemImageSettings",
      component: () => import("@/views/system/image-settings/index.vue"),
      meta: {
        title: "镜像管理",
        roles: ["admin"]
      }
    },
    {
      // vmagent 额外抓取任务：公共任务 + 每个集群独有的任务，保存后手动下发到 kubedoor/vmagent-jobs
      path: "/system/vmagent-jobs",
      name: "SystemVmagentJobs",
      component: () => import("@/views/system/vmagent-jobs/index.vue"),
      meta: {
        title: "采集任务配置",
        roles: ["admin"]
      }
    },
    {
      // AI 助手：机器人与模型、AI 公网分享、链路追踪、历史日志、腾讯云凭证（各是一个页签）
      path: "/system/ai-assistant",
      name: "SystemAIAssistant",
      component: () => import("@/views/system/ai-assistant/index.vue"),
      meta: {
        title: "AI助手",
        roles: ["admin"],
        // 切页签只改 ?tab=,按 path 复用页面不重建(不丢其他页签里没保存的修改);地址栏变化在页面里 watch 处理
        usePathKey: true
      }
    },
    {
      // 旧地址兼容：这些页面现在都是 AI 助手页的页签
      path: "/system/wecom-ai",
      redirect: "/system/ai-assistant?tab=bots",
      meta: { title: "AI助手", showLink: false }
    },
    {
      path: "/system/ai-public-share",
      redirect: "/system/ai-assistant?tab=public-share",
      meta: { title: "AI助手", showLink: false }
    },
    {
      path: "/system/tracing",
      redirect: "/system/ai-assistant?tab=tracing",
      meta: { title: "AI助手", showLink: false }
    },
    {
      path: "/system/log-sources",
      redirect: "/system/ai-assistant?tab=logs",
      meta: { title: "AI助手", showLink: false }
    },
    {
      // K8S 事件告警、运维操作通知、指标告警、管控表通知发到哪个 IM 群(全局 + 按集群)
      path: "/system/notification",
      name: "SystemNotification",
      component: () => import("@/views/system/notification/index.vue"),
      meta: {
        title: "消息通知",
        roles: ["admin"]
      }
    },
    {
      // K8S 事件告警规则(界面配置 / JSON),存数据库,保存后马上生效
      path: "/system/event-alert-rules",
      name: "SystemEventAlertRules",
      component: () => import("@/views/system/event-alert-rules/index.vue"),
      meta: {
        title: "事件告警规则",
        roles: ["admin"]
      }
    },
    {
      path: "/system/ai-usage",
      name: "SystemAIUsage",
      component: () => import("@/views/system/ai-usage/index.vue"),
      meta: {
        title: "AI 用量看板📊",
        // Grafana 看板(KubeDoor-AI),管理员本来就能看到全部集群
        roles: ["admin"]
      }
    },
    {
      path: "/system/audit",
      name: "SystemAudit",
      component: () => import("@/views/system/audit/index.vue"),
      meta: {
        title: "操作审计",
        roles: ["admin"]
      }
    }
  ]
} satisfies RouteConfigsTable;
