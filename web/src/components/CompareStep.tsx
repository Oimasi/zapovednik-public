import { useId, useState } from "react";
import type { Box, Individual, PhotoSource, Point, Recognition, Side } from "../types.ts";
import { assetUrl } from "../api/index.ts";
import { isWholeFrame, polygonPoints } from "../lib/box.ts";
import { referenceCaption, referencesForSide, SIDE_LABELS } from "../lib/candidates.ts";
import { attributionText, cardFacts } from "../lib/format.ts";

interface Props {
  image: HTMLImageElement;
  target: Recognition["target"];
  side: Side;
  individual: Individual | undefined;
}

/**
 * Вырезка выбранной лошади с небольшим запасом вокруг рамки и её контур поверх
 * исходного снимка. SVG в пикселях снимка: контур совпадает с фото при любом масштабе.
 */
export function QueryCrop({ image, box, polygon }: { image: HTMLImageElement; box: Box; polygon?: Point[] | null }) {
  const clipId = useId();
  const pad = isWholeFrame(box) ? 0 : 0.06;
  const { naturalWidth: w, naturalHeight: h } = image;
  const sx = Math.max(0, box.x - pad) * w;
  const sy = Math.max(0, box.y - pad) * h;
  const sw = Math.min(1, box.x + box.w + pad) * w - sx;
  const sh = Math.min(1, box.y + box.h + pad) * h - sy;
  const scale = Math.min(1, 900 / Math.max(sw, sh));
  return (
    <svg
      className="crop"
      viewBox={`${sx} ${sy} ${sw} ${sh}`}
      width={Math.round(sw * scale)}
      height={Math.round(sh * scale)}
      role="img"
      aria-label={polygon ? "Выбранная лошадь с вашего снимка, контур обведён" : "Выбранная лошадь с вашего снимка"}
    >
      <clipPath id={clipId}><rect x={sx} y={sy} width={sw} height={sh} /></clipPath>
      <g clipPath={`url(#${CSS.escape(clipId)})`}>
        <image href={image.src} width={w} height={h} preserveAspectRatio="none" />
        {polygon && <polygon className="crop-outline" points={polygonPoints(polygon, w, h)} vectorEffect="non-scaling-stroke" />}
      </g>
    </svg>
  );
}

function ReferenceViewer({ individual, side }: { individual: Individual; side: Side }) {
  const { references, onlyOtherSide } = referencesForSide(individual.references, side);
  const [index, setIndex] = useState(0);
  const ref = references[index] ?? references[0];
  if (!ref) return <figure className="compare-side">
    <div className="compare-frame compare-frame-empty">Нет публичных фото для сравнения</div>
    <figcaption className="compare-foot"><span className="cap-strong">{individual.name}</span>
      <IndividualCardFacts individual={individual} />
    </figcaption>
  </figure>;
  return (
    <figure className="compare-side">
      <div className="compare-frame">
        <img src={assetUrl(ref.image)} alt={`Эталон: ${individual.name}, ${referenceCaption(ref)}`} />
      </div>
      <figcaption className="compare-foot">
        <span className="compare-cap">
          <span className="cap-strong">{individual.name}</span>
          <span>эталон, {referenceCaption(ref)}</span>
          {onlyOtherSide && <span className="cap-note">Показаны эталоны другого бока</span>}
        </span>
        {references.length > 1 && (
          <span className="ref-strip" role="group" aria-label="Эталонные ракурсы">
            {references.map((item, i) => (
              <button
                key={item.id}
                type="button"
                className="ref-thumb"
                aria-pressed={i === index}
                aria-label={`Ракурс: ${referenceCaption(item)}`}
                onClick={() => setIndex(i)}
              >
                <img src={assetUrl(item.thumb)} alt="" width={76} height={57} />
              </button>
            ))}
          </span>
        )}
        <Attribution source={ref.source} />
      </figcaption>
    </figure>
  );
}

/** «Фото: автор · лицензия»; ссылки — только если у источника есть страница и адрес лицензии. */
function Attribution({ source }: { source: PhotoSource }) {
  const text = attributionText(source);
  if (text === null) return null;
  if (!source.page && !source.licenseUrl) return <span className="cap-source">{text}</span>;
  const link = (href: string | null, label: string) =>
    href ? <a href={href} target="_blank" rel="noopener noreferrer">{label}</a> : label;
  return (
    <span className="cap-source">
      Фото: {source.author && <>{link(source.page, source.author)} · </>}{link(source.licenseUrl, source.license)}
    </span>
  );
}

/** Краткая карточка особи; неизвестное не показывается. */
function IndividualCardFacts({ individual }: { individual: Individual }) {
  const facts = cardFacts(individual);
  if (!facts.length) return null;
  return (
    <dl className="card-facts" aria-label={`Карточка особи ${individual.name}`}>
      {facts.map((fact) => (
        <div key={fact.label}>
          <dt>{fact.label}</dt>
          <dd>{fact.value}</dd>
        </div>
      ))}
    </dl>
  );
}

/** Сравнение: вырезка с вашего снимка и эталоны выбранной особи того же ракурса. */
export function CompareStep({ image, target, side, individual }: Props) {
  return (
    <div className="compare">
      <figure className="compare-side">
        <div className="compare-frame"><QueryCrop image={image} box={target.box} polygon={target.polygon} /></div>
        <figcaption className="compare-foot">
          <span className="compare-cap">
            <span className="cap-strong">Ваш снимок</span>
            <span>{isWholeFrame(target.box) ? "весь кадр" : "выбранная лошадь"}, {SIDE_LABELS[side]}</span>
          </span>
        </figcaption>
      </figure>
      <div className="compare-axis" aria-hidden="true" />
      {individual ? (
        <ReferenceViewer key={`${individual.id}-${side}`} individual={individual} side={side} />
      ) : (
        <figure className="compare-side">
          <div className="compare-frame compare-frame-empty">Выберите особь выше</div>
          <figcaption className="compare-foot">
            <span className="compare-cap"><span className="cap-strong">Эталон</span></span>
          </figcaption>
        </figure>
      )}
      {individual && <IndividualCardFacts individual={individual} />}
    </div>
  );
}
