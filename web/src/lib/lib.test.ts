import { test } from "node:test";
import assert from "node:assert/strict";
import { attributionText, cardFacts, individualMeta, plural } from "./format.ts";
import { checkImageSize, checkUploadFile, MAX_FILE_BYTES, sniffImageType } from "./files.ts";
import { autoInstance, boxFromPoints, drawOrder, iou, isUnitPolygon, polygonPoints, sameBox, validateBox } from "./box.ts";
import { formatConfidence, referenceCaption, referencesForSide, sortCandidates } from "./candidates.ts";
import type { Reference, Side } from "../types.ts";
import { ApiError } from "./errors.ts";

test("plural выбирает русскую форму", () => {
  const horses = (n: number) => plural(n, "лошадь", "лошади", "лошадей");
  assert.equal(horses(1), "лошадь");
  assert.equal(horses(2), "лошади");
  assert.equal(horses(4), "лошади");
  assert.equal(horses(5), "лошадей");
  assert.equal(horses(11), "лошадей");
  assert.equal(horses(12), "лошадей");
  assert.equal(horses(21), "лошадь");
  assert.equal(horses(22), "лошади");
  assert.equal(horses(0), "лошадей");
});

test("sniffImageType распознаёт сигнатуры, а не расширение", () => {
  assert.equal(sniffImageType(new Uint8Array([0xff, 0xd8, 0xff, 0xe0])), "jpeg");
  assert.equal(sniffImageType(new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a])), "png");
  assert.equal(sniffImageType(new TextEncoder().encode("RIFF\0\0\0\0WEBPVP8 ")), "webp");
  assert.equal(sniffImageType(new TextEncoder().encode("RIFF\0\0\0\0WAVEfmt ")), null);
  assert.equal(sniffImageType(new TextEncoder().encode("body { color: red }")), null);
  assert.equal(sniffImageType(new Uint8Array([])), null);
});

test("checkUploadFile отклоняет не-изображения и слишком большие файлы", async () => {
  const jpeg = new Blob([new Uint8Array([0xff, 0xd8, 0xff, 0xdb, 0, 0])]);
  assert.equal(await checkUploadFile(jpeg), null);

  const text = new Blob(["это не фото"], { type: "image/jpeg" });
  assert.match((await checkUploadFile(text)) ?? "", /не похоже на фотографию/);

  const huge = { size: MAX_FILE_BYTES + 1, slice: () => jpeg } as unknown as Blob;
  assert.match((await checkUploadFile(huge)) ?? "", /до 20 МБ/);
});

test("checkImageSize требует 200 px по короткой стороне", () => {
  assert.equal(checkImageSize(1600, 1200), null);
  assert.equal(checkImageSize(200, 200), null);
  assert.match(checkImageSize(640, 150) ?? "", /640×150/);
});

test("validateBox принимает только рамку внутри кадра и не слишком маленькую", () => {
  validateBox({ x: 0, y: 0, w: 1, h: 1 });
  validateBox({ x: 0.2, y: 0.3, w: 0.4, h: 0.5 });
  for (const bad of [null, {}, { x: -0.1, y: 0, w: 0.5, h: 0.5 }, { x: 0.8, y: 0, w: 0.5, h: 0.5 }, { x: 0, y: 0, w: Number.NaN, h: 1 }]) {
    assert.throws(() => validateBox(bad), ApiError);
  }
  assert.throws(() => validateBox({ x: 0.5, y: 0.5, w: 0.05, h: 0.05 }), /слишком маленькая/);
});

test("boxFromPoints и sameBox", () => {
  assert.ok(sameBox(boxFromPoints({ x: 0.7, y: 0.9 }, { x: 0.2, y: 0.1 }), { x: 0.2, y: 0.1, w: 0.5, h: 0.8 }, 1e-9));
  assert.ok(sameBox({ x: 0.1, y: 0.1, w: 0.5, h: 0.5 }, { x: 0.105, y: 0.1, w: 0.5, h: 0.5 }));
  assert.ok(!sameBox({ x: 0.1, y: 0.1, w: 0.5, h: 0.5 }, { x: 0.3, y: 0.1, w: 0.5, h: 0.5 }));
  assert.ok(!sameBox(null, { x: 0, y: 0, w: 1, h: 1 }));
});

