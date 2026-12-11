<script setup lang="ts">
import { getTopMenu } from "@/router/utils";
import { useNav } from "@/layout/hooks/useNav";

withDefaults(
  defineProps<{
    collapse?: boolean;
    compact?: boolean;
  }>(),
  {
    collapse: false,
    compact: false
  }
);

const { title, getLogo } = useNav();
</script>

<template>
  <div
    class="sidebar-logo-container"
    :class="{ collapses: collapse, compact: compact }"
  >
    <transition name="sidebarLogoFade">
      <router-link
        v-if="collapse"
        key="collapse"
        :title="title"
        class="sidebar-logo-link"
        :to="getTopMenu()?.path ?? '/'"
      >
        <img :src="getLogo()" alt="logo" />
      </router-link>
      <router-link
        v-else
        key="expand"
        :title="title"
        class="sidebar-logo-link"
        :to="getTopMenu()?.path ?? '/'"
      >
        <img :src="getLogo()" alt="logo" />
        <span v-if="!compact" class="sidebar-title">{{ title }}</span>
      </router-link>
    </transition>
  </div>
</template>

<style lang="scss" scoped>
.sidebar-logo-container {
  /*
   * 和顶栏同高(44px)：深色侧边栏主题下 logo 区是单独的色块，底边要和顶栏对齐。
   * logo(52px)比这一块高，下边缘伸进菜单第一项上方的空白里：用 clip-path 代替 overflow: hidden
   * (只裁左、上、右，放开下边)，z-index 让 logo 盖在菜单上面
   */
  position: relative;
  z-index: 1;
  width: 100%;
  height: 44px;
  clip-path: inset(0 0 -10px);

  .sidebar-logo-link {
    display: flex;
    flex-wrap: nowrap;
    align-items: center;
    height: 100%;
    padding-left: 10px;

    img {
      display: inline-block;
      align-self: flex-start;
      height: 52px;
      margin-top: 1px;

      /* 伸出去的那截点击穿透到下面的菜单；logo 区内的点击由外层链接接收 */
      pointer-events: none;
    }

    .sidebar-title {
      display: inline-block;
      height: 32px;
      margin: 2px 0 0 12px;
      overflow: hidden;
      font-size: 18px;
      font-weight: 600;
      line-height: 32px;
      color: var(--pure-theme-sub-menu-active-text);
      text-overflow: clip;
      white-space: nowrap;
    }
  }

  /* 窄菜单只保留 Logo；折叠后菜单只有 54px 宽，Logo 同样居中 */
  &.compact .sidebar-logo-link,
  &.collapses .sidebar-logo-link {
    justify-content: center;
    padding-left: 0;
  }
}
</style>
