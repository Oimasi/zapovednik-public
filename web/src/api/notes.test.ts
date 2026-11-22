import { test } from "node:test";
import assert from "node:assert/strict";
import { createHttpApi } from "./http.ts";
import { deleteLocalNote, readLocalNotes, saveLocalNote } from "./notes.ts";

const key = "40688f38-4a0f-407d-8a5b-f552b3dfe1da";
const published = { id: key, text: "У водопоя <строка>", createdAt: "2026-11-22T13:00:00Z", canDelete: true };
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

test("local notes are separate across animal IDs and support editing and deleting", () => {
  const data = new Map<string, string>();
  const storage = { getItem: (key: string) => data.get(key) ?? null, setItem: (key: string, value: string) => { data.set(key, value); } };
  const [horseA] = saveLocalNote(storage, "a", "  Первая  ");
  assert.equal(horseA!.text, "Первая");
  saveLocalNote(storage, "b", "Вторая");
  saveLocalNote(storage, "a", "Поправка", horseA!.id);
  assert.deepEqual(readLocalNotes(storage, "a"), [{ ...horseA, text: "Поправка" }]);
  assert.equal(readLocalNotes(storage, "b")[0]!.text, "Вторая");
  assert.throws(() => saveLocalNote(storage, "b", "Не та лошадь", horseA!.id));
  deleteLocalNote(storage, "a", horseA!.id);
  assert.deepEqual(readLocalNotes(storage, "a"), []);
  assert.equal(readLocalNotes(storage, "b").length, 1);
  assert.throws(() => saveLocalNote(storage, "a", " \n"));
  assert.throws(() => saveLocalNote({ ...storage, setItem: () => { throw new Error("blocked"); } }, "a", "Не сохранено"));
});

test("shared notes use only the catalog ID, explicit public text and same-origin credentials", async () => {
  const calls: Array<[string, RequestInit | undefined]> = [];
  const api = createHttpApi("/api/v1", async (url, init) => {
    calls.push([String(url), init]);
    if (init?.method === "POST") return json(published, 201);
    if (init?.method === "DELETE") return json({ deleted: true });
    return json({ notes: [published] });
  });
  assert.deepEqual(await api.listHorseNotes("horse-1"), [published]);
  assert.deepEqual(await api.publishHorseNote("horse-1", published.text, key), published);
  await api.deleteHorseNote("horse-1", key);
  assert.deepEqual(calls.map(([url]) => url), ["/api/v1/catalog/horse-1/notes", "/api/v1/catalog/horse-1/notes", `/api/v1/catalog/horse-1/notes/${key}`]);
  assert.ok(calls.every(([, init]) => init?.credentials === "same-origin" && !new Headers(init.headers).has("Authorization")));
  assert.deepEqual(JSON.parse(String(calls[1]![1]?.body)), { text: published.text });
  assert.equal(new Headers(calls[1]![1]?.headers).get("Idempotency-Key"), key);
  assert.equal(calls[2]![1]?.body, undefined);
});

test("notes reject malformed input, unsafe responses and failed publishing", async () => {
  const api = createHttpApi("/api/v1", async () => json({ error: { message: "internal detail" } }, 503));
  await assert.rejects(api.publishHorseNote("a", " ", key), /600/);
  await assert.rejects(api.listHorseNotes("wrong/id"));
  await assert.rejects(api.publishHorseNote("a", published.text, key), /временно недоступен/);
  for (const notes of [[published, published], [Array(601).fill("я").join("")], [{ ...published, canDelete: "true" }]]) {
    const broken = createHttpApi("/api/v1", async () => json({ notes }));
    await assert.rejects(broken.listHorseNotes("a"), /Некорректный ответ/);
  }
});
