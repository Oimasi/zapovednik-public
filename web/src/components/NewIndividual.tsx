import { useState } from "react";
import type { CatalogAction, Individual } from "../types.ts";
import { OperatorCode } from "./CatalogOperations.tsx";

export interface DraftPhoto {
  requestId: string;
  /** Маленькая вырезка лошади — только для черновика в этой вкладке. */
  thumb: string;
}

export const MAX_PHOTOS = 10;

interface Props {
  draft: DraftPhoto[];
  individuals: Individual[];
  currentRequestId: string | null;
  code: string;
  onCode: (code: string) => void;
  onAddCurrent: () => void;
  onRemove: (requestId: string) => void;
  onClear: () => void;
  onSubmit: (action: CatalogAction) => Promise<boolean>;
  busy: boolean;
  catalogBusy: boolean;
}

export function NewIndividual({ draft, individuals, currentRequestId, code, onCode, onAddCurrent, onRemove, onClear, onSubmit, busy, catalogBusy }: Props) {
  const [name, setName] = useState("");
  const [existing, setExisting] = useState(false);
  const [individualId, setIndividualId] = useState("");
  const [publishPhotos, setPublishPhotos] = useState(false);
  const added = currentRequestId !== null && draft.some((d) => d.requestId === currentRequestId);
  const full = draft.length >= MAX_PHOTOS;
  const minimum = existing ? 1 : 3;
  const selected = individuals.find((i) => i.id === individualId);

  async function submit() {
    const requestIds = draft.map((d) => d.requestId);
    if (!code.trim() || draft.length < minimum || (existing ? !selected : !name.trim()) || busy || catalogBusy) return;
    const accepted = await onSubmit(existing
      ? { kind: "append", individualId, requestIds, publishPhotos }
      : { kind: "create", name: name.trim(), requestIds, publishPhotos });
    if (accepted) { onClear(); setName(""); setPublishPhotos(false); }
  }

  return (
    <section className="newind" aria-label="Фото для каталога">
      <h2 className="newind-title">Фото для каталога</h2>
      <p className="newind-sub">Соберите снимки одной лошади. На групповом фото сначала выберите нужную лошадь на предыдущем шаге.</p>
      {currentRequestId && <button type="button" className="btn btn-line btn-sm" disabled={added || full || busy} onClick={onAddCurrent}>
        {added ? "Фото уже в подборке" : full ? `Собрано ${MAX_PHOTOS} фото` : "Добавить выбранную лошадь"}
      </button>}
      {draft.length > 0 && <>
        <ul className="newind-strip" aria-label="Выбранные лошади на снимках">
          {draft.map((d, i) => <li key={d.requestId}>
            {d.thumb && <img src={d.thumb} alt={`Выбранная лошадь на фото ${i + 1}`} width={64} height={48} />}
            <button type="button" className="newind-x" aria-label={`Убрать фото ${i + 1}`} disabled={busy} onClick={() => onRemove(d.requestId)}>×</button>
          </li>)}
        </ul>
        <form className="newind-form" onSubmit={(e) => { e.preventDefault(); void submit(); }}>
          <label className="newind-label"><span>Куда добавить фото</span>
            <select value={existing ? "existing" : "new"} onChange={(e) => setExisting(e.target.value === "existing")} disabled={busy}>
              <option value="new">Новая особь</option><option value="existing">Существующая особь</option>
            </select>
          </label>
          <p className="newind-count">{draft.length} из {MAX_PHOTOS} фото{draft.length < minimum ? ` — нужно ещё ${minimum - draft.length}` : ""}</p>
          {existing ? <label className="newind-label"><span>Особь из каталога</span>
            <select value={selected ? individualId : ""} required onChange={(e) => setIndividualId(e.target.value)} disabled={busy}>
              <option value="">Выберите лошадь</option>
              {individuals.map((i) => <option key={i.id} value={i.id}>{i.name} · {i.code}</option>)}
            </select>
          </label> : <label className="newind-label"><span>Кличка</span>
            <input value={name} required maxLength={60} onChange={(e) => setName(e.target.value)} disabled={busy} />
          </label>}
          <label className="catalog-checkbox"><input type="checkbox" checked={publishPhotos} disabled={busy}
            onChange={(e) => setPublishPhotos(e.target.checked)} /> Опубликовать оригиналы в каталоге (у меня есть разрешение)</label>
          <p className="newind-count">Без отметки фото используются только для распознавания и не показываются посетителям.</p>
          <OperatorCode code={code} onCode={onCode} disabled={busy} />
          <button type="submit" className="btn btn-sm newind-go" disabled={busy || catalogBusy || draft.length < minimum}>
            {existing ? "Добавить фото к особи" : "Зарегистрировать особь"}
          </button>
          <button type="button" className="btn btn-quiet btn-sm" disabled={busy} onClick={onClear}>Очистить</button>
        </form>
      </>}
      {currentRequestId === null && !draft.length && <p className="newind-count">Для каталога подходят только свои снимки, не проверочные примеры.</p>}
    </section>
  );
}
