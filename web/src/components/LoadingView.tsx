import { useEffect, useRef, useState, type CSSProperties } from "react";
import type { Box, Individual, Point } from "../types.ts";
import { assetUrl } from "../api/index.ts";
import { QueryCrop } from "./CompareStep.tsx";

interface Props {
  image: HTMLImageElement;
  box: Box;
  /** Контур выбранной лошади из detect; null — рамка вручную или детектор без контура. */
  polygon: Point[] | null;
  individuals: Individual[];
  onCancel: () => void;
}

/** Через сколько показать, что ответ задерживается. */
const SLOW_AFTER_MS = 8000;
/** Сколько особей коллекции показывать в ленте ожидания. */
const ROSTER_LIMIT = 8;

/** Экран ожидания ответа: выбранная лошадь и коллекция, с которой её сравнивают. */
export function LoadingView({ image, box, polygon, individuals, onCancel }: Props) {
  const [slow, setSlow] = useState(false);
  const cancelRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    // Кнопка, которой запустили поиск, исчезла — фокус переносим на единственное действие.
    cancelRef.current?.focus({ preventScroll: true });
    const timer = setTimeout(() => setSlow(true), SLOW_AFTER_MS);
    return () => clearTimeout(timer);
  }, []);

  const roster = individuals.slice(0, ROSTER_LIMIT);

  return (
    <div className="loading">
      <div className="loading-crop">
        <QueryCrop image={image} box={box} polygon={polygon} />
        <span className="loading-scan" aria-hidden="true" />
      </div>
      <div className="loading-text" role="status">
        <p className="loading-title">Ищем похожих особей</p>
        <p className="loading-sub">
          {slow ? "Занимает больше времени, чем обычно. Можно подождать или отменить." : "Сравниваем с эталонами коллекции"}
        </p>
      </div>
      {roster.length > 0 && (
        <ul className="loading-roster" aria-hidden="true">
          {roster.map((ind, index) => (
            <li key={ind.id} style={{ "--i": index, "--n": roster.length } as CSSProperties}>
              <img src={assetUrl(ind.references[0]?.thumb ?? "")} alt="" width={72} height={54} />
            </li>
          ))}
        </ul>
      )}
      <button ref={cancelRef} type="button" className="btn btn-quiet" onClick={onCancel}>Отменить</button>
    </div>
  );
}
