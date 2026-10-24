// 动效令牌（docs/前端设计.md §7.1、docs/前端UIUX设计方案.md §6.1）。
// 只动 opacity 与 transform；时长令牌在 tokens.css。
// prefers-reduced-motion 由 tokens.css 统一降级。
export const spring = {
  soft: { type: "spring", stiffness: 220, damping: 26 },
  snappy: { type: "spring", stiffness: 380, damping: 30 },
} as const;

export const ease = { out: [0.22, 1, 0.36, 1] } as const;

/** 浮层 / 任务岛 / 新卡片升起 */
export const enter = {
  rise: { duration: 0.28, ease: ease.out },
} as const;
