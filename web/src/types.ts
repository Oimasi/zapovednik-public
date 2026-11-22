/** Область на снимке в долях кадра (0…1). */
export interface Box {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** Точка контура [x, y] в долях кадра (0…1). */
export type Point = [number, number];

/** Ракурс: какой бок лошади виден на снимке. */
export type Side = "left" | "right" | "unknown";

/** Источник фото; page, licenseUrl и file могут отсутствовать (фото заповедника без страницы и лицензии). */
export interface PhotoSource {
  file: string | null;
  page: string | null;
  author: string;
  license: string;
  licenseUrl: string | null;
}

export interface Photo {
  id: string;
  image: string;
  thumb: string;
  source: PhotoSource;
}

export interface Reference extends Photo {
  /** Ракурс эталона словами: «бок», «анфас», «голова»… */
  view: string;
  /** Какой бок виден на эталоне; по нему эталоны сверяются со снимком. */
  side: Side;
}

export interface Individual {
  id: string;
  code: string;
  name: string;
  /** null — неизвестно. */
  sex: string | null;
  born: number | null;
  /** Карточка особи из реального каталога; null-поля не показываются. */
  card?: IndividualCard | null;
  references: Reference[];
}

export interface IndividualCard {
  sex: string | null;
  birthDate: string | null;
  sire: string | null;
  dam: string | null;
  origin: string | null;
  keeping: string | null;
}

export interface Example extends Photo {
  title: string;
  detections: Box[];
  /** Индекс заранее выбранной цели в detections. */
  target: number;
  /** Демо-ответ для заранее выбранной цели; только в локальном манифесте. */
  answer?: DemoAnswer;
}

export type DemoAnswer = Pick<Recognition, "side" | "candidates" | "isNewSuspected">;

export interface Catalog {
  note: string;
  /** true — демо-каталог без модели; false — настоящая модель (backend отдаёт поле demo). */
  demo: boolean;
  individuals: Individual[];
  examples: Example[];
}

/** Лошадь, найденная на снимке шагом detect. */
export interface Instance {
  /** Действителен только для того же снимка (того же файла или exampleId). */
  instanceId: string;
  box: Box;
  /** Контур в долях кадра; null, если детектор отдал только рамку. */
  polygon: Point[] | null;
  /** Уверенность детектора 0…1; в интерфейсе не показывается. */
  score: number;
}

export interface Detection {
  /** Размер исходного снимка в пикселях. */
  imageW: number;
  imageH: number;
  instances: Instance[];
}

export interface Candidate {
  individualId: string;
  /** Калиброванная вероятность 0…1. */
  confidence: number;
}

export interface Recognition {
  requestId: string;
  createdAt: string;
  /** Ракурс выбранной лошади на снимке. */
  side: Side;
  /** До трёх уникальных особей, по убыванию confidence. */
  candidates: Candidate[];
  /** Сервис подозревает, что особи нет в каталоге. */
  isNewSuspected: boolean;
  /** Лошадь, по которой искали: рамка и контур в долях кадра. */
  target: { box: Box; polygon: Point[] | null };
}

export type DecisionType = "confirm" | "correct" | "unknown";

export interface Decision {
  decisionId: string;
  requestId: string;
  type: DecisionType;
  individualId: string | null;
  channel: "web";
  savedAt: string;
}

export interface SavedDecision extends Decision {
  /** false — запись не попала в постоянное хранилище и пропадёт после перезагрузки. */
  persistent: boolean;
}

/** Снимок: ровно одно из exampleId и file; image — уже декодированный кадр (нужен демо-режиму). */
export interface PhotoInput {
  exampleId?: string;
  file?: File;
  image?: HTMLImageElement;
}

export type DetectInput = PhotoInput;

/** Цель: ровно одно из box (рамка вручную) и instanceId (лошадь из detect того же снимка). */
export interface IdentifyInput extends PhotoInput {
  box?: Box;
  instanceId?: string;
}

export interface SaveDecisionInput {
  requestId: string;
  type: DecisionType;
  individualId: string | null;
  /** Один UUID на действие, включая повторы после неизвестного результата. */
  idempotencyKey?: string;
}

/** Контракт связи интерфейса с backend; общий для демо-режима и будущего API. */
export interface Api {
  getCatalog(): Promise<Catalog>;
  detect(input: DetectInput): Promise<Detection>;
  identify(input: IdentifyInput): Promise<Recognition>;
  saveDecision(input: SaveDecisionInput): Promise<SavedDecision>;
  getRequest(requestId: string): Promise<{ recognition: Recognition; decisions: Decision[] }>;
  /** Новая особь из 3–10 уже распознанных фото (только общий backend с моделью). */
  registerIndividual?(input: { name: string; requestIds: string[]; operatorCode: string }): Promise<{ individualId: string; warnings: string[]; catalog: Catalog }>;
}
