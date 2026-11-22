import type { Api, Box, Catalog, Decision, Detection, Example, Individual, IndividualCard, Photo, PhotoInput, Point, Recognition, Reference, Side } from "../types.ts";
import { isUnitBox, isUnitPolygon, validateBox } from "../lib/box.ts";
import { MAX_CANDIDATES, sortCandidates } from "../lib/candidates.ts";
import { ApiError } from "../lib/errors.ts";
import { normalizeNote, NOTE_ID, NOTES_LIST_LIMIT, type HorseNotesApi, type SharedNote } from "./notes.ts";

function invalid(): never {
  throw new ApiError("Некорректный ответ сервера. Попробуйте ещё раз", { retryable: true });
}

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) invalid();
  return value as Record<string, unknown>;
}

function text(value: unknown): string {
  if (typeof value !== "string" || value.length > 4096) invalid();
  return value;
}

function id(value: unknown): string {
  const result = text(value);
  if (!/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$/.test(result)) invalid();
  return result;
}

function date(value: unknown): string {
  const result = text(value);
  if (!Number.isFinite(Date.parse(result))) invalid();
  return result;
}

function list(value: unknown, max = 1000): unknown[] {
  if (!Array.isArray(value) || value.length > max) invalid();
  return value;
}

function unique(values: string[]): string[] {
  if (new Set(values).size !== values.length) invalid();
  return values;
}

/** Строка или явное отсутствие значения (null / нет поля). */
function optionalText(value: unknown): string | null {
  return value === null || value === undefined ? null : text(value);
}

/** Карточка особи: известные поля — строки (числа приводятся к строке), остальное игнорируется. */
function card(value: unknown): IndividualCard | null {
  if (value === null || value === undefined) return null;
  const c = record(value);
  const field = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? String(v) : optionalText(v));
  return { sex: field(c.sex), birthDate: field(c.birthDate), sire: field(c.sire), dam: field(c.dam), origin: field(c.origin), keeping: field(c.keeping) };
}

function side(value: unknown): Side {
  if (value !== "left" && value !== "right" && value !== "unknown") invalid();
  return value;
}

/** Число в [0, 1]: confidence и score. */
function unit(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0 || value > 1) invalid();
  return value;
}

function box(value: unknown): Box {
  if (!isUnitBox(value)) invalid();
  return { x: value.x, y: value.y, w: value.w, h: value.h };
}

function polygon(value: unknown): Point[] | null {
  if (value === null) return null;
  if (!isUnitPolygon(value)) invalid();
  return value.map(([x, y]) => [x, y]);
}

function pixels(value: unknown): number {
  if (!Number.isInteger(value) || (value as number) < 1 || (value as number) > 100000) invalid();
  return value as number;
}

