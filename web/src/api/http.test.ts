import { test } from "node:test";
import assert from "node:assert/strict";
import { createHttpApi } from "./http.ts";

const box = { x: 0, y: 0, w: 1, h: 1 };
const source = { file: "photo", page: "https://example.org", author: "Author", license: "CC BY", licenseUrl: "http://creativecommons.org/licenses/by-sa/3.0/" };
const photo = { id: "p", image: "/v1/media/p.jpg", thumb: "https://example.org/p.jpg", source };
const catalog = { note: "DEMO", individuals: [{ id: "a", code: "01", name: "A", sex: "кобыла", born: 2015, references: [{ ...photo, view: "бок", side: "left" }] }], examples: [{ ...photo, id: "ex", title: "Пример", detections: [box], target: 0 }] };
const recognition = {
  requestId: "r", createdAt: "2026-11-16T10:00:00Z", side: "left", candidates: [{ individualId: "a", confidence: 0.87 }],
  isNewSuspected: false, target: { box, polygon: [[0.1, 0.1], [0.9, 0.1], [0.5, 0.9]] },
};
const decision = { decisionId: "d", requestId: "r", type: "confirm", individualId: "a", channel: "web", savedAt: recognition.createdAt };
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

test("HTTP catalog maps same-origin media and does not require/expose answers", async () => {
  const api = createHttpApi("/api/v1", async (_url, init) => {
    assert.equal(init?.credentials, "same-origin");
    assert.equal(new Headers(init?.headers).has("Authorization"), false);
    return json({ ...catalog, examples: [{ ...catalog.examples[0], answer: ["secret"] }] });
  });
  const result = await api.getCatalog();
  assert.equal(result.examples[0]!.image, "/api/v1/media/p.jpg");
  assert.equal(result.examples[0]!.thumb, "https://example.org/p.jpg");
  assert.equal(result.examples[0]!.answer, undefined);
});

test("identify sends original File or exampleId, box JSON or instanceId and web channel", async () => {
  const file = new File(["original bytes"], "horse.jpg", { type: "image/jpeg" });
  const bodies: FormData[] = [];
  const api = createHttpApi("/api/v1", async (url, init) => {
    if (String(url).endsWith("/catalog")) return json(catalog);
    assert.equal(String(url), "/api/v1/identify");
    assert.equal(init?.method, "POST");
    bodies.push(init!.body as FormData);
    return json(recognition);
  });
  await api.identify({ file, box });
  await api.identify({ exampleId: "ex", box });
  assert.equal(await (bodies[0]!.get("file") as File).text(), "original bytes");
  assert.equal(bodies[0]!.get("exampleId"), null);
  assert.equal(bodies[1]!.get("file"), null);
  assert.equal(bodies[1]!.get("exampleId"), "ex");
  assert.equal(bodies[0]!.get("box"), JSON.stringify(box));
  assert.equal(bodies[0]!.get("channel"), "web");
  assert.equal(bodies[0]!.get("instanceId"), null);
  await api.identify({ exampleId: "ex", instanceId: "ex-1" });
  assert.equal(bodies[2]!.get("instanceId"), "ex-1");
  assert.equal(bodies[2]!.get("box"), null);
  await assert.rejects(api.identify({ file, exampleId: "ex", box }));
  await assert.rejects(api.identify({ box }));
  await assert.rejects(api.identify({ file, box: { ...box, w: 2 } }));
  await assert.rejects(api.identify({ file }), /Выберите лошадь/);
  await assert.rejects(api.identify({ file, box, instanceId: "ex-1" }), /Выберите лошадь/);
  assert.equal(bodies.length, 3);
});

test("identify retries once when backend rejects it before processing", async () => {
  for (const code of ["busy", "storage_unavailable"]) {
    let attempts = 0;
    const api = createHttpApi("/api/v1", async (url, init) => {
      if (String(url).endsWith("/catalog")) return json(catalog);
      assert.equal((init?.body as FormData).get("exampleId"), "ex");
      return ++attempts === 1 ? json({ error: { code } }, 503) : json(recognition);
    });
    if (code === "busy") {
      assert.equal((await api.identify({ exampleId: "ex", box })).requestId, "r");
      assert.equal(attempts, 2);
    } else {
      await assert.rejects(api.identify({ exampleId: "ex", box }), /Сервис временно недоступен/);
      assert.equal(attempts, 1);
    }
  }
});

