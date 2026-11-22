import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Box, Catalog, CatalogAction, CatalogProgress, Decision, DecisionType, Example, Instance, Recognition, RequestHistory } from "./types.ts";
import { api, assetUrl } from "./api/index.ts";
import { autoInstance, isWholeFrame, MIN_BOX_AREA, WHOLE_FRAME } from "./lib/box.ts";
import { errorText } from "./lib/errors.ts";
import { ACCEPTED_TYPES, checkImageSize, checkUploadFile } from "./lib/files.ts";
import { formatTime } from "./lib/format.ts";
import { Icon } from "./components/Icon.tsx";
import { StartView } from "./components/StartView.tsx";
import { TargetStep } from "./components/TargetStep.tsx";
import { CompareStep } from "./components/CompareStep.tsx";
import { Slips } from "./components/Slips.tsx";
import { DecisionPanel } from "./components/Rail.tsx";
import { LoadingView } from "./components/LoadingView.tsx";
import { Candidates } from "./components/Candidates.tsx";
import { Steps } from "./components/Steps.tsx";
import { type DraftPhoto, MAX_PHOTOS, NewIndividual } from "./components/NewIndividual.tsx";
import { CatalogJobStatus, CatalogOperations } from "./components/CatalogOperations.tsx";

type Phase = "start" | "target" | "searching" | "results";

export interface PhotoState {
  url: string;
  /** Для своего фото — object URL, который нужно освободить. */
  objectUrl?: string;
  /** Исходные байты для общего HTTP-backend; object URL их не заменяет. */
  file?: File;
  exampleId: string | null;
  /** Цель, заранее отмеченная в проверочном примере; по ней пример ищется в один клик. */
  preferred: Box | null;
  title: string;
}

/** Шаг detect: лошади, найденные на снимке. */
export type DetectState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "done"; instances: Instance[] };

/** Цель поиска: лошадь из detect (instanceId) или рамка, нарисованная вручную. */
export interface TargetState {
  box: Box;
  instanceId: string | null;
}

interface SaveFailure {
  type: DecisionType;
  individualId: string | null;
  message: string;
}

function loadImage(url: string): Promise<HTMLImageElement> {
  const image = new Image();
  image.decoding = "async";
  image.src = url;
  return image.decode().then(() => image);
}

