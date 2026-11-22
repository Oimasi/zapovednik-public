import { test } from "node:test";
import assert from "node:assert/strict";
import { createDemoApi, emptyStore } from "./demo.ts";
import { createBrowserStorage } from "./storage.ts";

test("quota: новый запрос и feedback читаются из памяти, а не из старого localStorage", async () => {
  const stale = emptyStore();
  stale.requests.previous = {
    requestId: "previous", createdAt: "2026-11-16T11:00:00Z", side: "unknown", candidates: [], isNewSuspected: false,
    target: { box: { x: 0, y: 0, w: 1, h: 1 }, polygon: null }, channel: "web", source: { kind: "upload" },
  };
  const persisted = structuredClone(stale);
  const storage = createBrowserStorage(() => ({
    getItem: () => JSON.stringify(stale),
    setItem: () => { throw new DOMException("Quota exceeded", "QuotaExceededError"); },
  }));
  let n = 0;
  const api = createDemoApi({
    loadCatalog: async () => ({ note: "", demo: true, individuals: [], examples: [] }),
    storage,
    signRegion: () => 42,
    uuid: () => `id-${++n}`,
  });
  const recognition = await api.identify({ image: {} as HTMLImageElement, box: { x: 0, y: 0, w: 1, h: 1 } });
  const saved = await api.saveDecision({ requestId: recognition.requestId, type: "unknown", individualId: null });
  const corrected = await api.saveDecision({ requestId: recognition.requestId, type: "unknown", individualId: null });
  assert.equal(saved.persistent, false);
  const reloaded = await api.getRequest(recognition.requestId);
  assert.deepEqual(reloaded.recognition, recognition);
  assert.equal(reloaded.decisions[0]?.decisionId, saved.decisionId);
  assert.equal(reloaded.decisions[1]?.decisionId, corrected.decisionId);
  assert.equal((await api.getRequest("previous")).recognition.requestId, "previous");
  assert.deepEqual(stale, persisted);
});

test("ошибка чтения после успешной записи не теряет последнюю запись", () => {
  let readable = true;
  const storage = createBrowserStorage(() => ({
    getItem: () => { if (!readable) throw new Error("Storage denied"); return null; },
    setItem: () => {},
  }));
  const store = emptyStore();
  store.requests.saved = {
    requestId: "saved", createdAt: "2026-11-16T12:00:00Z", side: "unknown", candidates: [], isNewSuspected: false,
    target: { box: { x: 0, y: 0, w: 1, h: 1 }, polygon: null }, channel: "web", source: { kind: "upload" },
  };
  assert.equal(storage.write(store), true);
  readable = false;
  assert.deepEqual(storage.read(), store);
});

test("повреждённый JSON и неверная структура безопасно переходят на память", () => {
  for (const raw of ["{broken", "null", "[]", "{}", '{"requests":null,"decisions":[]}', '{"requests":{},"decisions":null}']) {
    const storage = createBrowserStorage(() => ({ getItem: () => raw, setItem: () => {} }));
    assert.deepEqual(storage.read(), emptyStore(), raw);
    const store = emptyStore();
    assert.equal(storage.write(store), false, raw);
    const copy = storage.read();
    copy.decisions.push({ decisionId: "unsaved", requestId: "x", type: "unknown", individualId: null, channel: "web", savedAt: "now" });
    assert.deepEqual(storage.read(), store, "read возвращает независимый снимок");
  }
});

test("доступный localStorage сохраняет и перечитывает данные постоянно", () => {
  let raw: string | null = null;
  const storage = createBrowserStorage(() => ({ getItem: () => raw, setItem: (_key, value) => { raw = value; } }));
  assert.deepEqual(storage.read(), emptyStore());
  assert.equal(storage.write(emptyStore()), true);
  assert.deepEqual(storage.read(), emptyStore());
  assert.deepEqual(JSON.parse(raw!), emptyStore());
});

test("запрет самого доступа к localStorage не мешает работе в памяти", () => {
  const storage = createBrowserStorage(() => { throw new DOMException("Access denied", "SecurityError"); });
  assert.deepEqual(storage.read(), emptyStore());
  assert.equal(storage.write(emptyStore()), false);
  assert.deepEqual(storage.read(), emptyStore());
});