test("identify stops after the second busy response", async () => {
  let attempts = 0;
  const api = createHttpApi("/api/v1", async (url) => {
    if (String(url).endsWith("/catalog")) return json(catalog);
    attempts++;
    return json({ error: { code: "busy" } }, 503);
  });
  await assert.rejects(api.identify({ exampleId: "ex", box }), /Сервис занят/);
  assert.equal(attempts, 2);
});

test("detect sends one photo and validates instances, polygons and image size", async () => {
  const file = new File(["original bytes"], "horse.jpg", { type: "image/jpeg" });
  const instance = { instanceId: "i1", box: { x: 0.1, y: 0.2, w: 0.3, h: 0.4 }, polygon: [[0.1, 0.2], [0.4, 0.2], [0.25, 0.6]], score: 0.9 };
  const detection = { imageW: 1600, imageH: 1200, instances: [instance, { ...instance, instanceId: "i2", polygon: null }] };
  const bodies: FormData[] = [];
  const api = createHttpApi("/api/v1", async (url, init) => {
    if (String(url).endsWith("/catalog")) return json(catalog);
    assert.equal(String(url), "/api/v1/detect");
    assert.equal(init?.method, "POST");
    bodies.push(init!.body as FormData);
    return json(detection);
  });
  assert.deepEqual(await api.detect({ file }), detection);
  await api.detect({ exampleId: "ex" });
  assert.equal(await (bodies[0]!.get("file") as File).text(), "original bytes");
  assert.equal(bodies[1]!.get("exampleId"), "ex");
  await assert.rejects(api.detect({}), /Выберите фото/);
  await assert.rejects(api.detect({ file, exampleId: "ex" }), /Выберите фото/);

  for (const bad of [
    { ...detection, imageW: 0 },
    { ...detection, instances: [instance, instance] },
    { ...detection, instances: [{ ...instance, box: { x: 0.8, y: 0, w: 0.5, h: 0.5 } }] },
    { ...detection, instances: [{ ...instance, polygon: [[0.1, 0.1], [2, 0.1], [0.5, 0.5]] }] },
    { ...detection, instances: [{ ...instance, polygon: [[0.1, 0.1], [0.2, 0.2]] }] },
    { ...detection, instances: [{ ...instance, score: 1.5 }] },
  ]) {
    const broken = createHttpApi("/api/v1", async (url) => json(String(url).endsWith("/catalog") ? catalog : bad));
    await assert.rejects(broken.detect({ exampleId: "ex" }), /Некорректный ответ/);
  }
  const empty = createHttpApi("/api/v1", async (url) => json(String(url).endsWith("/catalog") ? catalog : { ...detection, instances: [] }));
  assert.deepEqual((await empty.detect({ exampleId: "ex" })).instances, []);
});

test("save retry retains explicit action key after unknown POST and failed read; GET needs no persistent", async () => {
  const keys: string[] = [];
  let posts = 0;
  let reads = 0;
  const api = createHttpApi("/api/v1", async (url, init) => {
    if (String(url).endsWith("/catalog")) return json(catalog);
    if (init?.method === "POST") {
      keys.push(new Headers(init.headers).get("Idempotency-Key")!);
      assert.deepEqual(JSON.parse(init.body as string), { type: "confirm", individualId: "a", channel: "web" });
      if (++posts === 1) throw new Error("private server trace");
      return json({ ...decision, persistent: true });
    }
    if (++reads === 1) return json({}, 503);
    return json({ recognition, decisions: [decision] });
  });
  const input = { requestId: "r", type: "confirm" as const, individualId: "a", idempotencyKey: crypto.randomUUID() };
  await assert.rejects(api.saveDecision(input), /Сервер не ответил/);
  await api.saveDecision(input);
  await assert.rejects(api.getRequest("r"));
  await api.saveDecision(input);
  assert.deepEqual((await api.getRequest("r")).recognition, recognition);
  await api.saveDecision({ ...input, idempotencyKey: crypto.randomUUID() });
  assert.equal(keys[0], keys[1]);
  assert.equal(keys[1], keys[2]);
  assert.notEqual(keys[2], keys[3]);
});

