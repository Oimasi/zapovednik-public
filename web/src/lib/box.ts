import type { Box, Point } from "../types.ts";
import { ApiError } from "./errors.ts";

export const WHOLE_FRAME: Readonly<Box> = Object.freeze({ x: 0, y: 0, w: 1, h: 1 });

/** Минимальная доля кадра под рамкой цели. */
export const MIN_BOX_AREA = 0.004;

export function isWholeFrame(box: Box): boolean {
  return box.x === 0 && box.y === 0 && box.w === 1 && box.h === 1;
}

export function sameBox(a: Box | null | undefined, b: Box | null | undefined, tolerance = 0.01): boolean {
  if (!a || !b) return false;
  return Math.abs(a.x - b.x) < tolerance && Math.abs(a.y - b.y) < tolerance
    && Math.abs(a.w - b.w) < tolerance && Math.abs(a.h - b.h) < tolerance;
}

/** Рамка из двух точек перетаскивания, в долях кадра. */
export function boxFromPoints(a: { x: number; y: number }, b: { x: number; y: number }): Box {
  return { x: Math.min(a.x, b.x), y: Math.min(a.y, b.y), w: Math.abs(b.x - a.x), h: Math.abs(b.y - a.y) };
}

/** Рамка в пределах кадра с положительными сторонами, без нижней границы площади (детектор находит и дальних лошадей). */
export function isUnitBox(box: unknown): box is Box {
  const b = box as Partial<Box> | null;
  return !!b && typeof b === "object" && (["x", "y", "w", "h"] as const).every((k) => Number.isFinite(b[k]))
    && b.x! >= 0 && b.y! >= 0 && b.w! > 0 && b.h! > 0
    && b.x! + b.w! <= 1.0001 && b.y! + b.h! <= 1.0001;
}

/** Рамка цели, нарисованная человеком: в пределах кадра и не слишком маленькая. */
export function validateBox(box: unknown): asserts box is Box {
  if (!isUnitBox(box)) throw new ApiError("Некорректная область на снимке");
  if (box.w * box.h < MIN_BOX_AREA) throw new ApiError("Рамка слишком маленькая: обведите лошадь целиком");
}

/** Контур: от 3 до 1000 точек [x, y] в долях кадра. */
export function isUnitPolygon(polygon: unknown): polygon is Point[] {
  return Array.isArray(polygon) && polygon.length >= 3 && polygon.length <= 1000
    && polygon.every((point) => Array.isArray(point) && point.length === 2
      && point.every((v) => Number.isFinite(v) && v >= -0.0001 && v <= 1.0001));
}

/** Пересечение над объединением двух рамок. */
export function iou(a: Box, b: Box): number {
  const w = Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x);
  const h = Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y);
  if (w <= 0 || h <= 0) return 0;
  const inter = w * h;
  return inter / (a.w * a.h + b.w * b.h - inter);
}

/**
 * Лошадь, которую можно выбрать без участия человека: единственная на снимке
 * или ближайшая к заранее отмеченной цели примера (IoU не меньше 0.5).
 * На групповом своём фото — null: выбирает человек.
 */
export function autoInstance<T extends { box: Box }>(instances: readonly T[], preferred?: Box | null): T | null {
  if (instances.length === 1) return instances[0]!;
  if (!preferred) return null;
  let best: T | null = null;
  let bestScore = 0.5;
  for (const instance of instances) {
    const score = iou(instance.box, preferred);
    if (score >= bestScore) {
      best = instance;
      bestScore = score;
    }
  }
  return best;
}

/** Порядок отрисовки: крупные снизу, мелкие сверху — перекрытую лошадь всё равно можно нажать. */
export function drawOrder<T extends { box: Box }>(instances: readonly T[]): T[] {
  return [...instances].sort((a, b) => b.box.w * b.box.h - a.box.w * a.box.h);
}

/** Атрибут points для SVG: доли кадра, умноженные на размер системы координат. */
export function polygonPoints(polygon: readonly Point[], scaleX = 1, scaleY = scaleX): string {
  return polygon.map(([x, y]) => `${+(x * scaleX).toFixed(4)},${+(y * scaleY).toFixed(4)}`).join(" ");
}
