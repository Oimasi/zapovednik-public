import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import type { Catalog, Individual, Recognition, Side } from "../types.ts";
import { assetUrl } from "../api/index.ts";
import { formatConfidence, referencesForSide } from "../lib/candidates.ts";
import { individualMeta } from "../lib/format.ts";
import { Icon } from "./Icon.tsx";

interface Props {
  catalog: Catalog;
  byId: Map<string, Individual>;
  recognition: Recognition;
  selectedId: string | null;
  /** Решение сохранено или сохраняется — выбор менять нельзя. */
  locked: boolean;
  onSelect: (id: string) => void;
  /** Сохранить «неизвестно» — из предупреждения о возможной новой особи. */
  onUnknown: () => void;
  /** Сравнение; на его месте открывается список всей коллекции. */
  children: ReactNode;
}

/** Превью особи — эталон того же бока, что и снимок, если он есть. */
const thumbOf = (ind: Individual, side: Side = "unknown") => assetUrl(referencesForSide(ind.references, side).references[0]!.thumb);

/** Похожие особи над сравнением: выбор сразу меняет эталон рядом с вырезкой. */
export function Candidates({ catalog, byId, recognition, selectedId, locked, onSelect, onUnknown, children }: Props) {
  const candidates = recognition.candidates.map((c) => byId.get(c.individualId)).filter((ind) => ind !== undefined);
  const confidenceOf = new Map(recognition.candidates.map((c) => [c.individualId, c.confidence]));
  const outsideId = selectedId && !confidenceOf.has(selectedId) ? selectedId : null;
  // Особи, выбранные из коллекции, остаются в ряду рядом с похожими, чтобы к ним можно было вернуться.
  const [extraIds, setExtraIds] = useState<string[]>([]);
  const [pickerOpen, setPickerOpen] = useState(candidates.length === 0);
  const pickerRef = useRef<HTMLDivElement>(null);
  const trackRef = useRef<HTMLDivElement>(null);
  const byPointer = useRef(false);
  const otherRef = useRef<HTMLButtonElement>(null);
  const [edges, setEdges] = useState({ start: false, end: false });

  // Список исчезает вместе с фокусом внутри него — возвращаем фокус на плитку «Другая особь».
  function closePicker() {
    setPickerOpen(false);
    if (!byPointer.current) otherRef.current?.focus({ preventScroll: true });
  }
  const showPicker = pickerOpen && !locked;

  // Пока список открыт, стрелки с клавиатуры перебирают особей — в ряд попадает только итоговый выбор.
  const pendingId = outsideId && !extraIds.includes(outsideId) ? outsideId : null;
  useEffect(() => {
    if (pendingId && !showPicker) setExtraIds((ids) => [...ids, pendingId]);
  }, [pendingId, showPicker]);
  const extras = [...extraIds, ...(pendingId ? [pendingId] : [])]
    .map((id) => byId.get(id))
    .filter((ind) => ind !== undefined);

  useEffect(() => {
    if (locked) setPickerOpen(false);
  }, [locked]);

  useEffect(() => {
    if (showPicker) pickerRef.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [showPicker]);

  const updateEdges = useCallback(() => {
    const track = trackRef.current;
    if (!track) return;
    const start = track.scrollLeft > 1;
    const end = track.scrollLeft + track.clientWidth < track.scrollWidth - 1;
    setEdges((prev) => (prev.start === start && prev.end === end ? prev : { start, end }));
  }, []);

  useEffect(() => {
    const track = trackRef.current;
    if (!track) return;
    const observer = new ResizeObserver(updateEdges);
    observer.observe(track);
    return () => observer.disconnect();
  }, [updateEdges]);

  // Выбранная особь всегда видна в ряду, даже если ряд уже прокручен.
  useEffect(() => {
    const track = trackRef.current;
    const chosen = selectedId ? track?.querySelector<HTMLElement>(`[data-id="${CSS.escape(selectedId)}"]`) : null;
    if (track && chosen) {
      const left = chosen.offsetLeft - track.offsetLeft;
      if (left < track.scrollLeft || left + chosen.offsetWidth > track.scrollLeft + track.clientWidth) {
        track.scrollTo({ left: left - (track.clientWidth - chosen.offsetWidth) / 2, behavior: "smooth" });
      }
    }
    updateEdges();
  }, [selectedId, extras.length, updateEdges]);

  function scrollTrack(direction: 1 | -1) {
    const track = trackRef.current;
    track?.scrollBy({ left: direction * track.clientWidth * 0.8, behavior: "smooth" });
  }

  const tile = (ind: Individual) => {
    const confidence = confidenceOf.get(ind.id);
    return (
      <label key={ind.id} className="cand" data-id={ind.id}>
        <input
          type="radio"
          name="candidate"
          value={ind.id}
          checked={selectedId === ind.id}
          disabled={locked}
          onChange={() => onSelect(ind.id)}
        />
        <span className="cand-photo">
          {ind.references.length > 0 && <img src={thumbOf(ind, recognition.side)} alt="" loading="lazy" width={480} height={360} />}
          <span className="cand-check" aria-hidden="true"><Icon name="check" /></span>
        </span>
        <span className="cand-text">
          <span className="plate-name cand-name">{ind.name}</span>
          <span className="cand-meta">
            <span className="plate-meta">ID {ind.code}</span>
            {confidence !== undefined && (
              <span className="cand-conf"><span className="visually-hidden">уверенность </span>{formatConfidence(confidence)}</span>
            )}
          </span>
        </span>
      </label>
    );
  };

  return (
    <section className="cands" aria-labelledby="cands-title">
      <h2 className="block-title" id="cands-title">Похожие особи</h2>
      {candidates.length === 0 && (
        <p className="block-sub">Похожих не нашлось. Выберите особь из коллекции или отметьте «Неизвестная особь».</p>
      )}
      {recognition.isNewSuspected && candidates.length > 0 && (
        <div className="new-suspect" role="note">
          <p>
            <strong>Возможно, особи нет в каталоге.</strong>{" "}
            Сверьте эталоны; если никто не подходит, отметьте особь как неизвестную.
          </p>
          <button type="button" className="btn btn-ghost btn-sm" disabled={locked} onClick={onUnknown}>Неизвестная особь</button>
        </div>
      )}

      <div className="cands-bar">
        <div className="cands-scroller">
          <div className="cands-row" ref={trackRef} onScroll={updateEdges} role="radiogroup" aria-labelledby="cands-title">
            {candidates.map(tile)}
            {/* Ровно три слота: пустые места видны, а не схлопываются. */}
            {Array.from({ length: Math.max(0, 3 - candidates.length - extras.length) }, (_, i) => (
              <div key={`empty-${i}`} className="cand-empty" aria-hidden="true">Больше похожих особей нет</div>
            ))}
            {extras.map(tile)}
          </div>
          {/* Для мыши без горизонтальной прокрутки; касанием и тачпадом ряд листается сам. */}
          {edges.start && (
            <button type="button" className="cands-nav cands-nav-prev" tabIndex={-1} aria-hidden="true" onClick={() => scrollTrack(-1)}>
              <Icon name="back" />
            </button>
          )}
          {edges.end && (
            <button type="button" className="cands-nav cands-nav-next" tabIndex={-1} aria-hidden="true" onClick={() => scrollTrack(1)}>
              <Icon name="next" />
            </button>
          )}
        </div>
        <button
          type="button"
          ref={otherRef}
          className="cand-other"
          aria-expanded={showPicker}
          aria-controls="picker"
          disabled={locked}
          onClick={() => setPickerOpen((open) => !open)}
        >
          <Icon name="list" />
          <span className="cand-text">
            <span className="cand-other-name">Другая особь</span>
            <span className="plate-meta">все {catalog.individuals.length} в коллекции</span>
          </span>
        </button>
      </div>

      {showPicker ? (
        // Выбор мышью или касанием сразу возвращает сравнение; с клавиатуры стрелки
        // только переключают особь, а закрывает список Enter.
        <div
          className="picker"
          id="picker"
          ref={pickerRef}
          onPointerDown={() => { byPointer.current = true; }}
          onKeyDown={() => { byPointer.current = false; }}
        >
          <div className="picker-head">
            <h3 className="picker-title" id="picker-title">Все особи коллекции</h3>
            <button type="button" className="btn btn-quiet btn-sm" onClick={closePicker}>К сравнению</button>
          </div>
          <div className="picker-list" role="radiogroup" aria-labelledby="picker-title">
            {catalog.individuals.map((ind) => (
              <label key={ind.id} className="pick">
                <input
                  type="radio"
                  name="individual"
                  value={ind.id}
                  checked={selectedId === ind.id}
                  onChange={() => {
                    onSelect(ind.id);
                    if (byPointer.current) closePicker();
                  }}
                  // Повторный щелчок по уже выбранной особи не меняет значение, но тоже закрывает список.
                  onClick={() => { if (byPointer.current && selectedId === ind.id) closePicker(); }}
                  onKeyDown={(event) => { if (event.key === "Enter") closePicker(); }}
                />
                {ind.references.length > 0 && <img src={thumbOf(ind)} alt="" loading="lazy" width={64} height={48} />}
                <span>
                  <span className="plate-name pick-name">{ind.name}</span>
                  <span className="plate-meta">{individualMeta(ind)}</span>
                </span>
                <span className="pick-dot" aria-hidden="true" />
              </label>
            ))}
          </div>
        </div>
      ) : children}
    </section>
  );
}