test("rejects unsafe/malformed catalog and unknown/duplicate candidate IDs", async () => {
  for (const bad of [
    { ...catalog, individuals: [...catalog.individuals, ...catalog.individuals] },
    { ...catalog, examples: [{ ...catalog.examples[0], target: 4 }] },
    { ...catalog, examples: [{ ...catalog.examples[0], image: "javascript:alert(1)" }] },
  ]) {
    await assert.rejects(createHttpApi("/api/v1", async () => json(bad)).getCatalog(), /Некорректный ответ/);
  }
  const c = (individualId: string, confidence = 0.5) => ({ individualId, confidence });
  for (const bad of [
    { candidates: [c("missing")] },
    { candidates: [c("a"), c("a")] },
    { candidates: [c("a"), c("a"), c("a"), c("a")] },
    { candidates: ["a"] },
    { candidates: [c("a", 1.2)] },
    { candidates: [c("a", Number.NaN)] },
    { side: "front" },
    { isNewSuspected: "no" },
    { target: { box: { x: 0, y: 0, w: 0, h: 1 }, polygon: null } },
    { target: { box, polygon: [[0, 0]] } },
  ]) {
    const api = createHttpApi("/api/v1", async (url) => json(String(url).endsWith("/catalog") ? catalog : { ...recognition, ...bad }));
    await assert.rejects(api.identify({ exampleId: "ex", box }), /Некорректный ответ/);
  }
});

test("catalog requires reference side; recognition candidates are sorted by confidence", async () => {
  const noSide = { ...catalog, individuals: [{ ...catalog.individuals[0], references: [{ ...photo, view: "бок" }] }] };
  await assert.rejects(createHttpApi("/api/v1", async () => json(noSide)).getCatalog(), /Некорректный ответ/);
  const two = { ...catalog, individuals: [...catalog.individuals, { ...catalog.individuals[0], id: "b" }] };
  const unsorted = { ...recognition, candidates: [{ individualId: "a", confidence: 0.1 }, { individualId: "b", confidence: 0.7 }] };
  const api = createHttpApi("/api/v1", async (url) => json(String(url).endsWith("/catalog") ? two : unsorted));
  assert.deepEqual((await api.identify({ exampleId: "ex", box })).candidates.map((x) => x.individualId), ["b", "a"]);
});

test("POST requires durable matching decision and errors never leak backend text", async () => {
  for (const body of [decision, { ...decision, persistent: false }, { ...decision, requestId: "other", persistent: true }]) {
    const api = createHttpApi("/api/v1", async (url) => json(String(url).endsWith("/catalog") ? catalog : body));
    await assert.rejects(api.saveDecision({ requestId: "r", type: "confirm", individualId: "a", idempotencyKey: crypto.randomUUID() }));
  }
  const api = createHttpApi("/api/v1", async () => new Response("secret trace", { status: 500 }));
  await assert.rejects(api.getCatalog(), (error: Error) => !error.message.includes("secret"));
});

test("empty candidates are legal; GET rejects foreign requests and malformed decisions", async () => {
  const empty = createHttpApi("/api/v1", async (url) => json(String(url).endsWith("/catalog") ? catalog : { ...recognition, candidates: [] }));
  assert.deepEqual((await empty.identify({ exampleId: "ex", box })).candidates, []);
  for (const body of [
    { recognition: { ...recognition, requestId: "foreign" }, decisions: [] },
    { recognition, decisions: [{ ...decision, individualId: "missing" }] },
    { recognition, decisions: [{ ...decision, savedAt: "invalid date" }] },
    { recognition, decisions: [decision, decision] },
  ]) {
    const api = createHttpApi("/api/v1", async (url) => json(String(url).endsWith("/catalog") ? catalog : body));
    await assert.rejects(api.getRequest("r"), /Некорректный ответ/);
  }
});

