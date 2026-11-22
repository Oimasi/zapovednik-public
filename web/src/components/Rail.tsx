import { useEffect, useRef, type ReactNode } from "react";
import type { Individual, Recognition } from "../types.ts";
import { Icon } from "./Icon.tsx";

interface DecisionProps {
  byId: Map<string, Individual>;
  recognition: Recognition;
  selectedId: string | null;
  decided: boolean;
  saving: boolean;
  status: string;
  freshId: string | null;
  /** Этикетки определения и решений. */
  slips: ReactNode;
  onDecide: () => void;
  onUnknown: () => void;
  onRestart: () => void;
  onRevise: () => void;
}

/** Колонка решения: этикетка сервиса, действие специалиста и его этикетка поверх. */
export function DecisionPanel(props: DecisionProps) {
  const { byId, recognition, selectedId, decided, saving, status, freshId, slips } = props;
  const nextRef = useRef<HTMLButtonElement>(null);

  // После успешного сохранения фокус — на следующее действие.
  useEffect(() => {
    if (freshId) nextRef.current?.focus({ preventScroll: true });
  }, [freshId]);

  const selected = selectedId ? byId.get(selectedId) : undefined;
  const isTop = selected && selected.id === recognition.candidates[0]?.individualId;
  const decideLabel = saving
    ? "Сохраняем…"
    : !selected ? "Выберите особь" : isTop ? `Подтвердить «${selected.name}»` : `Исправить на «${selected.name}»`;

  return (
    <div className="rail-decision">
      <h2 className="rail-title">Решение</h2>
      {/* Подзаголовок служит и строкой статуса: итог сохранения появляется на месте инструкции. */}
      <p className="rail-sub" role="status">
        {status || "Сверьте снимки и подтвердите особь."}
      </p>

      {slips}

      {decided ? (
        <div className="actions">
          <button ref={nextRef} type="button" className="btn btn-paper btn-block" onClick={props.onRestart}>
            <Icon name="upload" /><span>Следующее фото</span>
          </button>
          <button type="button" className="btn btn-line btn-block" onClick={props.onRevise}>Изменить решение</button>
        </div>
      ) : (
        <div className="actions">
          <button
            type="button"
            className={saving ? "btn btn-stamp btn-block is-busy" : "btn btn-stamp btn-block"}
            onClick={props.onDecide}
            disabled={!selected || saving}
          >
            <Icon name="check" /><span>{decideLabel}</span>
          </button>
          <button type="button" className="btn btn-line btn-block" disabled={saving} onClick={props.onUnknown}>
            Неизвестная особь
          </button>
        </div>
      )}
    </div>
  );
}
