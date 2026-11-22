import { useState } from "react";
import { api } from "../api/index.ts";
import { errorText } from "../lib/errors.ts";
import type { CatalogAction, CatalogProgress, IndividualLabel } from "../types.ts";

const PHASE: Record<NonNullable<CatalogProgress["phase"]>, string> = {
  queued: "Обновление в очереди",
  waiting_device: "Ожидает вычислений",
  embedding: "Обработка снимков",
  training: "Дообучение",
  validation: "Проверка обновления",
  ready: "Применение обновления",
  completed: "Каталог обновлён",
  failed: "Не удалось обновить каталог",
  unreachable: "Связь с обработчиком прервалась. Восстанавливаем…",
};

export function CatalogJobStatus({ value, disconnected }: { value: CatalogProgress | null; disconnected: boolean }) {
  const phase = value?.phase;
  return <section className="catalog-job" aria-label="Обновление каталога" hidden={!phase && !disconnected}>
    <strong role="status">{disconnected ? "Не удалось получить текущий прогресс" : phase && PHASE[phase]}</strong>
    {!disconnected && value && value.percent !== null && value.state !== "failed" && <>
      <progress max={100} value={value.percent} aria-label="Прогресс обновления каталога" />
      <span>{value.percent} %</span>
    </>}
    {value?.error && <p>{value.error}</p>}
  </section>;
}

export function OperatorCode({ code, onCode, disabled }: { code: string; onCode: (code: string) => void; disabled: boolean }) {
  return <label className="newind-label"><span>Код сотрудника</span>
    <input type="password" required autoComplete="off" maxLength={128} value={code} onChange={(e) => onCode(e.target.value)} disabled={disabled} />
  </label>;
}

type NamedIndividual = Pick<IndividualLabel, "id" | "name">;

export function CatalogOperations({ individuals, code, onCode, onSubmit, busy, progress }: {
  individuals: NamedIndividual[];
  code: string;
  onCode: (code: string) => void;
  onSubmit: (action: CatalogAction) => Promise<boolean>;
  busy: boolean;
  progress: CatalogProgress;
}) {
  const [archived, setArchived] = useState<NamedIndividual[] | null>(null);
  const [operation, setOperation] = useState<"exclude" | "restore">("exclude");
  const [selected, setSelected] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [reading, setReading] = useState(false);
  const [error, setError] = useState("");
  const options = operation === "exclude" ? individuals : archived ?? [];
  const individual = options.find((i) => i.id === selected);
  const catalogBusy = progress.state !== "idle" && progress.state !== "completed" && progress.state !== "failed";

  async function loadArchive() {
    if (!api.getArchivedIndividuals || !code.trim() || reading) return;
    setReading(true); setError(""); setArchived(null);
    try { setArchived(await api.getArchivedIndividuals(code.trim())); }
    catch (e) { setError(errorText(e)); }
    finally { setReading(false); }
  }

  async function apply() {
    if (!individual || confirmation.trim() !== individual.name) { setError("Введите точную кличку выбранной лошади."); return; }
    setError("");
    if (await onSubmit({ kind: operation, individualId: individual.id, name: confirmation.trim() })) {
      setSelected(""); setConfirmation(""); setArchived(null);
    }
  }

  return <details className="newind catalog-controls">
    <summary>Управление каталогом</summary>
    <form className="newind-form" onSubmit={(e) => { e.preventDefault(); void apply(); }}>
      <OperatorCode code={code} onCode={(v) => { onCode(v); setArchived(null); }} disabled={busy || reading} />
      <label className="newind-label"><span>Действие</span><select value={operation} disabled={busy} onChange={(e) => {
        setOperation(e.target.value === "restore" ? "restore" : "exclude"); setSelected(""); setConfirmation(""); setError("");
      }}><option value="exclude">Исключить особь</option><option value="restore">Вернуть из архива</option></select></label>
      <p className="newind-count">Исключённая особь не участвует в поиске. Исходные фото и история остаются сохранены.</p>
      {operation === "restore" && <button className="btn btn-line btn-sm" type="button" disabled={busy || reading || !code.trim()} onClick={() => void loadArchive()}>
        {reading ? "Загружаем архив…" : "Показать архив"}
      </button>}
      {operation === "restore" && archived?.length === 0 && <p className="newind-count">В архиве нет особей.</p>}
      {options.length > 0 && <>
        <label className="newind-label"><span>Особь</span><select required value={individual ? selected : ""} disabled={busy} onChange={(e) => {
          setSelected(e.target.value); setConfirmation(""); setError("");
        }}><option value="">Выберите лошадь</option>
          {options.map((i) => <option value={i.id} key={i.id}>{i.name}</option>)}
        </select></label>
        <label className="newind-label"><span>Для подтверждения введите кличку{individual && `: ${individual.name}`}</span>
          <input required value={confirmation} onChange={(e) => setConfirmation(e.target.value)} disabled={busy} />
        </label>
        <button className="btn btn-line btn-sm" type="submit" disabled={busy || catalogBusy}>{operation === "exclude" ? "Исключить из каталога" : "Вернуть в каталог"}</button>
      </>}
      <button className="btn btn-quiet btn-sm" type="button" disabled={busy || catalogBusy || !code.trim()}
        onClick={() => void onSubmit({ kind: "retrain" })}>Запустить дообучение</button>
      {progress.state === "failed" && <button className="btn btn-line btn-sm" type="button" disabled={busy || !code.trim()}
        onClick={() => void onSubmit({ kind: "retry" })}>Повторить обновление</button>}
      {error && <p role="alert" className="newind-error">{error}</p>}
    </form>
  </details>;
}
