import type { iconType } from "./types";
import { h, defineComponent, type Component } from "vue";
import { IconifyIconOnline, IconifyIconOffline, FontIcon } from "../index";

/**
 * 支持 `iconfont`、自定义 `svg` 以及 `iconify` 中所有的图标
 * @see 点击查看文档图标篇 {@link https://pure-admin.github.io/pure-admin-doc/pages/icon/}
 * @param icon 必传 图标
 * @param attrs 可选 iconType 属性
 * @returns Component
 */
// 不带 attrs 时按图标缓存生成的组件:模板里每次渲染都调 useRenderIcon,
// 返回新组件的话 Vue 会把图标整个卸载再重建(侧边栏一重渲染,所有菜单图标都要重建)
const stringIcons = new Map<string, Component>();
const objectIcons = new WeakMap<object, Component>();

export function useRenderIcon(icon: any, attrs?: iconType): Component {
  if (attrs) return createRenderIcon(icon, attrs);
  if (typeof icon === "string") {
    let component = stringIcons.get(icon);
    if (!component) {
      component = createRenderIcon(icon);
      stringIcons.set(icon, component);
    }
    return component;
  }
  if (icon && typeof icon === "object") {
    let component = objectIcons.get(icon);
    if (!component) {
      component = createRenderIcon(icon);
      objectIcons.set(icon, component);
    }
    return component;
  }
  return createRenderIcon(icon);
}

function createRenderIcon(icon: any, attrs?: iconType): Component {
  // iconfont
  const ifReg = /^IF-/;
  // typeof icon === "function" 属于SVG
  if (ifReg.test(icon)) {
    // iconfont
    const name = icon.split(ifReg)[1];
    const iconName = name.slice(
      0,
      name.indexOf(" ") == -1 ? name.length : name.indexOf(" ")
    );
    const iconType = name.slice(name.indexOf(" ") + 1, name.length);
    return defineComponent({
      name: "FontIcon",
      render() {
        return h(FontIcon, {
          icon: iconName,
          iconType,
          ...attrs
        });
      }
    });
  } else if (typeof icon === "function" || typeof icon?.render === "function") {
    // svg
    return attrs ? h(icon, { ...attrs }) : icon;
  } else if (typeof icon === "object") {
    return defineComponent({
      name: "OfflineIcon",
      render() {
        return h(IconifyIconOffline, {
          icon: icon,
          ...attrs
        });
      }
    });
  } else {
    // 通过是否存在 : 符号来判断是在线还是本地图标，存在即是在线图标，反之
    return defineComponent({
      name: "Icon",
      render() {
        const IconifyIcon =
          icon && icon.includes(":") ? IconifyIconOnline : IconifyIconOffline;
        return h(IconifyIcon, {
          icon: icon,
          ...attrs
        });
      }
    });
  }
}
