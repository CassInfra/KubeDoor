<script setup lang="ts">
import path from "path";
import { useRoute } from "vue-router";
import { useI18n } from "vue-i18n";
import { emitter } from "@/utils/mitt";
import { useNav } from "@/layout/hooks/useNav";
import { responsiveStorageNameSpace } from "@/config";
import { transformI18n } from "@/plugins/i18n";
import { storageLocal, isAllEmpty } from "@pureadmin/utils";
import { findRouteByPath, getParentPaths } from "@/router/utils";
import { usePermissionStoreHook } from "@/store/modules/permission";
import { useSidebarWidth } from "@/layout/hooks/useSidebarWidth";
import {
  ref,
  computed,
  watch,
  nextTick,
  onMounted,
  onBeforeUnmount
} from "vue";
import LaySidebarLogo from "../lay-sidebar/components/SidebarLogo.vue";
import LaySidebarItem from "../lay-sidebar/components/SidebarItem.vue";
import LaySidebarLeftCollapse from "../lay-sidebar/components/SidebarLeftCollapse.vue";
import LaySidebarCenterCollapse from "../lay-sidebar/components/SidebarCenterCollapse.vue";

const route = useRoute();
const { t } = useI18n();
const isShow = ref(false);
const showLogo = ref(
  storageLocal().getItem<StorageConfigs>(
    `${responsiveStorageNameSpace()}configure`
  )?.showLogo ?? true
);

const {
  device,
  pureApp,
  isCollapse,
  tooltipEffect,
  menuSelect,
  toggleSideBar
} = useNav();

const {
  width: sidebarWidth,
  isResizing,
  setWidth: setSidebarWidth,
  resetWidth: resetSidebarWidth
} = useSidebarWidth();

/** 窄菜单下只保留 Logo，避免标题被裁切 */
const isNarrow = computed(() => sidebarWidth.value < 160);

const menuRef = ref<{
  open: (index: string) => void;
  $el?: HTMLElement;
} | null>(null);

const subMenuData = ref([]);

const menuData = computed(() => {
  return pureApp.layout === "mix" && device.value !== "mobile"
    ? subMenuData.value
    : usePermissionStoreHook().wholeMenus;
});

const loading = computed(() =>
  pureApp.layout === "mix" ? false : menuData.value.length === 0 ? true : false
);

const defaultActive = computed(() =>
  !isAllEmpty(route.meta?.activePath) ? route.meta.activePath : route.path
);

function findMenuByTitle(title: string) {
  return menuData.value.find(item => transformI18n(item.meta?.title) === title);
}

/** 当前路由所在的顶级菜单 */
function findActiveTopMenu() {
  const activePath = defaultActive.value;
  return menuData.value.find(item => {
    const basePath = item.path ?? "";
    return (item.children ?? []).some(child => {
      const childPath = path.posix.resolve(basePath, child.path ?? "");
      return activePath === childPath || activePath.startsWith(`${childPath}/`);
    });
  });
}

/** 默认展开当前路由的父菜单；没有命中时回退到「资源管理」 */
async function openDefaultMenu() {
  if (isCollapse.value) return;
  const target =
    findActiveTopMenu() ?? findMenuByTitle(t("menus.resourceMonit"));
  if (!target?.path) return;
  await nextTick();
  if (!menuRef.value || isCollapse.value) return;
  // 当前路由的父菜单已由 Element Plus 自动展开时不再强行切换，
  // 避免把用户正在访问的页面菜单收起。
  if (menuRef.value.$el?.querySelector(".el-sub-menu.is-opened")) return;
  try {
    menuRef.value.open(path.posix.resolve(target.path, target.path));
  } catch {
    // 只有一个子页面的菜单(如 ISTIO管理)渲染成普通菜单项,没有子菜单可展开,
    // Element Plus 的 open 找不到子菜单会抛错,忽略即可
  }
}