/** Only same-origin API paths: server credentials never belong in this client. */
export function createHttpApi(base: string, fetcher: typeof fetch = fetch): Api & HorseNotesApi {
  if (!/^\/(?!\/)[a-zA-Z0-9/_-]+$/.test(base)) throw new ApiError("Неверный адрес API");
  base = base.replace(/\/$/, "");

  async function request(path: string, init: RequestInit = {}, timeout = 15000): Promise<unknown> {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    try {
      const response = await fetcher(`${base}${path}`, { ...init, credentials: "same-origin", signal: controller.signal });
      if (!response.ok) {
        const notes = path.startsWith("/catalog/");
        const messages: Record<number, string> = {
          401: "Сессия недоступна. Обновите страницу",
          403: notes ? "Нет доступа к этому запросу" : "Нет доступа: проверьте код сотрудника",
          404: notes ? "Лошадь или заметка недоступна." : "Запрос или пример не найден",
          409: notes ? "Эта попытка публикации не совпадает с предыдущей." : "Решение не совпадает с предыдущей попыткой. Обновите страницу",
          413: notes ? "Текст заметки слишком большой." : "Снимок слишком большой",
          422: "Не удалось обработать данные. Проверьте снимок и выбранную область",
          429: "Слишком много запросов. Подождите и повторите",
          507: notes ? "Не хватает места для сохранения заметки. Повторите позже." : "Сервис временно недоступен. Повторите попытку",
        };
        throw new ApiError(messages[response.status] ?? "Сервис временно недоступен. Повторите попытку", { retryable: response.status >= 500 || response.status === 429 });
      }
      try { return await response.json(); } catch { invalid(); }
    } catch (error) {
      if (error instanceof ApiError) throw error;
      throw new ApiError(controller.signal.aborted ? "Сервер не успел ответить. Повторите попытку" : "Сервер не ответил. Проверьте соединение и повторите", { retryable: true });
    } finally {
      clearTimeout(timer);
    }
  }

  function url(value: unknown): string {
    const path = text(value);
    if (path.startsWith("/v1/")) return `${base}${path.slice(3)}`;
    if (/^\/(?!\/)/.test(path) && !path.includes("\\")) return path;
    try { if (new URL(path).protocol === "https:") return path; } catch { /* rejected below */ }
    return invalid();
  }

  function photo(value: unknown): Photo {
    const p = record(value);
    const s = record(p.source);
    return { id: id(p.id), image: url(p.image), thumb: url(p.thumb), source: {
      file: optionalText(s.file), page: sourceUrl(s.page), author: text(s.author), license: text(s.license), licenseUrl: sourceUrl(s.licenseUrl),
    } };
  }

  /** Ссылка на страницу или лицензию; отсутствие — null, ссылка тогда не рисуется. */
  function sourceUrl(value: unknown): string | null {
    if (value === null || value === undefined) return null;
    const link = text(value);
    try { if (["http:", "https:"].includes(new URL(link).protocol)) return link; } catch { /* rejected below */ }
    return invalid();
  }

  let catalogPromise: Promise<Catalog> | undefined;
  function getCatalog(): Promise<Catalog> {
    catalogPromise ??= request("/catalog").then((value) => {
      const c = record(value);
      const individuals: Individual[] = list(c.individuals).map((value) => {
        const i = record(value);
        const born = i.born ?? null;
        if (born !== null && (!Number.isInteger(born) || (born as number) < 1900 || (born as number) > 2200)) invalid();
        const references: Reference[] = list(i.references, 100).map((value) => ({ ...photo(value), view: text(record(value).view), side: side(record(value).side) }));
        if (!references.length) invalid();
        unique(references.map((r) => r.id));
        return { id: id(i.id), code: text(i.code), name: text(i.name), sex: optionalText(i.sex), born: born as number | null, card: card(i.card), references };
      });
      if (!individuals.length) invalid();
      unique(individuals.map((i) => i.id));
      const examples: Example[] = list(c.examples, 100).map((value) => {
        const e = record(value);
        const detections = list(e.detections, 100).map((box) => {
          try { validateBox(box); } catch { invalid(); }
          return { x: box.x, y: box.y, w: box.w, h: box.h };
        });
        if (!Number.isInteger(e.target) || (e.target as number) < 0 || (e.target as number) >= detections.length) invalid();
        // Intentionally omit answer even if an incorrectly configured server sends it.
        return { ...photo(value), title: text(e.title), detections, target: e.target as number };
      });
      unique(examples.map((e) => e.id));
      return { note: text(c.note), demo: c.demo !== false, individuals, examples };
    }).catch((error: unknown) => { catalogPromise = undefined; throw error; });
    return catalogPromise;
  }

  function recognition(value: unknown, catalog: Catalog): Recognition {
    const r = record(value);
    const candidates = list(r.candidates, MAX_CANDIDATES).map((value) => {
      const c = record(value);
      return { individualId: id(c.individualId), confidence: unit(c.confidence) };
    });
    unique(candidates.map((c) => c.individualId));
    if (candidates.some((c) => !catalog.individuals.some((i) => i.id === c.individualId))) invalid();
    if (typeof r.isNewSuspected !== "boolean") invalid();
    const target = record(r.target);
    return {
      requestId: id(r.requestId),
      createdAt: date(r.createdAt),
      side: side(r.side),
      candidates: sortCandidates(candidates),
      isNewSuspected: r.isNewSuspected,
      target: { box: box(target.box), polygon: polygon(target.polygon) },
    };
  }

  function detection(value: unknown): Detection {
    const d = record(value);
    const instances = list(d.instances, 100).map((value) => {
      const i = record(value);
      return { instanceId: id(i.instanceId), box: box(i.box), polygon: polygon(i.polygon), score: unit(i.score) };
    });
    unique(instances.map((i) => i.instanceId));
    return { imageW: pixels(d.imageW), imageH: pixels(d.imageH), instances };
  }

  /** Ровно один снимок: исходный файл или ID проверочного примера. */
  async function photoBody({ exampleId, file }: PhotoInput): Promise<{ body: FormData; catalog: Catalog }> {
    if ((exampleId !== undefined) === (file !== undefined)) throw new ApiError("Выберите фото или один проверочный пример");
    const catalog = await getCatalog();
    const body = new FormData();
    if (exampleId !== undefined) {
      if (!catalog.examples.some((e) => e.id === exampleId)) throw new ApiError("Проверочный пример не найден");
      body.set("exampleId", exampleId);
    } else if (file instanceof File) {
      if (!file.size || file.size > 20 * 1024 * 1024 || !["image/jpeg", "image/png", "image/webp"].includes(file.type)) throw new ApiError("Выберите JPEG, PNG или WebP не больше 20 МБ");
      body.set("file", file, "photo");
    } else throw new ApiError("Нет снимка для распознавания");
    return { body, catalog };
  }

  function decision(value: unknown, requestId: string, catalog: Catalog): Decision {
    const d = record(value);
    if (d.requestId !== requestId || d.channel !== "web" || !["confirm", "correct", "unknown"].includes(String(d.type))) invalid();
    if (d.type === "unknown" ? d.individualId !== null : !catalog.individuals.some((i) => i.id === d.individualId)) invalid();
    return { decisionId: id(d.decisionId), requestId, type: d.type as Decision["type"], individualId: d.individualId as string | null, channel: "web", savedAt: date(d.savedAt) };
  }

  const notesPath = (horseId: string) => `/catalog/${id(horseId)}/notes`;
  function sharedNote(value: unknown): SharedNote {
    const note = record(value);
    const key = id(note.id);
    const body = text(note.text);
    if (!NOTE_ID.test(key) || typeof note.canDelete !== "boolean") invalid();
    try { if (normalizeNote(body) !== body) invalid(); } catch { invalid(); }
    return { id: key, text: body, createdAt: date(note.createdAt), canDelete: note.canDelete };
  }

  return {
    getCatalog,
    async listHorseNotes(horseId) {
      const notes = list(record(await request(notesPath(horseId))).notes, NOTES_LIST_LIMIT).map(sharedNote);
      unique(notes.map((note) => note.id));
      return notes;
    },
    async publishHorseNote(horseId, draft, key) {
      if (!NOTE_ID.test(key)) invalid();
      const text = normalizeNote(draft);
      const note = sharedNote(await request(notesPath(horseId), { method: "POST",
        headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify({ text }) }));
      if (note.id !== key || note.text !== text || !note.canDelete) invalid();
      return note;
    },
    async deleteHorseNote(horseId, noteId) {
      if (!NOTE_ID.test(noteId)) invalid();
      const result = record(await request(`${notesPath(horseId)}/${noteId}`, { method: "DELETE" }));
      if (result.deleted !== true) invalid();
    },
    async detect(input) {
      const { body } = await photoBody(input);
      return detection(await request("/detect", { method: "POST", body }, 60000));
    },
    async identify(input) {
      const { box: target, instanceId } = input;
      if ((target === undefined) === (instanceId === undefined)) throw new ApiError("Выберите лошадь на снимке");
      if (target !== undefined) validateBox(target);
      else id(instanceId);
      const { body, catalog } = await photoBody(input);
      if (target !== undefined) body.set("box", JSON.stringify(target));
      else body.set("instanceId", instanceId!);
      body.set("channel", "web");
      return recognition(await request("/identify", { method: "POST", body }, 60000), catalog);
    },
    async saveDecision({ requestId, type, individualId, idempotencyKey }) {
      id(requestId);
      const catalog = await getCatalog();
      if (!["confirm", "correct", "unknown"].includes(type) || (type === "unknown" ? individualId !== null : !catalog.individuals.some((i) => i.id === individualId))) throw new ApiError("Выберите особь или «неизвестно»");
      if (!idempotencyKey || !/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(idempotencyKey)) throw new ApiError("Не удалось подготовить сохранение. Повторите действие");
      const value = await request(`/requests/${requestId}/decisions`, { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": idempotencyKey }, body: JSON.stringify({ type, individualId, channel: "web" }) });
      const saved = decision(value, requestId, catalog);
      if (record(value).persistent !== true || saved.type !== type || saved.individualId !== individualId) invalid();
      return { ...saved, persistent: true };
    },
    async registerIndividual({ name, requestIds, operatorCode }) {
      requestIds.forEach(id);
      if (!/^[\x21-\x7e]{1,128}$/.test(operatorCode)) throw new ApiError("Введите код сотрудника");
      const value = record(await request("/individuals", { method: "POST", headers: { "Content-Type": "application/json", "X-Operator-Code": operatorCode }, body: JSON.stringify({ name, requestIds, channel: "web" }) }, 150000));
      const individualId = id(record(value.individual).id);
      const warnings = list(value.warnings ?? [], 20).map(text);
      catalogPromise = undefined; // новая особь должна появиться в каталоге и в кандидатах
      const catalog = await getCatalog();
      if (!catalog.individuals.some((i) => i.id === individualId)) invalid();
      return { individualId, warnings, catalog };
    },
    async getRequest(requestId) {
      id(requestId);
      const catalog = await getCatalog();
      const value = record(await request(`/requests/${requestId}`));
      const original = recognition(value.recognition, catalog);
      if (original.requestId !== requestId) invalid();
      const decisions = list(value.decisions, 10000).map((d) => decision(d, requestId, catalog));
      unique(decisions.map((d) => d.decisionId));
      return { recognition: original, decisions };
    },
  };
}
