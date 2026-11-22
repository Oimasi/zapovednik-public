import type { Decision, DecisionType, IndividualLabel, Recognition } from "../types.ts";
import { formatConfidence } from "../lib/candidates.ts";
import { formatTime } from "../lib/format.ts";
import { Icon } from "./Icon.tsx";

const MARKS: Record<DecisionType, string> = {
  confirm: "подтверждено",
  correct: "исправлено",
  unknown: "неизвестно",
};

interface Props {
  recognition: Recognition;
  decisions: Decision[];
  byId: Map<string, IndividualLabel>;
  freshId: string | null;
  saveError: string | null;
  onRetry: () => void;
}

/** Стопка этикеток: определение сервиса и решения специалиста поверх него. */
export function Slips({ recognition, decisions, byId, freshId, saveError, onRetry }: Props) {
  const [top, ...rest] = recognition.candidates
    .map((candidate) => ({ ind: byId.get(candidate.individualId), confidence: candidate.confidence }))
    .filter((entry) => entry.ind !== undefined);
  const lastIndex = decisions.length - 1;

  return (
    <div className="slips">
      <div className="slip">
        <div className="slip-row">
          <span className="slip-label">Определение сервиса</span>
          <span className="slip-label">{formatTime(recognition.createdAt)}</span>
        </div>
        <div className="slip-row">
          <span className="slip-name">{top ? `${top.ind!.name}, ID ${top.ind!.code}` : "Похожих особей не найдено"}</span>
          {top && <span className="slip-conf">{formatConfidence(top.confidence)}</span>}
        </div>
        {rest.length > 0 && (
          <p className="slip-more">Также похожи: {rest.map((entry) => `${entry.ind!.name} (${formatConfidence(entry.confidence)})`).join(", ")}</p>
        )}
        {recognition.isNewSuspected && <p className="slip-more">Возможно, особи нет в каталоге</p>}
      </div>

      {decisions.map((decision, index) => {
        const ind = decision.individualId ? byId.get(decision.individualId) : undefined;
        const superseded = index < lastIndex;
        const className = ["slip slip-human", superseded && "is-superseded", decision.decisionId === freshId && "is-new"]
          .filter(Boolean).join(" ");
        return (
          <div key={decision.decisionId} className={className}>
            <div className="slip-row">
              <span className="slip-label">{superseded ? "Прежнее решение специалиста" : "Решение специалиста"}</span>
              <span className="slip-label">{formatTime(decision.savedAt)}</span>
            </div>
            <div className="slip-row">
              <span className="slip-name">{ind ? `${ind.name}, ID ${ind.code}` : "Особь не определена"}</span>
              <span className="slip-mark">
                {decision.type !== "unknown" && <Icon name="check" />}
                {MARKS[decision.type]}
              </span>
            </div>
          </div>
        );
      })}

      {saveError && (
        <div className="slip slip-error" role="alert">
          <div className="slip-row">
            <p>Решение не сохранено: {saveError}. Выбор не потерян.</p>
            <button type="button" className="btn btn-ghost" onClick={onRetry}>
              <Icon name="retry" /><span>Повторить</span>
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
