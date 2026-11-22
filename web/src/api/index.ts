// Единственная точка, где выбирается реализация Api для интерфейса.
// VITE_API_BASE включает общий HTTP-backend; без него остаётся локальное демо.

import type { Box, Catalog } from "../types.ts";
import { ApiError } from "../lib/errors.ts";
import { createDemoApi } from "./demo.ts";
import { createBrowserStorage } from "./storage.ts";
import { createHttpApi } from "./http.ts";

/** Путь public/ учитывает base сборки, серверные URL остаются неизменными. */
export const assetUrl = (path: string): string => /^(?:\/|https:\/\/|blob:)/.test(path) ? path : `${import.meta.env.BASE_URL}${path}`;

// При отказе localStorage записи живут до перезагрузки (persistent=false).
const browserStorage = createBrowserStorage(() => localStorage);

async function loadCatalog(): Promise<Catalog> {
  const response = await fetch(assetUrl("demo/manifest.json"));
  if (!response.ok) throw new ApiError(`Каталог недоступен (HTTP ${response.status})`, { retryable: true });
  return (await response.json()) as Catalog;
}

// Средние цвета сетки 8×8 внутри рамки. Это не распознавание, а способ
// получать стабильный демо-ответ для одного и того же кадра и рамки.
function signRegion(image: HTMLImageElement, box: Box): number {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 8;
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  if (!ctx) return 0;
  const w = image.naturalWidth;
  const h = image.naturalHeight;
  ctx.drawImage(image, box.x * w, box.y * h, box.w * w, box.h * h, 0, 0, 8, 8);
  const pixels = ctx.getImageData(0, 0, 8, 8).data;
  let hash = 2166136261;
  for (let i = 0; i < pixels.length; i += 4) {
    hash = Math.imul(hash ^ (pixels[i]! >> 4), 16777619);
    hash = Math.imul(hash ^ (pixels[i + 1]! >> 4), 16777619);
  }
  return hash >>> 0;
}

// Ответ модели заметно дольше остальных операций — экран ожидания должен быть виден.
const delays = { detect: [700, 400], identify: [1800, 900], save: [450, 300], read: [120, 0] } as const;

// ?demo-fail=detect, ?demo-fail=identify или ?demo-fail=save роняют первую попытку вызова.
const failOnce = new URLSearchParams(location.search)
  .getAll("demo-fail")
  .filter((value): value is "detect" | "identify" | "save" => value === "detect" || value === "identify" || value === "save");

export const horseNotesApi = import.meta.env.VITE_API_BASE ? createHttpApi(import.meta.env.VITE_API_BASE) : null;
export const api = horseNotesApi ?? createDemoApi({
  loadCatalog,
  storage: browserStorage,
  signRegion,
  failOnce,
  wait: (operation) => {
    const [base, jitter] = delays[operation];
    return new Promise((resolve) => setTimeout(resolve, base + Math.random() * jitter));
  },
});
