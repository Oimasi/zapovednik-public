// Демо-реализация контракта Api v2: без модели и без сервера.
// Каталог и проверочные примеры — из demo/manifest.json. Лошади на примерах —
// заранее размеченные рамки с условным демо-контуром; на своём фото демо лошадей
// не ищет (рамка вручную). Ответ для своего фото детерминирован по пикселям рамки,
// проценты — демонстрационные, не калиброванная вероятность модели.
// Решения пишутся append-only. Используется только без VITE_API_BASE.

import type {
  Api, Box, Catalog, Decision, DemoAnswer, DetectInput, Detection, Example,
  IdentifyInput, Instance, Point, Recognition, SaveDecisionInput, Side,
} from "../types.ts";
import { isUnitBox, sameBox, validateBox } from "../lib/box.ts";
import { MAX_CANDIDATES, sortCandidates } from "../lib/candidates.ts";
import { ApiError } from "../lib/errors.ts";

type DemoOperation = "detect" | "identify" | "save" | "read";
type FailingOperation = "detect" | "identify" | "save";

export interface DemoStore {
  requests: Record<string, Recognition & { channel: "web"; source: { kind: "example"; exampleId: string } | { kind: "upload" } }>;
  decisions: Decision[];
}

export interface DemoStorage {
  read(): DemoStore;
  /** true — записано в постоянное хранилище. */
  write(store: DemoStore): boolean;
}

export interface DemoOptions {
  loadCatalog: () => Promise<Catalog>;
  storage: DemoStorage;
  /** Подпись области своего фото для детерминированного демо-ответа. */
  signRegion: (image: HTMLImageElement, box: Box) => number;
  /** Имитация сетевой задержки. */
  wait?: (operation: DemoOperation) => Promise<void>;
  /** Операции, первая попытка которых должна упасть (проверка состояний ошибки). */
  failOnce?: Iterable<FailingOperation>;
  now?: () => Date;
  uuid?: () => string;
}

export function emptyStore(): DemoStore {
  return { requests: {}, decisions: [] };
}

/** Стабильный порядок особей для одной и той же подписи. */
export function rankBySignature(ids: readonly string[], signature: number): string[] {
  return ids
    .map((id, index) => ({ id, score: Math.imul(signature ^ Math.imul(index + 1, 2654435761), 2246822519) >>> 0 }))
    .sort((a, b) => a.score - b.score)
    .map((entry) => entry.id);
}

/**
 * Демо-ответ по подписи: до трёх особей с убывающими долями. При малой доле
 * первой особи — подозрение, что особи нет в каталоге.
 */
export function answerBySignature(ids: readonly string[], signature: number): DemoAnswer {
  const ranked = rankBySignature(ids, signature).slice(0, MAX_CANDIDATES);
  const top = 0.32 + 0.6 * ((signature % 1000) / 1000);
  const second = Math.min(top * 0.85, (1 - top) * 0.55);
  const shares = [top, second, Math.min(second * 0.8, (1 - top - second) * 0.5)];
  const sides: Side[] = ["left", "right", "unknown"];
  return {
    side: sides[(signature >>> 10) % 3]!,
    candidates: ranked.map((individualId, i) => ({ individualId, confidence: Math.round(shares[i]! * 1000) / 1000 })),
    isNewSuspected: top < 0.5,
  };
}

/** Условный демо-контур: скруглённая фигура внутри рамки. Не результат сегментации. */
export function demoContour(box: Box, points = 24): Point[] {
  const cx = box.x + box.w / 2;
  const cy = box.y + box.h / 2;
  const rx = (box.w / 2) * 0.94;
  const ry = (box.h / 2) * 0.92;
  return Array.from({ length: points }, (_, i) => {
    const angle = (2 * Math.PI * i) / points;
    const cos = Math.cos(angle);
    const sin = Math.sin(angle);
    // Суперэллипс: ближе к силуэту корпуса, чем обычный эллипс.
    const x = cx + rx * Math.sign(cos) * Math.abs(cos) ** 0.6;
    const y = cy + ry * Math.sign(sin) * Math.abs(sin) ** 0.8;
    return [Math.round(x * 10000) / 10000, Math.round(y * 10000) / 10000] as Point;
  });
}

function exampleInstances(example: Example): Instance[] {
  return example.detections.map((box, index) => ({
    instanceId: `${example.id}-${index + 1}`,
    box,
    polygon: demoContour(box),
    score: Math.round((0.96 - index * 0.04) * 100) / 100,
  }));
}

/** Ровно один снимок: пример (image — его уже открытый кадр) или своё фото. */
function checkPhoto({ exampleId, file, image }: DetectInput) {
  if (exampleId !== undefined ? file !== undefined : !file && !image) {
    throw new ApiError("Выберите фото или один проверочный пример");
  }
}