const horse = (instanceId: string, x: number, w = 0.2) => ({ instanceId, box: { x, y: 0.2, w, h: 0.5 }, polygon: null, score: 0.9 });

test("autoInstance: одна лошадь выбирается сама, на группе — только отмеченная цель примера", () => {
  const one = [horse("a", 0.1)];
  assert.equal(autoInstance(one)?.instanceId, "a");
  const group = [horse("a", 0.1), horse("b", 0.5), horse("c", 0.55)];
  assert.equal(autoInstance(group), null);
  assert.equal(autoInstance(group, null), null);
  assert.equal(autoInstance(group, { x: 0.51, y: 0.21, w: 0.2, h: 0.5 })?.instanceId, "b");
  assert.equal(autoInstance(group, { x: 0.56, y: 0.2, w: 0.2, h: 0.5 })?.instanceId, "c");
  // Отмеченная цель ни с кем не совпадает — выбирает человек.
  assert.equal(autoInstance(group, { x: 0.8, y: 0.8, w: 0.1, h: 0.1 }), null);
  assert.equal(autoInstance([], { x: 0, y: 0, w: 1, h: 1 }), null);
});

test("iou и drawOrder: мелкие лошади рисуются поверх крупных", () => {
  assert.equal(iou({ x: 0, y: 0, w: 0.5, h: 0.5 }, { x: 0, y: 0, w: 0.5, h: 0.5 }), 1);
  assert.equal(iou({ x: 0, y: 0, w: 0.2, h: 0.2 }, { x: 0.5, y: 0.5, w: 0.2, h: 0.2 }), 0);
  assert.ok(Math.abs(iou({ x: 0, y: 0, w: 0.4, h: 0.4 }, { x: 0.2, y: 0, w: 0.4, h: 0.4 }) - 1 / 3) < 1e-9);
  assert.deepEqual(drawOrder([horse("small", 0, 0.1), horse("big", 0.3, 0.4), horse("mid", 0.7, 0.2)]).map((h) => h.instanceId), ["big", "mid", "small"]);
});

test("isUnitPolygon и polygonPoints", () => {
  assert.ok(isUnitPolygon([[0, 0], [1, 0], [0.5, 1]]));
  for (const bad of [null, [], [[0, 0], [1, 1]], [[0, 0], [1, 0], [0.5, 1.2]], [[0, 0], [1, 0], [0.5]], [[0, 0], [1, 0], ["0.5", 1]]]) {
    assert.equal(isUnitPolygon(bad), false);
  }
  assert.equal(polygonPoints([[0.1, 0.2], [0.5, 1]]), "0.1,0.2 0.5,1");
  assert.equal(polygonPoints([[0.1, 0.2], [0.5, 1]], 1600, 1000), "160,200 800,1000");
});

test("sortCandidates: по убыванию confidence, не больше трёх, порядок сервиса при равенстве", () => {
  const c = (individualId: string, confidence: number) => ({ individualId, confidence });
  assert.deepEqual(
    sortCandidates([c("a", 0.1), c("b", 0.7), c("c", 0.1), c("d", 0.05)]).map((x) => x.individualId),
    ["b", "a", "c"],
  );
  assert.deepEqual(sortCandidates([]), []);
});

test("formatConfidence: целые проценты через неразрывный пробел", () => {
  assert.equal(formatConfidence(0.87), "87\u00a0%");
  assert.equal(formatConfidence(0.874), "87\u00a0%");
  assert.equal(formatConfidence(0.875), "88\u00a0%");
  assert.equal(formatConfidence(1), "100\u00a0%");
  assert.equal(formatConfidence(0), "0\u00a0%");
  assert.equal(formatConfidence(0.003), "<1\u00a0%");
  assert.equal(formatConfidence(1.4), "100\u00a0%");
});

