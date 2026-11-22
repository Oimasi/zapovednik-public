import { useId, useRef, type PointerEvent } from "react";
import type { Box, Instance } from "../types.ts";
import type { DetectState, PhotoState, TargetState } from "../App.tsx";
import { boxFromPoints, drawOrder, isWholeFrame, polygonPoints } from "../lib/box.ts";
import { pct, plural } from "../lib/format.ts";
import { Icon } from "./Icon.tsx";

interface Props {
  photo: PhotoState;
  detect: DetectState;
  target: TargetState | null;
  /** Рамка вручную: лошадей не нашли, поиск упал или человек сам выбрал этот режим. */
  manual: boolean;
  error: string | null;
  onSelectInstance: (instance: Instance) => void;
  onDraw: (box: Box) => void;
  onDrawEnd: () => void;
  onWholeFrame: () => void;
  onManual: (manual: boolean) => void;
  onRetryDetect: () => void;
  onSearch: () => void;
}

const boxStyle = (box: Box) => ({ left: pct(box.x), top: pct(box.y), width: pct(box.w), height: pct(box.h) });
const clamp01 = (value: number) => Math.min(1, Math.max(0, value));

function Hint({ detect, count, manual, selected }: { detect: DetectState; count: number; manual: boolean; selected: number | null }) {
  if (detect.status === "loading") return <p className="target-hint" role="status"><strong>Ищем лошадей на снимке…</strong></p>;
  if (manual || count === 0) {
    const lead = detect.status === "done" && count === 0 && !manual ? "Лошадей не нашли. " : "";
    return <p className="target-hint" role="status">{lead}<strong>Обведите лошадь рамкой</strong> или выберите весь кадр.</p>;
  }
  if (count === 1) return <p className="target-hint" role="status"><strong>Лошадь отмечена.</strong></p>;
  return (
    <p className="target-hint" role="status">
      {selected !== null
        ? <><strong>Выбрана лошадь {selected}.</strong> Можно выбрать другую.</>
        : <>На снимке {count} {plural(count, "лошадь", "лошади", "лошадей")}. <strong>Нажмите на нужную</strong> или выберите её клавишей Tab.</>}
    </p>
  );
}

