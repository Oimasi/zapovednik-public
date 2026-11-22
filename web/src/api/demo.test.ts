import { test } from "node:test";
import assert from "node:assert/strict";
import type { Catalog } from "../types.ts";
import { ApiError } from "../lib/errors.ts";
import { isUnitPolygon } from "../lib/box.ts";
import { answerBySignature, createDemoApi, emptyStore, rankBySignature, type DemoStore } from "./demo.ts";

const ref = (id: string) => ({ id, image: `${id}.jpg`, thumb: `${id}-t.jpg`, view: "бок", side: "left" as const, source: { file: id, page: "", author: "", license: "", licenseUrl: "" } });
const individual = (id: string, code: string) => ({ id, code, name: id, sex: "кобыла", born: 2015, references: [ref(`${id}-1`)] });

const catalog: Catalog = {
  note: "",
  demo: true,
  individuals: [individual("a", "01"), individual("b", "02"), individual("c", "03"), individual("d", "04")],
  examples: [{
    id: "ex", title: "Пример", image: "ex.jpg", thumb: "ex-t.jpg", source: ref("ex").source,
    detections: [{ x: 0.1, y: 0.1, w: 0.3, h: 0.5 }, { x: 0.5, y: 0.2, w: 0.3, h: 0.5 }],
    target: 1,
    answer: {
      side: "right",
      // Порядок в манифесте не важен: ответ сортируется по убыванию.
      candidates: [{ individualId: "a", confidence: 0.08 }, { individualId: "c", confidence: 0.87 }, { individualId: "b", confidence: 0.03 }],
      isNewSuspected: false,
    },
  }],
};

function setup(options: { failOnce?: ("detect" | "identify" | "save")[]; persistent?: boolean } = {}) {
  let store: DemoStore = emptyStore();
  let n = 0;
  const api = createDemoApi({
    loadCatalog: async () => catalog,
    storage: {
      read: () => structuredClone(store),
      write: (next) => { store = structuredClone(next); return options.persistent ?? true; },
    },
    signRegion: () => 42,
    failOnce: options.failOnce,
    uuid: () => `id-${++n}`,
    now: () => new Date("2026-11-22T10:00:00Z"),
  });
  return { api, getStore: () => store };
}

const fakeImage = { naturalWidth: 1600, naturalHeight: 1067 } as HTMLImageElement;

test("detect на примере отдаёт размеченных лошадей с демо-контуром", async () => {
  const { api } = setup();
  const result = await api.detect({ exampleId: "ex", image: fakeImage });
  assert.equal(result.imageW, 1600);
  assert.equal(result.imageH, 1067);
  assert.deepEqual(result.instances.map((i) => i.instanceId), ["ex-1", "ex-2"]);
  assert.deepEqual(result.instances[1]!.box, catalog.examples[0]!.detections[1]);
  for (const instance of result.instances) {
    assert.ok(isUnitPolygon(instance.polygon));
    // Контур не выходит за рамку своей лошади.
    for (const [x, y] of instance.polygon!) {
      assert.ok(x >= instance.box.x - 1e-4 && x <= instance.box.x + instance.box.w + 1e-4);
      assert.ok(y >= instance.box.y - 1e-4 && y <= instance.box.y + instance.box.h + 1e-4);
    }
  }
});

test("detect на своём фото в демо не выдумывает лошадей — рамка вручную", async () => {
  const { api } = setup();
  const result = await api.detect({ image: fakeImage });
  assert.deepEqual(result.instances, []);
  await assert.rejects(api.detect({}), /Выберите фото/);
});

test("пример по instanceId цели: сохранённый ответ по убыванию, ракурс и контур", async () => {
  const { api } = setup();
  const result = await api.identify({ exampleId: "ex", image: fakeImage, instanceId: "ex-2" });
  assert.deepEqual(result.candidates.map((c) => c.individualId), ["c", "a", "b"]);
  assert.deepEqual(result.candidates.map((c) => c.confidence), [0.87, 0.08, 0.03]);
  assert.equal(result.side, "right");
  assert.equal(result.isNewSuspected, false);
  assert.deepEqual(result.target.box, catalog.examples[0]!.detections[1]);
  assert.ok(isUnitPolygon(result.target.polygon));
});

test("другая лошадь на групповом примере даёт другой ответ из каталога", async () => {
  const { api } = setup();
  const result = await api.identify({ exampleId: "ex", instanceId: "ex-1" });
  assert.equal(result.candidates.length, 3);
  assert.equal(new Set(result.candidates.map((c) => c.individualId)).size, 3);
  for (const c of result.candidates) {
    assert.ok(catalog.individuals.some((ind) => ind.id === c.individualId));
    assert.ok(c.confidence > 0 && c.confidence < 1);
  }
  const confidences = result.candidates.map((c) => c.confidence);
  assert.deepEqual(confidences, [...confidences].sort((x, y) => y - x));
});