const reference = (id: string, side: Side, view = "бок"): Reference => ({ id, image: "", thumb: "", view, side, source: { file: "", page: "", author: "", license: "", licenseUrl: "" } });

test("referencesForSide: известное совпадение первым, затем эталоны без метки", () => {
  const left = reference("left", "left");
  const right = reference("right", "right");
  const front = reference("front", "unknown", "анфас");
  assert.deepEqual(referencesForSide([right, front, left], "left"), { references: [left, front], onlyOtherSide: false });
  assert.equal(referenceCaption(left), "левый бок");
  assert.equal(referenceCaption(front), "анфас");
});

test("referencesForSide: неизвестная сторона снимка или эталона не доказывает другой бок", () => {
  // Опубликованный пример 1: right, но у Шторма эталоны без меток бока.
  const unlabelled = reference("shtorm-1", "unknown", "весна, 2025-05-28");
  const left = reference("left", "left");
  for (const [references, side] of [[[unlabelled], "right"], [[left, unlabelled], "right"], [[left], "unknown"], [[], "right"]] as const) {
    assert.deepEqual(referencesForSide(references, side), { references, onlyOtherSide: false });
  }
});

test("referencesForSide: подсказка только если все показанные эталоны помечены другим боком", () => {
  const references = [reference("left", "left")];
  assert.deepEqual(referencesForSide(references, "right"), { references, onlyOtherSide: true });
});

test("attributionText: скрывает только заглушку без ссылок", () => {
  const placeholder = { file: null, page: null, author: "Автор не указан", license: "Фото заповедника из набора данных хакатона; только для демонстрации", licenseUrl: null };
  assert.equal(attributionText(placeholder), null);
  assert.equal(attributionText({ ...placeholder, author: "автор не указан", license: `${placeholder.license}.` }), null);
  assert.equal(attributionText({ ...placeholder, license: "CC BY 4.0" }), "Фото: Автор не указан · CC BY 4.0");
  assert.equal(attributionText({ ...placeholder, author: "Оренбургский заповедник" }), `Фото: Оренбургский заповедник · ${placeholder.license}`);
  assert.equal(attributionText({ ...placeholder, page: "https://example.org/photo" }), `Фото: ${placeholder.author} · ${placeholder.license}`);
  assert.equal(attributionText({ ...placeholder, licenseUrl: "https://example.org/license" }), `Фото: ${placeholder.author} · ${placeholder.license}`);
  assert.equal(
    attributionText({ ...placeholder, author: "Оренбургский заповедник", license: "CC BY 4.0" }),
    "Фото: Оренбургский заповедник · CC BY 4.0",
  );
});

test("cardFacts: показывает место содержания, только если оно известно", () => {
  const base = { id: "a", code: "07", name: "Ковыль", sex: null, born: null, references: [] };
  assert.deepEqual(cardFacts(base), []);
  assert.equal(individualMeta(base), "ID 07");
  assert.equal(individualMeta({ ...base, sex: "кобыла", born: 2016 }), "ID 07, кобыла, 2016");
  const withCard = { ...base, card: { sex: "кобыла", birthDate: "12.05.2010", sire: "Буран", dam: null, origin: " ", keeping: "вольное" } };
  assert.deepEqual(cardFacts(withCard), [
    { label: "Пол", value: "кобыла" },
    { label: "Дата рождения", value: "12.05.2010" },
    { label: "Отец", value: "Буран" },
    { label: "Место содержания", value: "вольное" },
  ]);
  for (const keeping of [null, "", " "]) {
    assert.equal(cardFacts({ ...withCard, card: { ...withCard.card, keeping } }).some(({ label }) => label === "Место содержания"), false);
  }
  assert.equal(individualMeta(withCard), "ID 07, кобыла");
  assert.deepEqual(cardFacts({ ...base, sex: "жеребец", born: 2016 }), [{ label: "Пол", value: "жеребец" }, { label: "Дата рождения", value: "2016" }]);
});
