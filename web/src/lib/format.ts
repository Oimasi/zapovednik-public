import type { Individual, PhotoSource } from "../types.ts";

/** Русская форма слова для числа: plural(3, "лошадь", "лошади", "лошадей"). */
export function plural(n: number, one: string, few: string, many: string): string {
  const mod10 = n % 10;
  const mod100 = n % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}

const timeFormat = new Intl.DateTimeFormat("ru-RU", { hour: "2-digit", minute: "2-digit" });

export const formatTime = (iso: string): string => timeFormat.format(new Date(iso));

/** «ID 07, кобыла, 2016»; неизвестные пол и год пропускаются. */
export const individualMeta = (ind: Individual): string =>
  [`ID ${ind.code}`, ind.card?.sex ?? ind.sex, ind.born].filter((part) => part !== null && part !== undefined && part !== "").join(", ");

/** Краткая карточка особи: только известные поля, в порядке показа. */
export function cardFacts(ind: Individual): { label: string; value: string }[] {
  const card = ind.card;
  const facts: [string, string | null | undefined][] = [
    ["Пол", card?.sex ?? ind.sex],
    ["Дата рождения", card?.birthDate ?? (ind.born === null ? null : String(ind.born))],
    ["Отец", card?.sire],
    ["Мать", card?.dam],
    ["Происхождение", card?.origin],
    ["Место содержания", card?.keeping],
  ];
  return facts
    .filter((fact): fact is [string, string] => typeof fact[1] === "string" && fact[1].trim() !== "")
    .map(([label, value]) => ({ label, value }));
}

/** Подпись атрибуции эталона; демонстрационная заглушка без ссылок не показывается. */
export function attributionText(source: PhotoSource): string | null {
  if (!source.page && !source.licenseUrl &&
      source.author?.trim().toLowerCase() === "автор не указан" &&
      source.license.trim().toLowerCase().replace(/\.$/, "") === "фото заповедника из набора данных хакатона; только для демонстрации") return null;
  return `Фото: ${[source.author, source.license].filter(Boolean).join(" · ")}`;
}

export const pct = (value: number): string => `${(value * 100).toFixed(3)}%`;
