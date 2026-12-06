<script lang="ts" setup>
import { h, onBeforeUnmount, ref, useSlots } from "vue";
import { type TippyOptions, useTippy } from "vue-tippy";

defineOptions({
  name: "ReText"
});

const props = defineProps({
  // 行数
  lineClamp: {
    type: [String, Number]
  },
  tippyProps: {
    type: Object as PropType<TippyOptions>,
    default: () => ({})
  }
});

const $slots = useSlots();

const textRef = ref();
const tippyFunc = ref();

const isTextEllipsis = (el: HTMLElement) => {
  if (!props.lineClamp) {
    // 单行省略判断
    return el.scrollWidth > el.clientWidth;
  } else {
    // 多行省略判断
    return el.scrollHeight > el.clientHeight;
  }
};

const getTippyProps = () => ({
  content: h($slots.content || $slots.default),
  ...props.tippyProps
});

// 第一次悬停、文字确实被截断时才创建 tippy:侧边栏几十个菜单项都用这个组件,
// 挂载时就创建的话每项一个 tippy 加一个隐藏的 Vue 应用(内容是 VNode)
function handleHover(event: MouseEvent) {
  if (isTextEllipsis(event.target as HTMLElement)) {
    if (!tippyFunc.value) {
      tippyFunc.value = useTippy(textRef.value?.$el, getTippyProps());
    } else {
      tippyFunc.value.setProps(getTippyProps());
    }
    tippyFunc.value.enable();
  } else {
    tippyFunc.value?.disable();
  }
}

// 在事件回调里创建的 tippy 不会随组件自动销毁
onBeforeUnmount(() => {
  tippyFunc.value?.destroy();
  tippyFunc.value = null;
});
</script>

<template>
  <el-text
    v-bind="{
      truncated: !lineClamp,
      lineClamp,
      ...$attrs
    }"
    ref="textRef"
    @mouseover.self="handleHover"
  >
    <slot />
  </el-text>
</template>
