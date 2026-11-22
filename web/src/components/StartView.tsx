import type { Catalog, Example } from "../types.ts";
import { assetUrl } from "../api/index.ts";
import { pct } from "../lib/format.ts";
import { Icon } from "./Icon.tsx";

interface Props {
  catalog: Catalog | null;
  catalogError: string | null;
  uploadError: string | null;
  dragOver: boolean;
  onRetryCatalog: () => void;
  onExample: (example: Example) => void;
  onPickFile: () => void;
}

function ExampleCard({ example, onPick }: { example: Example; onPick: () => void }) {
  const target = example.detections.length > 1 ? example.detections[example.target] : undefined;
  return (
    <li className="example">
      <button type="button" className="example-btn" onClick={onPick}>
        <span className="example-photo">
          <img src={assetUrl(example.thumb)} alt="" width={480} height={360} />
          {target && (
            <span className="target-mark" style={{ left: pct(target.x), top: pct(target.y), width: pct(target.w), height: pct(target.h) }} />
          )}
        </span>
        <span className="example-name">{example.title}</span>
      </button>
    </li>
  );
}

export function StartView({ catalog, catalogError, uploadError, dragOver, onRetryCatalog, onExample, onPickFile }: Props) {
  return (
    <div className="view view-start">
      <h1 className="sheet-title">Кто на снимке?</h1>

      <h2 className="visually-hidden" id="examples-title">Примеры</h2>
      <ul className="examples" aria-labelledby="examples-title">
        {catalogError ? (
          <li className="notice notice-error">
            Не удалось загрузить примеры: {catalogError}.{" "}
            <button type="button" className="link-btn" onClick={onRetryCatalog}>Повторить</button>
          </li>
        ) : catalog ? (
          catalog.examples.map((example) => (
            <ExampleCard key={example.id} example={example} onPick={() => onExample(example)} />
          ))
        ) : (
          [0, 1, 2, 3].map((i) => <li key={i} className="example example-skeleton" aria-hidden="true" />)
        )}
      </ul>

      <div className={dragOver ? "dropzone is-over" : "dropzone"}>
        <Icon name="upload" />
        <p className="dropzone-text">
          {dragOver ? "Отпустите, чтобы загрузить" : "Своё фото — перетащите сюда"}
          <span className="dropzone-hint">JPEG, PNG или WebP до 20 МБ</span>
        </p>
        <button type="button" className="btn btn-ink" onClick={onPickFile}>Выбрать файл</button>
      </div>
      {uploadError && <p className="notice notice-error" role="alert">{uploadError}</p>}
    </div>
  );
}
