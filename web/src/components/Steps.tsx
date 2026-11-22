import { Icon } from "./Icon.tsx";

interface Props {
  /** Индекс текущего шага: 0 — снимок, 1 — лошадь, 2 — решение. */
  current: number;
  /** Решение сохранено: все шаги пройдены. */
  complete: boolean;
  /** Возврат к пройденному шагу. */
  onBack: (step: number) => void;
}

const STEPS = ["Снимок", "Лошадь", "Решение"];

/** Где посетитель в цикле; к пройденным шагам можно вернуться. */
export function Steps({ current, complete, onBack }: Props) {
  return (
    <nav className="steps" aria-label="Шаги">
      <ol>
        {STEPS.map((label, index) => {
          const done = index < current || (complete && index === current);
          const isCurrent = index === current && !complete;
          const mark = (
            <span className="step-mark" aria-hidden="true">
              {done ? <Icon name="check" /> : index + 1}
            </span>
          );
          return (
            <li key={label} className={done ? "step is-done" : isCurrent ? "step is-current" : "step"}>
              {done && index < current ? (
                <button type="button" className="step-link" onClick={() => onBack(index)}>
                  {mark}<span>{label}</span>
                  <span className="visually-hidden">: вернуться к шагу</span>
                </button>
              ) : (
                <span className="step-link" aria-current={isCurrent ? "step" : undefined}>
                  {mark}<span>{label}</span>
                </span>
              )}
            </li>
          );
        })}
      </ol>
    </nav>
  );
}