export function createDemoApi(options: DemoOptions): Api {
  const { loadCatalog, storage, signRegion } = options;
  const wait = options.wait ?? (async () => {});
  const now = options.now ?? (() => new Date());
  const uuid = options.uuid ?? (() => crypto.randomUUID());
  const pendingFailures = new Set(options.failOnce ?? []);

  function failOnce(operation: FailingOperation) {
    if (pendingFailures.delete(operation)) throw new ApiError("Сервер не ответил", { retryable: true });
  }

  let catalogPromise: Promise<Catalog> | undefined;
  function getCatalog(): Promise<Catalog> {
    catalogPromise ??= loadCatalog().catch((error: unknown) => {
      catalogPromise = undefined;
      throw error instanceof ApiError ? error : new ApiError("Каталог недоступен", { retryable: true });
    });
    return catalogPromise;
  }

  function findExample(catalog: Catalog, exampleId: string): Example {
    const example = catalog.examples.find((item) => item.id === exampleId);
    if (!example) throw new ApiError("Проверочный пример не найден");
    return example;
  }

  async function detect(input: DetectInput): Promise<Detection> {
    checkPhoto(input);
    const catalog = await getCatalog();
    const example = input.exampleId !== undefined ? findExample(catalog, input.exampleId) : null;
    if (!input.image) throw new ApiError("Нет снимка для поиска лошадей");
    await wait("detect");
    failOnce("detect");
    return {
      imageW: input.image.naturalWidth,
      imageH: input.image.naturalHeight,
      // На своём фото демо не ищет лошадей: пустой список ведёт к рамке вручную.
      instances: example ? exampleInstances(example) : [],
    };
  }

  function exampleAnswer(catalog: Catalog, example: Example): DemoAnswer {
    const answer = example.answer;
    const ids = new Set(catalog.individuals.map((individual) => individual.id));
    if (!answer?.candidates.length || answer.candidates.some((c) => !ids.has(c.individualId))) {
      throw new ApiError("В локальном примере нет корректного демо-ответа");
    }
    return answer;
  }

  async function identify(input: IdentifyInput): Promise<Recognition> {
    const { exampleId, image, box, instanceId } = input;
    checkPhoto(input);
    if ((box === undefined) === (instanceId === undefined)) throw new ApiError("Выберите лошадь на снимке");
    if (box) validateBox(box);
    const catalog = await getCatalog();
    const example = exampleId !== undefined ? findExample(catalog, exampleId) : null;

    let target: Recognition["target"];
    if (instanceId !== undefined) {
      const instance = example ? exampleInstances(example).find((item) => item.instanceId === instanceId) : undefined;
      if (!instance) throw new ApiError("Лошадь на снимке не найдена. Выберите её заново");
      target = { box: instance.box, polygon: instance.polygon };
    } else {
      target = { box: box!, polygon: null };
    }
    await wait("identify");
    failOnce("identify");

    const ids = catalog.individuals.map((individual) => individual.id);
    let answer: DemoAnswer;
    if (example) {
      // Для другой лошади группового примера ответ отличается от сохранённого.
      answer = sameBox(example.detections[example.target], target.box)
        ? exampleAnswer(catalog, example)
        : answerBySignature(ids, Math.round((target.box.x + target.box.y * 7) * 1000));
    } else if (image) {
      answer = answerBySignature(ids, signRegion(image, target.box));
    } else {
      throw new ApiError("Нет снимка для распознавания");
    }

    const recognition: Recognition = {
      requestId: uuid(),
      createdAt: now().toISOString(),
      side: answer.side,
      candidates: sortCandidates(answer.candidates),
      isNewSuspected: answer.isNewSuspected,
      target,
    };
    const store = storage.read();
    store.requests[recognition.requestId] = {
      ...recognition,
      channel: "web",
      source: exampleId ? { kind: "example", exampleId } : { kind: "upload" },
    };
    storage.write(store);
    return recognition;
  }

  async function saveDecision({ requestId, type, individualId }: SaveDecisionInput) {
    if (!["confirm", "correct", "unknown"].includes(type)) throw new ApiError("Неизвестный тип решения");
    if (type !== "unknown" && !individualId) throw new ApiError("Не выбрана особь");
    const catalog = await getCatalog();
    if (type !== "unknown" && !catalog.individuals.some((item) => item.id === individualId)) {
      throw new ApiError("Такой особи нет в каталоге");
    }
    await wait("save");
    failOnce("save");

    const store = storage.read();
    if (!store.requests[requestId]) throw new ApiError("Запрос распознавания не найден");
    const decision: Decision = {
      decisionId: uuid(),
      requestId,
      type,
      individualId: type === "unknown" ? null : individualId,
      channel: "web",
      savedAt: now().toISOString(),
    };
    store.decisions.push(decision);
    const persistent = storage.write(store);
    return { ...decision, persistent };
  }

  async function getRequest(requestId: string) {
    await wait("read");
    const store = storage.read();
    const request = store.requests[requestId];
    if (!request || !isUnitBox(request.target?.box)) throw new ApiError("Запрос распознавания не найден");
    const { channel: _channel, source: _source, ...recognition } = request;
    return {
      recognition,
      decisions: store.decisions.filter((decision) => decision.requestId === requestId),
    };
  }

  return { getCatalog, detect, identify, saveDecision, getRequest };
}