function getSubMenuData() {
  const routePath = defaultActive.value;
  subMenuData.value = [];
  // path的上级路由组成的数组
  const parentPathArr = getParentPaths(
    routePath,
    usePermissionStoreHook().wholeMenus
  );
  // 当前路由的父级路由信息
  const parenetRoute = findRouteByPath(
    parentPathArr[0] || routePath,
    usePermissionStoreHook().wholeMenus
  );
  if (!parenetRoute?.children) return;
  subMenuData.value = parenetRoute?.children;
}

let stopResize: (() => void) | undefined;

function startResize(event: PointerEvent) {
  event.preventDefault();
  const startX = event.clientX;
  const startWidth = sidebarWidth.value;
  isResizing.value = true;

  // 拖动中每帧最多改一次宽度、不写本地存储(每改一次主内容区都要重排);松手时再保存
  let frame = 0;
  let nextWidth = startWidth;
  const onMove = (moveEvent: PointerEvent) => {
    nextWidth = startWidth + moveEvent.clientX - startX;
    if (frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      setSidebarWidth(nextWidth, false);
    });
  };

  const stop = () => {
    if (frame) {
      cancelAnimationFrame(frame);
      frame = 0;
    }
    setSidebarWidth(nextWidth);
    isResizing.value = false;
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", stop);
    window.removeEventListener("pointercancel", stop);
    window.removeEventListener("blur", stop);
    document.body.style.cursor = "";
    document.body.style.userSelect = "";
    stopResize = undefined;
  };

  stopResize = stop;
  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", stop);
  window.addEventListener("pointercancel", stop);
  window.addEventListener("blur", stop);
  document.body.style.cursor = "col-resize";
  document.body.style.userSelect = "none";
}

watch(
  () => [route.path, usePermissionStoreHook().wholeMenus],
  () => {
    if (route.path.includes("/redirect")) return;
    getSubMenuData();
    menuSelect(route.path);
  }
);

watch([menuData, isCollapse], () => {
  openDefaultMenu();
});

onMounted(() => {
  getSubMenuData();
  openDefaultMenu();

  emitter.on("logoChange", key => {
    showLogo.value = key;
  });
});

onBeforeUnmount(() => {
  // 解绑`logoChange`公共事件，防止多次触发
  emitter.off("logoChange");
  stopResize?.();
});
</script>

<template>
  <div
    v-loading="loading"
    :class="['sidebar-container', showLogo ? 'has-logo' : 'no-logo']"
    @mouseenter.prevent="isShow = true"
    @mouseleave.prevent="isShow = false"
  >
    <LaySidebarLogo
      v-if="showLogo"
      :collapse="isCollapse"
      :compact="isNarrow && device !== 'mobile'"
    />
    <el-scrollbar
      wrap-class="scrollbar-wrapper"
      :class="[device === 'mobile' ? 'mobile' : 'pc']"
    >
      <el-menu
        ref="menuRef"
        unique-opened
        mode="vertical"
        popper-class="pure-scrollbar"
        class="outer-most select-none"
        :collapse="isCollapse"
        :collapse-transition="false"
        :popper-effect="tooltipEffect"
        :default-active="defaultActive"
      >
        <LaySidebarItem
          v-for="routes in menuData"
          :key="routes.path"
          :item="routes"
          :base-path="routes.path"
          class="outer-most select-none"
        />
      </el-menu>
    </el-scrollbar>
    <LaySidebarCenterCollapse
      v-if="device !== 'mobile' && (isShow || isCollapse)"
      :is-active="pureApp.sidebar.opened"
      @toggleClick="toggleSideBar"
    />
    <LaySidebarLeftCollapse
      v-if="device !== 'mobile'"
      :is-active="pureApp.sidebar.opened"
      @toggleClick="toggleSideBar"
    />
    <div
      v-if="device !== 'mobile' && !isCollapse"
      class="sidebar-resizer"
      :title="t('buttons.pureResizeSidebar')"
      @pointerdown="startResize"
      @dblclick="resetSidebarWidth"
    />
  </div>
</template>

<style scoped>
:deep(.el-loading-mask) {
  opacity: 0.45;
}
</style>
