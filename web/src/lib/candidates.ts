import type { Candidate, Reference, Side } from "../types.ts";

export const MAX_CANDIDATES = 3;

/** По убыванию confidence; при равенстве сохраняется порядок сервиса. Не больше трёх. */
export function sortCandidates(candidates: readonly Candidate[]): Candidate[] {
  return candidates
    .map((candidate, index) => ({ candidate, index }))
    .sort((a, b) => b.candidate.confidence - a.candidate.confidence || a.index - b.index)
    .slice(0, MAX_CANDIDATES)
    .map(({ candidate }) => candidate);
}

/** Уверенность целыми процентами через неразрывный пробел: «87 %»; меньше половины процента — «<1 %». */
export function formatConfidence(confidence: number): string {
  const value = Math.min(1, Math.max(0, confidence));
  if (value > 0 && value < 0.005) return "<1 %";
  return `${Math.round(value * 100)} %`;
}

export const SIDE_LABELS: Record<Side, string> = {
  left: "левый бок",
  right: "правый бок",
  unknown: "ракурс не определён",
};

/**
 * Эталоны для сверки со снимком. Известен бок снимка и есть эталоны этого бока —
 * сначала они, затем эталоны без метки бока. Иначе показываем все; отсутствие
 * метки не означает, что на фото другой бок.
 */
export function referencesForSide(references: readonly Reference[], side: Side): { references: Reference[]; onlyOtherSide: boolean } {
  if (side !== "unknown" && references.some((ref) => ref.side === side)) {
    return {
      references: [...references.filter((ref) => ref.side === side), ...references.filter((ref) => ref.side === "unknown")],
      onlyOtherSide: false,
    };
  }
  return {
    references: [...references],
    onlyOtherSide: side !== "unknown" && references.length > 0 && references.every((ref) => ref.side !== "unknown" && ref.side !== side),
  };
}

/** Подпись эталона: бок, если он известен, иначе ракурс словами («анфас», «голова»). */
export const referenceCaption = (ref: Reference): string => (ref.side === "unknown" ? ref.view : SIDE_LABELS[ref.side]);