export default function App() {
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [catalogError, setCatalogError] = useState<string | null>(null);
  const [phase, setPhase] = useState<Phase>("start");
  const [photo, setPhoto] = useState<PhotoState | null>(null);
  const [image, setImage] = useState<HTMLImageElement | null>(null);
  const [detect, setDetect] = useState<DetectState>({ status: "loading" });
  const [target, setTarget] = useState<TargetState | null>(null);
  const [manual, setManual] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [targetError, setTargetError] = useState<string | null>(null);
  const [recognition, setRecognition] = useState<Recognition | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [decisions, setDecisions] = useState<Decision[]>([]);
  const [saving, setSaving] = useState(false);
  const [saveFailure, setSaveFailure] = useState<SaveFailure | null>(null);
  const [revising, setRevising] = useState(false);
  const [freshId, setFreshId] = useState<string | null>(null);
  const [status, setStatus] = useState("");
  const [dragOver, setDragOver] = useState(false);
  const [draft, setDraft] = useState<DraftPhoto[]>([]);
  const [operatorCode, setOperatorCode] = useState("");
  const [jobProgress, setJobProgress] = useState<CatalogProgress | null>(null);
  const [progressError, setProgressError] = useState(false);
  const [jobBusy, setJobBusy] = useState(false);
  const [jobNotice, setJobNotice] = useState<{ text: string; failed: boolean } | null>(null);
  const [pollNow, setPollNow] = useState(0);
  const [history, setHistory] = useState<RequestHistory | null>(null);
  const pendingJob = useRef<{ action: string; key: string } | null>(null);
  const catalogRead = useRef(0);
  const catalogRevision = useRef("");
  const sawProgress = useRef(false);
  const jobSending = useRef(false);
  const lastRequest = useRef<string | null>(null);


  /** Маленькая вырезка выбранной лошади для черновика новой особи. */
  function cropThumb(loaded: HTMLImageElement, box: Box): string {
    try {
      const canvas = document.createElement("canvas");
      canvas.width = 128;
      canvas.height = 96;
      const ctx = canvas.getContext("2d");
      if (!ctx) return "";
      const w = loaded.naturalWidth, h = loaded.naturalHeight;
      ctx.drawImage(loaded, box.x * w, box.y * h, box.w * w, box.h * h, 0, 0, 128, 96);
      return canvas.toDataURL("image/jpeg", 0.7);
    } catch {
      return "";
    }
  }

  const searchSeq = useRef(0);
  const activeRequest = useRef<string | null>(null);
  const pendingDecision = useRef<{ requestId: string; type: DecisionType; individualId: string | null; idempotencyKey: string } | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const sheetRef = useRef<HTMLElement>(null);

  const byId = useMemo(() => new Map(catalog?.individuals.map((ind) => [ind.id, ind]) ?? []), [catalog]);
  const historyById = useMemo(() => new Map([...byId, ...(history?.historicalIndividuals ?? []).map((i) => [i.id, i] as const)]), [byId, history]);

  const loadCatalog = useCallback(async (refresh = false) => {
    const sequence = ++catalogRead.current;
    setCatalogError(null);
    try {
      const value = await api.getCatalog(refresh);
      if (sequence === catalogRead.current) setCatalog(value);
    } catch (error) {
      if (sequence === catalogRead.current) setCatalogError(errorText(error));
    }
  }, []);

  useEffect(() => { void loadCatalog(); }, [loadCatalog]);

  useEffect(() => {
    try { sessionStorage.removeItem("cushki:operator"); localStorage.removeItem("cushki:new-individual-draft"); }
    catch { /* браузер может блокировать хранилище */ }
  }, []);

  useEffect(() => {
    if (!api.getCatalogProgress) return;
    let cancelled = false;
    let timer: number;
    async function poll() {
      let delay = 4000;
      try {
        const next = await api.getCatalogProgress!();
        if (cancelled) return;
        setJobProgress(next);
        sawProgress.current = true;
        setProgressError(false);
        const active = next.state === "queued" || next.state === "running" || next.state === "validating";
        delay = active ? 1500 : 4000;
        const key = `${next.revision}:${active}`;
        if (catalogRevision.current !== key) {
          const hadPrevious = catalogRevision.current !== "";
          catalogRevision.current = key;
          if (hadPrevious) void loadCatalog(true);
        }
      } catch { if (!cancelled && sawProgress.current) setProgressError(true); }
      finally { if (!cancelled) timer = window.setTimeout(() => void poll(), delay); }
    }
    void poll();
    return () => { cancelled = true; clearTimeout(timer); };
  }, [loadCatalog, pollNow]);

  useEffect(() => {
    if (!api.getCatalogProgress) return;
    let cancelled = false;
    let id: string | null = null;
    try { id = sessionStorage.getItem("cushki:last-request"); } catch { /* браузер может блокировать хранилище */ }
    lastRequest.current ??= id;
    if (id) void api.getRequest(id).then((value) => { if (!cancelled && lastRequest.current === id) setHistory(value); }).catch(() => { /* устаревшая сессия */ });
    return () => { cancelled = true; };
  }, [jobProgress?.revision, jobProgress?.state === "completed", jobProgress?.state === "failed"]);

  async function submitCatalog(action: CatalogAction) {
    if (!api.catalogAction || jobSending.current || !operatorCode.trim()) return false;
    const canonical = JSON.stringify(action);
    const key = pendingJob.current?.action === canonical ? pendingJob.current.key : crypto.randomUUID();
    pendingJob.current = { action: canonical, key };
    jobSending.current = true;
    setJobBusy(true); setJobNotice(null);
    try {
      await api.catalogAction({ ...action, operatorCode: operatorCode.trim(), idempotencyKey: key });
      pendingJob.current = null;
      setJobNotice({ text: "Задача принята. Статус обновляется вверху страницы.", failed: false });
      setPollNow((n) => n + 1);
      return true;
    } catch (e) {
      setJobNotice({ text: errorText(e), failed: true });
      return false;
    } finally { jobSending.current = false; setJobBusy(false); }
  }

  // Освобождаем object URL прежнего своего фото.
  useEffect(() => () => { if (photo?.objectUrl) URL.revokeObjectURL(photo.objectUrl); }, [photo]);

  function resetResults() {
    activeRequest.current = null;
    pendingDecision.current = null;
    setRecognition(null);
    setDecisions([]);
    setSaveFailure(null);
    setRevising(false);
    setFreshId(null);
    setStatus("");
  }

  function openPhoto(next: PhotoState, loaded: HTMLImageElement) {
    setPhoto(next);
    setImage(loaded);
    setTargetError(null);
    setUploadError(null);
    resetResults();
  }

  /** Ищет лошадей на снимке; одну (или отмеченную в примере) выбирает сам и сразу ищет особей. */
  async function runDetect(current: PhotoState, loaded: HTMLImageElement) {
    const token = ++searchSeq.current;
    setDetect({ status: "loading" });
    setTarget(null);
    setManual(false);
    setTargetError(null);
    setPhase("target");
    try {
      const result = await api.detect({ exampleId: current.exampleId ?? undefined, file: current.file, image: loaded });
      if (token !== searchSeq.current) return;
      setDetect({ status: "done", instances: result.instances });
      const chosen = autoInstance(result.instances, current.preferred);
      if (chosen) {
        const next = { box: chosen.box, instanceId: chosen.instanceId };
        setTarget(next);
        void runSearch(next, current, loaded);
      }
    } catch (error) {
      if (token !== searchSeq.current) return;
      setDetect({ status: "error", message: errorText(error) });
    }
  }

  async function runSearch(target: TargetState, current: PhotoState, loaded: HTMLImageElement) {
    const token = ++searchSeq.current;
    setTargetError(null);
    resetResults();
    setPhase("searching");
    // Экран ожидания начинается сверху, даже если пример выбирали внизу страницы.
    sheetRef.current?.scrollTo({ top: 0 });
    window.scrollTo({ top: 0 });
    try {
      const result = await api.identify({
        exampleId: current.exampleId ?? undefined,
        image: loaded,
        file: current.file,
        ...(target.instanceId ? { instanceId: target.instanceId } : { box: target.box }),
      });
      if (token !== searchSeq.current) return; // пользователь ушёл со снимка во время запроса
      activeRequest.current = result.requestId;
      if (api.getCatalogProgress) {
        lastRequest.current = result.requestId;
        try { sessionStorage.setItem("cushki:last-request", result.requestId); } catch { /* история доступна до перезагрузки */ }
        setHistory({ recognition: result, decisions: [] });
        void loadCatalog();
      }
      setRecognition(result);
      setSelectedId(result.candidates[0]?.individualId ?? null);
      setPhase("results");
    } catch (error) {
      if (token !== searchSeq.current) return;
      setPhase("target");
      setTargetError(`Не удалось подобрать особей: ${errorText(error)}. Попробуйте ещё раз.`);
    }
  }

  // shortcut: запрос не прерывается, его ответ просто игнорируется; добавить AbortSignal
  // в Api, когда у backend появится отмена.
  function cancelSearch() {
    searchSeq.current += 1;
    setPhase("target");
  }

  async function startExample(example: Example) {
    let loaded: HTMLImageElement;
    try {
      loaded = await loadImage(assetUrl(example.image));
    } catch {
      setUploadError(`Не удалось открыть пример «${example.title}»: снимок недоступен. Попробуйте другой пример или своё фото.`);
      return;
    }
    const next: PhotoState = { url: loaded.src, exampleId: example.id, preferred: example.detections[example.target] ?? null, title: example.title };
    openPhoto(next, loaded);
    void runDetect(next, loaded);
  }

  async function startUpload(file: File | undefined) {
    if (!file || phase === "searching" || saving) return;
    setUploadError(null);
    const problem = await checkUploadFile(file);
    if (problem) {
      showUploadProblem(problem);
      return;
    }
    const objectUrl = URL.createObjectURL(file);
    let loaded: HTMLImageElement;
    try {
      loaded = await loadImage(objectUrl);
    } catch {
      URL.revokeObjectURL(objectUrl);
      showUploadProblem("Не удалось открыть изображение: файл повреждён или формат не поддерживается браузером.");
      return;
    }
    const sizeProblem = checkImageSize(loaded.naturalWidth, loaded.naturalHeight);
    if (sizeProblem) {
      URL.revokeObjectURL(objectUrl);
      showUploadProblem(sizeProblem);
      return;
    }
    const next: PhotoState = { url: objectUrl, objectUrl, file, exampleId: null, preferred: null, title: file.name || "Ваше фото" };
    openPhoto(next, loaded);
    void runDetect(next, loaded);
  }

  // Ошибка загрузки показывается на стартовом экране, рядом с зоной загрузки.
  function showUploadProblem(message: string) {
    restart();
    setUploadError(message);
  }

  function restart() {
    searchSeq.current += 1;
    setPhoto(null);
    setImage(null);
    setTarget(null);
    setManual(false);
    setTargetError(null);
    resetResults();
    setPhase("start");
    sheetRef.current?.focus({ preventScroll: true });
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function selectTarget(next: TargetState) {
    if (phase === "searching") return;
    if (phase === "results") setPhase("target");
    setTargetError(null);
    setTarget(next);
  }

  function switchManual(next: boolean) {
    setManual(next);
    setTarget(null);
    setTargetError(null);
  }

  function endDraw() {
    if (target && !isWholeFrame(target.box) && target.box.w * target.box.h < MIN_BOX_AREA) {
      setTarget(null);
      setTargetError("Рамка слишком маленькая — обведите лошадь целиком.");
    } else {
      setTargetError(null);
    }
  }

  async function save(type: DecisionType, individualId: string | null) {
    const requestId = activeRequest.current;
    if (saving || !requestId) return;
    const pending = pendingDecision.current;
    const action = pending?.requestId === requestId && pending.type === type && pending.individualId === individualId
      ? pending : { requestId, type, individualId, idempotencyKey: crypto.randomUUID() };
    pendingDecision.current = action;
    setSaving(true);
    setSaveFailure(null);
    setStatus("Сохраняем решение…");
    try {
      const saved = await api.saveDecision(action);
      // Показываем то, что вернулось из хранилища, а не локальное состояние.
      const reloaded = await api.getRequest(requestId);
      if (activeRequest.current !== requestId) return;
      pendingDecision.current = null;
      setDecisions(reloaded.decisions);
      setHistory(reloaded);
      setFreshId(saved.decisionId);
      setRevising(false);
      setStatus(`Сохранено в ${formatTime(saved.savedAt)}. Определение сервиса осталось без изменений.`
        + (saved.persistent ? "" : " Хранилище браузера недоступно: запись пропадёт после перезагрузки страницы."));
    } catch (error) {
      if (activeRequest.current !== requestId) return;
      setSaveFailure({ type, individualId, message: errorText(error) });
      setStatus("Не удалось проверить сохранение. Повторите попытку — решение не продублируется.");
    } finally {
      setSaving(false);
    }
  }

  function decide() {
    if (!selectedId || !byId.has(selectedId) || !recognition) return;
    void save(selectedId === recognition.candidates[0]?.individualId ? "confirm" : "correct", selectedId);
  }

  // Файл можно бросить в любое место страницы или вставить из буфера.
  const uploadRef = useRef(startUpload);
  uploadRef.current = startUpload;
  useEffect(() => {
    let depth = 0;
    const hasFiles = (event: DragEvent) => event.dataTransfer?.types.includes("Files") ?? false;
    const onEnter = (event: DragEvent) => { if (hasFiles(event)) { depth += 1; setDragOver(true); } };
    const onLeave = () => { depth = Math.max(0, depth - 1); if (depth === 0) setDragOver(false); };
    const onOver = (event: DragEvent) => { if (hasFiles(event)) event.preventDefault(); };
    const onDrop = (event: DragEvent) => {
      if (!event.dataTransfer?.files.length) return;
      event.preventDefault();
      depth = 0;
      setDragOver(false);
      void uploadRef.current(event.dataTransfer.files[0]);
    };
    const onPaste = (event: ClipboardEvent) => {
      const file = [...(event.clipboardData?.files ?? [])].find((item) => item.type.startsWith("image/"));
      if (!file) return;
      event.preventDefault();
      void uploadRef.current(file);
    };
    document.addEventListener("dragenter", onEnter);
    document.addEventListener("dragleave", onLeave);
    document.addEventListener("dragover", onOver);
    document.addEventListener("drop", onDrop);
    document.addEventListener("paste", onPaste);
    return () => {
      document.removeEventListener("dragenter", onEnter);
      document.removeEventListener("dragleave", onLeave);
      document.removeEventListener("dragover", onOver);
      document.removeEventListener("drop", onDrop);
      document.removeEventListener("paste", onPaste);
    };
  }, []);

  const pickFile = () => fileInput.current?.click();
  const working = photo && image;
  const decided = decisions.length > 0 && !revising;
  const step = phase === "start" ? 0 : phase === "results" ? 2 : 1;
  const catalogBusy = jobProgress?.state === "queued" || jobProgress?.state === "running" || jobProgress?.state === "validating";

  return (
    <>
      <a className="skip" href="#sheet">К основному содержимому</a>

      <header className="bar">
        <a className="wordmark" href="./" aria-label="Особь — на главную">
          <span className="wordmark-name">Особь</span>
          <span className="wordmark-sub">лошади Пржевальского</span>
        </a>
        {catalog?.demo ? <span className="demo-badge">Демо</span> : null}
        <Steps current={step} complete={decided && phase === "results"} onBack={(index) => (index === 0 ? restart() : cancelSearch())} />
        <button type="button" className="btn btn-line bar-upload" onClick={pickFile} hidden={!working} aria-label="Загрузить фото">
          <Icon name="upload" /><span>Загрузить фото</span>
        </button>
        <input
          ref={fileInput}
          type="file"
          accept={ACCEPTED_TYPES}
          hidden
          onChange={(event) => {
            const file = event.target.files?.[0];
            event.target.value = "";
            void startUpload(file);
          }}
        />
      </header>

      <CatalogJobStatus value={jobProgress} disconnected={progressError} />
      {jobNotice && <p className="catalog-notice" role={jobNotice.failed ? "alert" : "status"}>{jobNotice.text}</p>}

      <main className={phase === "results" ? "desk has-rail" : "desk"}>
        <section className="sheet" id="sheet" ref={sheetRef} tabIndex={-1} aria-busy={phase === "searching"}>
          {!working ? (
            <><StartView
              catalog={catalog}
              catalogError={catalogError}
              uploadError={uploadError}
              dragOver={dragOver}
              onRetryCatalog={() => void loadCatalog()}
              onExample={(example) => void startExample(example)}
              onPickFile={pickFile}
            />
            {history && api.getCatalogProgress && catalog && <details className="catalog-history">
              <summary>Последнее распознавание</summary>
              <Slips recognition={history.recognition} decisions={history.decisions} byId={historyById}
                freshId={null} saveError={null} onRetry={() => undefined} />
            </details>}</>
          ) : phase === "searching" && target ? (
            <LoadingView
              image={image}
              box={target.box}
              polygon={detect.status === "done" ? detect.instances.find((item) => item.instanceId === target.instanceId)?.polygon ?? null : null}
              individuals={catalog?.individuals ?? []}
              onCancel={cancelSearch}
            />
          ) : (
            <div className="view view-work">
              <div className="work-head">
                <button type="button" className="btn btn-quiet" onClick={restart}>
                  <Icon name="back" /><span>Другое фото</span>
                </button>
                <p className="work-title">{photo.title}</p>
                {phase === "results" && (
                  <button type="button" className="btn btn-ghost btn-sm work-retarget" onClick={() => setPhase("target")}>
                    <Icon name="frame" /><span>Другая лошадь</span>
                  </button>
                )}
              </div>
              {phase === "results" && recognition && catalog ? (
                <Candidates
                  key={recognition.requestId}
                  catalog={catalog}
                  byId={byId}
                  recognition={recognition}
                  selectedId={selectedId}
                  locked={saving || decided}
                  onSelect={(id) => !saving && !decided && setSelectedId(id)}
                  onUnknown={() => void save("unknown", null)}
                >
                  <CompareStep
                    image={image}
                    target={recognition.target}
                    side={recognition.side}
                    individual={selectedId ? byId.get(selectedId) : undefined}
                  />
                </Candidates>
              ) : (
                <TargetStep
                  photo={photo}
                  detect={detect}
                  target={target}
                  manual={manual}
                  error={targetError}
                  onSelectInstance={(instance) => selectTarget({ box: instance.box, instanceId: instance.instanceId })}
                  onDraw={(box) => selectTarget({ box, instanceId: null })}
                  onDrawEnd={endDraw}
                  onWholeFrame={() => selectTarget({ box: { ...WHOLE_FRAME }, instanceId: null })}
                  onManual={switchManual}
                  onRetryDetect={() => void runDetect(photo, image)}
                  onSearch={() => target && void runSearch(target, photo, image)}
                />
              )}
            </div>
          )}
        </section>

        {phase === "results" && recognition && catalog && (
          <aside className="rail" aria-label="Решение">
            <DecisionPanel
              byId={byId}
              recognition={recognition}
              selectedId={selectedId && byId.has(selectedId) ? selectedId : null}
              decided={decided}
              saving={saving}
              status={status}
              freshId={freshId}
              slips={
                <Slips
                  recognition={recognition}
                  decisions={decisions}
                  byId={historyById}
                  freshId={freshId}
                  saveError={saveFailure?.message ?? null}
                  onRetry={() => saveFailure && void save(saveFailure.type, saveFailure.individualId)}
                />
              }
              onDecide={decide}
              onUnknown={() => void save("unknown", null)}
              onRestart={restart}
              onRevise={() => { setRevising(true); setStatus(""); setFreshId(null); }}
            />
            {jobProgress && <NewIndividual
              draft={draft}
              individuals={catalog.individuals}
              currentRequestId={photo?.file ? recognition.requestId : null}
              code={operatorCode}
              onCode={setOperatorCode}
              busy={jobBusy}
              catalogBusy={catalogBusy}
              onSubmit={submitCatalog}
              onAddCurrent={() => {
                if (!photo?.file || !image || draft.length >= MAX_PHOTOS || draft.some((d) => d.requestId === recognition.requestId)) return;
                setDraft([...draft, { requestId: recognition.requestId, thumb: cropThumb(image, recognition.target.box) }]);
              }}
              onRemove={(requestId) => setDraft(draft.filter((d) => d.requestId !== requestId))}
              onClear={() => setDraft([])}
            />}
          </aside>
        )}
      </main>

      {catalog && jobProgress && <CatalogOperations individuals={catalog.individuals} code={operatorCode} onCode={setOperatorCode}
        onSubmit={submitCatalog} busy={jobBusy} progress={jobProgress} />}

      <footer className="foot">
        {!jobProgress && <details className="catalog-preview">
          <summary>Управление каталогом</summary>
          <p>Изменения каталога и дообучение пока недоступны.</p>
          <ul>
            <li>Добавить снимки к существующей лошади</li>
            <li>Зарегистрировать новую особь</li>
            <li>Исключить особь из поиска без удаления фотографий</li>
            <li>Следить за обработкой снимков и дообучением</li>
          </ul>
        </details>}
        <p className="team-credit">команда <strong>CUshki</strong></p>
        <p className="sound-credit">Звук: Lemasson A. и др., PLOS ONE, 2015 · <a href="https://creativecommons.org/licenses/by/4.0/deed.ru" target="_blank" rel="noopener noreferrer">CC BY 4.0</a>, обрезан</p>
      </footer>
    </>
  );
}