test("своё фото по рамке: ответ детерминирован по подписи области, контура нет", async () => {
  const { api } = setup();
  const box = { x: 0.2, y: 0.2, w: 0.5, h: 0.6 };
  const first = await api.identify({ image: fakeImage, box });
  const second = await api.identify({ image: fakeImage, box });
  assert.deepEqual(first.candidates, second.candidates);
  assert.deepEqual(first.candidates.map((c) => c.individualId), rankBySignature(["a", "b", "c", "d"], 42).slice(0, 3));
  assert.deepEqual(first.target, { box, polygon: null });
});

test("answerBySignature: доли убывают, при слабом первом кандидате — подозрение на новую особь", () => {
  for (const signature of [0, 42, 499, 999, 123456789]) {
    const answer = answerBySignature(["a", "b", "c", "d"], signature);
    const values = answer.candidates.map((c) => c.confidence);
    assert.deepEqual(values, [...values].sort((x, y) => y - x));
    assert.ok(values.reduce((sum, v) => sum + v, 0) <= 1);
    assert.equal(answer.isNewSuspected, values[0]! < 0.5);
  }
  assert.equal(answerBySignature(["a", "b", "c"], 0).isNewSuspected, true);
  assert.equal(answerBySignature(["a", "b", "c"], 999).isNewSuspected, false);
});

test("identify требует ровно одно из box и instanceId и отклоняет неверный ввод", async () => {
  const { api } = setup();
  const box = { x: 0, y: 0, w: 1, h: 1 };
  await assert.rejects(api.identify({ image: fakeImage }), /Выберите лошадь/);
  await assert.rejects(api.identify({ exampleId: "ex", box, instanceId: "ex-1" }), /Выберите лошадь/);
  await assert.rejects(api.identify({ image: fakeImage, box: { x: 0.9, y: 0, w: 0.5, h: 1 } }), ApiError);
  await assert.rejects(api.identify({ exampleId: "nope", box }), /не найден/);
  await assert.rejects(api.identify({ exampleId: "ex", instanceId: "ex-9" }), /не найдена/);
  await assert.rejects(api.identify({ image: fakeImage, instanceId: "ex-1" }), /не найдена/);
  await assert.rejects(api.identify({ box }), /Выберите фото/);
});

test("решения сохраняются append-only, машинный ответ не меняется", async () => {
  const { api, getStore } = setup();
  const recognition = await api.identify({ exampleId: "ex", instanceId: "ex-2" });

  await api.saveDecision({ requestId: recognition.requestId, type: "unknown", individualId: null });
  await api.saveDecision({ requestId: recognition.requestId, type: "correct", individualId: "b" });

  const { recognition: stored, decisions } = await api.getRequest(recognition.requestId);
  assert.deepEqual(stored, recognition);
  assert.deepEqual(decisions.map((d) => [d.type, d.individualId]), [["unknown", null], ["correct", "b"]]);
  assert.equal(getStore().decisions.length, 2);
  assert.ok(decisions.every((d) => d.channel === "web"));
});

test("saveDecision проверяет вход и сообщает о непостоянном хранилище", async () => {
  const { api } = setup({ persistent: false });
  const { requestId } = await api.identify({ image: fakeImage, box: { x: 0, y: 0, w: 1, h: 1 } });
  await assert.rejects(api.saveDecision({ requestId, type: "confirm", individualId: null }), /Не выбрана особь/);
  await assert.rejects(api.saveDecision({ requestId, type: "confirm", individualId: "zz" }), /нет в каталоге/);
  await assert.rejects(api.saveDecision({ requestId: "missing", type: "unknown", individualId: null }), /не найден/);
  const saved = await api.saveDecision({ requestId, type: "unknown", individualId: "a" });
  assert.equal(saved.individualId, null);
  assert.equal(saved.persistent, false);
});

test("failOnce роняет только первую попытку", async () => {
  const { api } = setup({ failOnce: ["detect", "save"] });
  await assert.rejects(api.detect({ exampleId: "ex", image: fakeImage }), (error: unknown) => error instanceof ApiError && error.retryable);
  assert.equal((await api.detect({ exampleId: "ex", image: fakeImage })).instances.length, 2);
  const { requestId } = await api.identify({ image: fakeImage, box: { x: 0, y: 0, w: 1, h: 1 } });
  await assert.rejects(api.saveDecision({ requestId, type: "confirm", individualId: "a" }), (error: unknown) => error instanceof ApiError && error.retryable);
  const saved = await api.saveDecision({ requestId, type: "confirm", individualId: "a" });
  assert.equal(saved.type, "confirm");
});

test("локальное demo явно отклоняет HTTP-каталог без заранее заданного ответа", async () => {
  const withoutAnswer = structuredClone(catalog);
  delete withoutAnswer.examples[0]!.answer;
  const api = createDemoApi({
    loadCatalog: async () => withoutAnswer,
    storage: { read: emptyStore, write: () => true },
    signRegion: () => 42,
  });
  await assert.rejects(api.identify({ exampleId: "ex", instanceId: "ex-2" }), /нет корректного демо-ответа/);
});