export function TargetStep(props: Props) {
  const { photo, detect, target, manual, error } = props;
  const imgRef = useRef<HTMLImageElement>(null);
  const drag = useRef<{ start: { x: number; y: number }; id: number } | null>(null);
  const maskId = useId();

  const instances = detect.status === "done" ? detect.instances : [];
  // Номера слева направо: так их проще назвать и найти на снимке.
  const numbered = [...instances].sort((a, b) => a.box.x - b.box.x);
  const numberOf = new Map(numbered.map((instance, index) => [instance.instanceId, index + 1]));
  const layer = new Map(drawOrder(instances).map((instance, index) => [instance.instanceId, index + 1]));
  const drawable = detect.status !== "loading" && (manual || instances.length === 0);
  const picking = !drawable && instances.length > 0;
  const selected = target?.instanceId ? instances.find((item) => item.instanceId === target.instanceId) ?? null : null;
  const drawn = target && !target.instanceId && !isWholeFrame(target.box);
  const shaded = target && !isWholeFrame(target.box);
  const many = instances.length > 1;

  function toUnit(event: PointerEvent) {
    const rect = imgRef.current!.getBoundingClientRect();
    return { x: clamp01((event.clientX - rect.left) / rect.width), y: clamp01((event.clientY - rect.top) / rect.height) };
  }

  function onPointerDown(event: PointerEvent<HTMLDivElement>) {
    if (!drawable || event.button !== 0) return;
    drag.current = { start: toUnit(event), id: event.pointerId };
    event.currentTarget.setPointerCapture(event.pointerId);
  }

  function onPointerMove(event: PointerEvent) {
    if (!drag.current || event.pointerId !== drag.current.id) return;
    const next = boxFromPoints(drag.current.start, toUnit(event));
    if (next.w > 0.01 && next.h > 0.01) props.onDraw(next);
  }

  function onPointerEnd(event: PointerEvent) {
    if (!drag.current || event.pointerId !== drag.current.id) return;
    drag.current = null;
    props.onDrawEnd();
  }

  const label = (instance: Instance) => (many ? `Лошадь ${numberOf.get(instance.instanceId)}` : "Лошадь");

  return (
    <div className="target-step">
      <Hint detect={detect} count={instances.length} manual={manual} selected={selected && many ? numberOf.get(selected.instanceId)! : null} />
      <figure className="specimen">
        <div
          className={["stage", drawable && "is-drawable", detect.status === "loading" && "is-detecting"].filter(Boolean).join(" ")}
          onPointerDown={onPointerDown}
          onPointerMove={onPointerMove}
          onPointerUp={onPointerEnd}
          onPointerCancel={onPointerEnd}
          aria-busy={detect.status === "loading"}
        >
          <img ref={imgRef} src={photo.url} alt={photo.exampleId ? `Проверочный пример: ${photo.title}` : "Ваш снимок"} draggable={false} />
          <svg className={shaded ? "stage-shade" : "stage-shade is-off"} viewBox="0 0 1 1" preserveAspectRatio="none" aria-hidden="true">
            <defs>
              <mask id={maskId}>
                <rect width="1" height="1" fill="#fff" />
                {target && (selected?.polygon && !manual
                  ? <polygon points={polygonPoints(selected.polygon)} fill="#000" />
                  : <rect x={target.box.x} y={target.box.y} width={target.box.w} height={target.box.h} fill="#000" />)}
              </mask>
            </defs>
            <rect width="1" height="1" mask={`url(#${CSS.escape(maskId)})`} />
          </svg>
          {picking && (
            <svg className="stage-outlines" viewBox="0 0 1 1" preserveAspectRatio="none" aria-hidden="true">
              {drawOrder(instances).filter((item) => item.polygon).map((instance) => (
                <polygon
                  key={instance.instanceId}
                  className={instance === selected ? "horse-outline is-selected" : "horse-outline"}
                  points={polygonPoints(instance.polygon!)}
                  vectorEffect="non-scaling-stroke"
                  onClick={() => props.onSelectInstance(instance)}
                />
              ))}
            </svg>
          )}
          {picking && (
            <div className="stage-boxes" role="group" aria-label="Найденные лошади">
              {numbered.map((instance) => (
                <button
                  key={instance.instanceId}
                  type="button"
                  className={instance.polygon ? "horse-box has-outline" : "horse-box"}
                  style={{ ...boxStyle(instance.box), zIndex: layer.get(instance.instanceId) }}
                  aria-pressed={instance === selected}
                  aria-label={`${label(instance)}: искать по этой лошади`}
                  onClick={() => props.onSelectInstance(instance)}
                >
                  <span className="horse-tag">{label(instance)}</span>
                </button>
              ))}
            </div>
          )}
          {drawn && <div className="draw-box" style={boxStyle(target.box)} />}
          <span className="tape tape-a" aria-hidden="true" />
          <span className="tape tape-b" aria-hidden="true" />
        </div>
      </figure>
      <div className="target-tools">
        {detect.status === "error" && (
          <button type="button" className="btn btn-ghost" onClick={props.onRetryDetect}>
            <Icon name="retry" /><span>Найти лошадей снова</span>
          </button>
        )}
        {picking && (
          <button type="button" className="btn btn-ghost" onClick={() => props.onManual(true)}>
            <Icon name="frame" /><span>Обвести вручную</span>
          </button>
        )}
        {drawable && (
          <button type="button" className="btn btn-ghost" onClick={props.onWholeFrame}>
            <Icon name="frame" /><span>Весь кадр</span>
          </button>
        )}
        {manual && instances.length > 0 && (
          <button type="button" className="btn btn-ghost" onClick={() => props.onManual(false)}>
            <Icon name="back" /><span>К найденным лошадям</span>
          </button>
        )}
        <button type="button" className="btn btn-ink" onClick={props.onSearch} disabled={!target || detect.status === "loading"}>
          <Icon name="search" />
          <span>{error ? "Повторить поиск" : "Найти похожих"}</span>
        </button>
      </div>
      {detect.status === "error" && (
        <p className="notice notice-error" role="alert">
          Не удалось найти лошадей на снимке: {detect.message}. Повторите или обведите лошадь рамкой.
        </p>
      )}
      {error && <p className="notice notice-error" role="alert">{error}</p>}
    </div>
  );
}
