<script lang="ts">
/**
 * 顶栏「花折 AI」按钮：assets/ai-header-button 里的每张图是一种外观（220×72 的 2 倍图，显示成 110×36，
 * 按钮本体约 109×35，上下各留 0.5px 透明）。在模块里只选一次：刷新页面随机换一张，切换路由、顶栏重新渲染都不变
 */
const skins = Object.values(
  import.meta.glob<string>("@/assets/ai-header-button/*.webp", {
    eager: true,
    import: "default"
  })
);
const skin = skins[Math.floor(Math.random() * skins.length)];
const skinMask = `url("${skin}")`;
</script>

<script setup lang="ts">
defineProps<{ expanded: boolean }>();
const emit = defineEmits<{ open: [] }>();
</script>

<template>
  <button
    type="button"
    class="ai-header-button"
    title="打开 AI 助手"
    aria-label="打开 AI 助手"
    aria-haspopup="dialog"
    :aria-expanded="expanded"
    :style="{ '--ai-skin': skinMask }"
    @click="emit('open')"
  >
    <img class="ai-header-image" :src="skin" alt="" draggable="false" />
    <span class="ai-header-gloss" aria-hidden="true">
      <span class="ai-header-sheen" />
    </span>
  </button>
</template>

<style lang="scss" scoped>
.ai-header-button {
  /* 顶栏高 44px：画布 4~40px，按钮本体 4.5~39.5px，上下居中 */
  position: absolute;
  top: 4px;
  left: 50%;
  z-index: 1;
  display: block;
  width: 110px;
  height: 36px;
  padding: 0;
  cursor: pointer;
  background: none;
  border: 0;
  border-radius: 8px;
  transition: transform 200ms ease;
  transform: translateX(-50%);

  &:hover {
    transform: translate(-50%, -1px) scale(1.03);

    .ai-header-image {
      filter: drop-shadow(0 5px 9px rgb(0 0 0 / 30%)) brightness(1.06);
    }
  }

  &:active {
    transform: translateX(-50%) scale(0.97);
  }

  &:focus-visible {
    outline: 2px solid var(--el-color-primary);
    outline-offset: 2px;
  }
}

.ai-header-image {
  display: block;
  width: 100%;
  height: 100%;
  pointer-events: none;
  user-select: none;
  filter: drop-shadow(0 3px 5px rgb(0 0 0 / 22%));
  transition: filter 200ms ease;
}

.ai-header-gloss {
  /* 光泽每 6 秒扫过一次。用按钮图本身做遮罩：只落在按钮上，不会出现在切角外的透明处 */
  position: absolute;
  inset: 0;
  overflow: hidden;
  pointer-events: none;
  mask: var(--ai-skin) center / 100% 100% no-repeat;
}

.ai-header-sheen {
  position: absolute;
  top: -20%;
  left: -50%;
  width: 35%;
  height: 140%;
  background: linear-gradient(
    90deg,
    transparent,
    rgb(255 255 255 / 28%),
    transparent
  );
  transform: skewX(-22deg);
  animation: ai-sheen-sweep 6s ease-in-out infinite;
}

@keyframes ai-sheen-sweep {
  0%,
  65% {
    transform: translateX(0) skewX(-22deg);
  }

  100% {
    transform: translateX(500%) skewX(-22deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .ai-header-button,
  .ai-header-image,
  .ai-header-sheen {
    transition: none;
    animation: none;
  }
}
</style>
