// 卡片一摞的拖动判定（结果卡与账单卡共用）：拖够远才翻，短距离要甩得快且不太短，否则弹回。
import { describe, expect, it } from "vitest";
import { swipeDirection } from "@shared/CardDeck";

describe("搓牌手势", () => {
  it("向左拖够远看下一张、向右拖看上一张", () => {
    expect(swipeDirection(-120, 0)).toBe(-1);
    expect(swipeDirection(120, 0)).toBe(1);
  });

  it("不够远也不快就弹回", () => {
    expect(swipeDirection(-60, -50)).toBe(0);
  });

  it("快速一甩也翻", () => {
    expect(swipeDirection(-60, -900)).toBe(-1);
  });

  it("太短，哪怕很快也不翻（手抖）", () => {
    expect(swipeDirection(-20, -2000)).toBe(0);
  });
});