test("catalog failure is retryable and inference aborts after at most 60 seconds", async (t) => {
  let catalogs = 0;
  const api = createHttpApi("/api/v1", async (url, init) => {
    if (String(url).endsWith("/catalog")) return ++catalogs === 1 ? new Response("private", { status: 503 }) : json(catalog);
    return new Promise<Response>((_resolve, reject) => {
      init!.signal!.addEventListener("abort", () => reject(new Error("aborted")), { once: true });
    });
  });
  await assert.rejects(api.getCatalog());
  await api.getCatalog();
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const operation = api.identify({ exampleId: "ex", box });
  const rejected = assert.rejects(operation, /не успел ответить/);
  // Дать запросу дойти до fetch: каталог и проверка снимка — несколько микрозадач.
  for (let i = 0; i < 5; i++) await Promise.resolve();
  t.mock.timers.tick(60000);
  await rejected;
});

test("catalog accepts reserve sources without page/licenseUrl/file and an individual card", async () => {
  const reserveSource = { author: "Оренбургский заповедник", license: "Фото предоставлены для хакатона, только демонстрация", page: null, licenseUrl: null };
  const ref = { id: "r1", image: "/v1/media/r1.jpg", thumb: "/v1/media/r1-t.jpg", view: "бок", side: "left", source: reserveSource };
  const individual = {
    id: "a", code: "01", name: "A", sex: null,
    card: { sex: "кобыла", birthDate: "2010-05-12", sire: "Буран", dam: null, origin: "Аскания-Нова", keeping: "вольное", sources: ["Племкнига"] },
    references: [ref],
  };
  const api = createHttpApi("/api/v1", async () => json({ ...catalog, individuals: [individual] }));
  const result = (await api.getCatalog()).individuals[0]!;
  assert.deepEqual(result.references[0]!.source, { file: null, page: null, author: reserveSource.author, license: reserveSource.license, licenseUrl: null });
  assert.equal(result.born, null);
  assert.equal(result.sex, null);
  assert.deepEqual(result.card, { sex: "кобыла", birthDate: "2010-05-12", sire: "Буран", dam: null, origin: "Аскания-Нова", keeping: "вольное" });

  for (const bad of [
    { ...individual, card: "кобыла" },
    { ...individual, card: { ...individual.card, sire: { name: "x" } } },
    { ...individual, references: [{ ...ref, source: { ...reserveSource, page: "javascript:alert(1)" } }] },
    { ...individual, references: [{ ...ref, source: { ...reserveSource, author: {} } }] },
  ]) {
    await assert.rejects(createHttpApi("/api/v1", async () => json({ ...catalog, individuals: [bad] })).getCatalog(), /Некорректный ответ/);
  }
});

test("catalog mutations return short job acceptance; visitors see only aggregated worker counts", async () => {
  const key = crypto.randomUUID();
  const jobId = "a".repeat(32);
  const progress = { state: "running", phase: "embedding", completed: 1, total: 3, percent: 33, error: null, revision: 1 };
  const api = createHttpApi("/api/v1", async (url, init) => {
    const headers = new Headers(init?.headers);
    if (String(url).endsWith("/catalog/jobs")) {
      assert.equal(headers.has("X-Operator-Code"), false);
      return json({ ...progress, requestId: "private", operator: "private" });
    }
    assert.equal(String(url), "/api/v1/individuals/a/photos");
    assert.equal(headers.get("X-Operator-Code"), "test-operator");
    assert.equal(headers.get("Idempotency-Key"), key);
    assert.deepEqual(JSON.parse(String(init?.body)), { requestIds: ["r"], publishPhotos: false, channel: "web" });
    return json({ jobId }, 202);
  });
  assert.deepEqual(await api.catalogAction!({ kind: "append", individualId: "a", requestIds: ["r"], publishPhotos: false,
    operatorCode: "test-operator", idempotencyKey: key }), { jobId });
  assert.deepEqual(await api.getCatalogProgress!(), progress);
});

test("historical IDs remain readable after exclusion; active catalogue may be empty or have no public photos", async () => {
  for (const individuals of [[], [{ ...catalog.individuals[0], id: "b", references: [] }]]) {
    const historicalIndividuals = [{ id: "a", name: "A", code: "01" }];
    const api = createHttpApi("/api/v1", async (url) => json(String(url).endsWith("/catalog") ? { ...catalog, individuals }
      : { recognition, decisions: [decision], historicalIndividuals }));
    assert.equal((await api.getCatalog()).individuals.length, individuals.length);
    assert.deepEqual(await api.getRequest("r"), { recognition, decisions: [decision], historicalIndividuals });
  }
});
