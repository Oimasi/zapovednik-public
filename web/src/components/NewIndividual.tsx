import { useState } from "react";
import type { Catalog } from "../types.ts";
import { api } from "../api/index.ts";
import { errorText } from "../lib/errors.ts";

export interface DraftPhoto {
  requestId: string;
  /** Маленькая вырезка лошади (data URL) — только для показа в черновике. */
  thumb: string;
}

const KEY = "cushki:new-individual-draft";
export const MIN_PHOTOS = 3;
export const MAX_PHOTOS = 10;

export function loadDraft(): DraftPhoto[] {
  try {
    const value = JSON.parse(localStorage.getItem(KEY) ?? "[]");
    return Array.isArray(value) ? value.filter((d) => typeof d?.requestId === "string" && typeof d?.thumb === "string").slice(0, MAX_PHOTOS) : [];
  } catch {
    return [];
  }
}

export function storeDraft(draft: DraftPhoto[]) {
  try { localStorage.setItem(KEY, JSON.stringify(draft)); } catch { /* черновик живёт до перезагрузки */ }
}

interface Props {
  draft: DraftPhoto[];
  currentRequestId: string | null;
  onAddCurrent: () => void;
  onRemove: (requestId: string) => void;
  onClear: () => void;
  onRegistered: (catalog: Catalog, individualId: string) => void;
}

/** Новая особь: человек копит 3–10 фото одной лошади (лучше с разных дней и с обоих боков) и даёт кличку. */
export function NewIndividual({ draft, currentRequestId, onAddCurrent, onRemove, onClear, onRegistered }: Props) {
  const [name, setName] = useState("");
  const [code, setCode] = useState(() => { try { return sessionStorage.getItem("cushki:operator") ?? ""; } catch { return ""; } });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<{ name: string; warnings: string[] } | null>(null);
  if (!api.registerIndividual) return null;
  const added = currentRequestId !== null && draft.some((d) => d.requestId === currentRequestId);
  const full = draft.length >= MAX_PHOTOS;

  async function register() {
    const clean = name.trim();
    if (!clean || !code.trim() || draft.length < MIN_PHOTOS || busy) return;
    try { sessionStorage.setItem("cushki:operator", code.trim()); } catch { /* только на эту вкладку */ }
    setBusy(true);
    setError(null);
    try {
      const result = await api.registerIndividual!({ name: clean, requestIds: draft.map((d) => d.requestId), operatorCode: code.trim() });
      setDone({ name: clean, warnings: result.warnings });
      setName("");
      onRegistered(result.catalog, result.individualId);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="newind" aria-label="Новая особь">
      <h2 className="newind-title">Новая особь</h2>
      <p className="newind-sub">
        Если этой лошади нет в каталоге, соберите 5–10 её фото, лучше с разных дней и с обоих боков,
        и дайте кличку. Модель запомнит её за секунды, без переобучения.
      </p>
      {done && (
        <div className="newind-done" role="status">
          <strong>«{done.name}» добавлена в каталог.</strong> Теперь её можно узнавать на новых снимках.
          {done.warnings.length > 0 && (
            <ul className="newind-warn">{done.warnings.map((w) => <li key={w}>{w}</li>)}</ul>
          )}
        </div>
      )}
      {currentRequestId && (
        <button type="button" className="btn btn-line btn-sm" disabled={added || full || busy} onClick={onAddCurrent}>
          {added ? "Это фото уже в новой особи" : full ? `Уже ${MAX_PHOTOS} фото — достаточно` : "Добавить это фото к новой особи"}
        </button>
      )}
      {draft.length > 0 && (
        <>
          <ul className="newind-strip" aria-label="Фото новой особи">
            {draft.map((d, i) => (
              <li key={d.requestId}>
                <img src={d.thumb} alt={`Фото ${i + 1}`} width={64} height={48} />
                <button type="button" className="newind-x" aria-label={`Убрать фото ${i + 1}`} disabled={busy} onClick={() => onRemove(d.requestId)}>×</button>
              </li>
            ))}
          </ul>
          <p className="newind-count">
            {draft.length} из {MAX_PHOTOS} фото{draft.length < MIN_PHOTOS ? ` — нужно ещё ${MIN_PHOTOS - draft.length}` : draft.length < 5 ? " — лучше 5 и больше" : ""}
          </p>
          <form className="newind-form" onSubmit={(e) => { e.preventDefault(); void register(); }}>
            <label className="newind-label">
              <span>Кличка</span>
              <input value={name} maxLength={60} onChange={(e) => setName(e.target.value)} placeholder="например, Заря" disabled={busy} />
            </label>
            <label className="newind-label">
              <span>Код сотрудника</span>
              <input type="password" autoComplete="off" value={code} maxLength={128} onChange={(e) => setCode(e.target.value)} disabled={busy} />
            </label>
            <button type="submit" className="btn btn-sm newind-go" disabled={busy || !name.trim() || !code.trim() || draft.length < MIN_PHOTOS}>
              {busy ? "Регистрируем…" : "Зарегистрировать особь"}
            </button>
            <button type="button" className="btn btn-quiet btn-sm" disabled={busy} onClick={onClear}>Очистить</button>
          </form>
        </>
      )}
      {error && <p className="newind-error" role="alert">{error}</p>}
    </section>
  );
}
