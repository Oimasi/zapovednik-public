import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { horseNotesApi } from "../api/index.ts";
import { deleteLocalNote, MAX_NOTE_TEXT, normalizeNote, readLocalNotes, saveLocalNote, type HorseNotesApi, type SharedNote } from "../api/notes.ts";
import { ApiError, errorText } from "../lib/errors.ts";

function LocalNotes({ horseId }: { horseId: string }) {
  const inputId = useId();
  const input = useRef<HTMLTextAreaElement>(null);
  const [notes, setNotes] = useState(() => {
    try { return readLocalNotes(localStorage, horseId); } catch { return null; }
  });
  const [draft, setDraft] = useState("");
  const [editId, setEditId] = useState<string>();
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");

  function save(event: FormEvent) {
    event.preventDefault();
    setStatus("");
    try {
      setNotes(saveLocalNote(localStorage, horseId, draft, editId));
      setDraft("");
      setEditId(undefined);
      setError("");
      setStatus("Личная заметка сохранена.");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Браузер не сохранил заметку. Черновик оставлен в поле.");
      input.current?.focus();
    }
  }

  function remove(id: string) {
    if (!window.confirm("Удалить личную заметку?")) return;
    setStatus("");
    try {
      setNotes(deleteLocalNote(localStorage, horseId, id));
      if (editId === id) { setDraft(""); setEditId(undefined); }
      setError("");
      setStatus("Личная заметка удалена.");
      input.current?.focus();
    } catch { setError("Браузер не смог удалить заметку."); }
  }

  return <div className="notes-panel">
    <p className="notes-hint" id={`${inputId}-hint`}>Только в этом браузере. На сервер не отправляются.</p>
    {notes?.length === 0 && <p className="notes-hint">У этой лошади пока нет личных заметок.</p>}
    {!!notes?.length && <ul className="notes-list">
      {notes.map((note, index) => <li key={note.id}>
        <p className="note-text">{note.text}</p>
        <div className="notes-controls">
          <button type="button" className="btn btn-quiet btn-sm" aria-label={`Редактировать личную заметку ${index + 1}`}
            onClick={() => { setDraft(note.text); setEditId(note.id); setError(""); setStatus(""); input.current?.focus(); }}>Редактировать</button>
          <button type="button" className="btn btn-quiet btn-sm" aria-label={`Удалить личную заметку ${index + 1}`}
            onClick={() => remove(note.id)}>Удалить</button>
        </div>
      </li>)}
    </ul>}
    <form className="notes-form" onSubmit={save}>
      <label htmlFor={inputId}>{editId ? "Редактирование личной заметки" : "Личная заметка"}</label>
      <textarea ref={input} id={inputId} rows={2} value={draft} autoComplete="off" spellCheck={false}
        aria-describedby={`${inputId}-hint ${inputId}-limit ${inputId}-error`}
        onChange={(event) => { setDraft(event.target.value); setError(""); setStatus(""); }} />
      <p className="notes-hint" id={`${inputId}-limit`}>До {MAX_NOTE_TEXT} символов.</p>
      <p className="notes-error" role="alert" id={`${inputId}-error`}>{error || (notes === null ? "Не удалось прочитать личные заметки в этом браузере." : "")}</p>
      <div className="notes-controls">
        <button className="btn btn-ghost btn-sm" type="submit">{editId ? "Сохранить изменения" : "Сохранить для себя"}</button>
        {editId && <button className="btn btn-quiet btn-sm" type="button" onClick={() => {
          setDraft(""); setEditId(undefined); setError(""); input.current?.focus();
        }}>Отмена</button>}
      </div>
    </form>
    <p className="notes-status" role="status">{status}</p>
  </div>;
}

function PublicNotes({ api, horseId, active }: { api: HorseNotesApi; horseId: string; active: boolean }) {
  const inputId = useId();
  const input = useRef<HTMLTextAreaElement>(null);
  const [draft, setDraft] = useState("");
  const [notes, setNotes] = useState<SharedNote[]>([]);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const attempt = useRef<{ key: string; text: string }>(undefined);

  useEffect(() => {
    if (!active) return;
    let ignore = false;
    setLoading(true);
    setLoadError("");
    api.listHorseNotes(horseId).then((list) => {
      if (!ignore) { setNotes(list); setLoading(false); }
    }, (err: unknown) => {
      if (!ignore) { setLoadError(errorText(err)); setLoading(false); }
    });
    return () => { ignore = true; };
  }, [active, api, horseId, refresh]);

  async function publish(event: FormEvent) {
    event.preventDefault();
    if (busy || loading || loadError) return;
    setError("");
    setStatus("");
    setBusy(true);
    try {
      const text = normalizeNote(draft);
      if (attempt.current?.text !== text) attempt.current = { text, key: crypto.randomUUID() };
      await api.publishHorseNote(horseId, text, attempt.current.key);
      setDraft("");
      attempt.current = undefined;
      setStatus("Заметка опубликована для всех.");
      setRefresh((n) => n + 1);
    } catch (err) {
      setError(`${errorText(err)} Черновик оставлен в поле.`);
      input.current?.focus();
    } finally { setBusy(false); }
  }

  async function remove(noteId: string) {
    if (busy || !window.confirm("Удалить заметку для всех?")) return;
    setError("");
    setStatus("");
    setBusy(true);
    try {
      await api.deleteHorseNote(horseId, noteId);
      setNotes((current) => current.filter((note) => note.id !== noteId));
      setStatus("Общая заметка удалена.");
      setRefresh((n) => n + 1);
      input.current?.focus();
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  return <div className="notes-panel">
    <p className="notes-hint" id={`${inputId}-hint`}>Видны всем посетителям. Это наблюдения, а не сведения паспорта. Не указывайте имена людей, контакты и другие личные данные.</p>
    <p className="notes-error" role="alert">{loadError && `Не удалось загрузить общие заметки. ${loadError}`}</p>
    {loadError && <button className="btn btn-ghost btn-sm" type="button" onClick={() => setRefresh((n) => n + 1)}>Повторить загрузку</button>}
    {loading && <p className="notes-hint" role="status">Загружаем общие заметки…</p>}
    {!loading && !loadError && notes.length === 0 && <p className="notes-hint">У этой лошади пока нет общих заметок.</p>}
    {!loadError && notes.length > 0 && <ul className="notes-list">
      {notes.map((note, index) => <li key={note.id}>
        <p className="note-text">{note.text}</p>
        {note.canDelete && <button type="button" className="btn btn-quiet btn-sm" disabled={busy || loading}
          aria-label={`Удалить общую заметку ${index + 1}`} onClick={() => void remove(note.id)}>Удалить</button>}
      </li>)}
    </ul>}
    <form className="notes-form" onSubmit={(event) => void publish(event)}>
      <label htmlFor={inputId}>Общая заметка</label>
      <textarea ref={input} id={inputId} rows={2} value={draft} readOnly={busy} autoComplete="off"
        aria-describedby={`${inputId}-hint ${inputId}-limit ${inputId}-error`}
        onChange={(event) => { setDraft(event.target.value); setError(""); setStatus(""); }} />
      <p className="notes-hint" id={`${inputId}-limit`}>До {MAX_NOTE_TEXT} символов. Удалить публикацию можно из этого браузера, пока действует сессия сайта.</p>
      <p className="notes-error" role="alert" id={`${inputId}-error`}>{error}</p>
      <button className="btn btn-ghost btn-sm" type="submit" disabled={busy || loading || !!loadError}>Опубликовать для всех</button>
    </form>
    <p className="notes-status" role="status">{busy ? "Обрабатываем запрос…" : status}</p>
  </div>;
}

export function HorseNotes({ horseId }: { horseId: string }) {
  const title = useId();
  const [shared, setShared] = useState(false);
  return <section className="horse-notes" aria-labelledby={title}>
    <h3 id={title}>Заметки</h3>
    <div className="notes-controls" role="group" aria-label="Видимость заметок">
      <button type="button" className="btn btn-ghost btn-sm" aria-pressed={!shared} onClick={() => setShared(false)}>Личные</button>
      <button type="button" className="btn btn-ghost btn-sm" aria-pressed={shared} onClick={() => setShared(true)}>Общие</button>
    </div>
    <div hidden={shared}><LocalNotes horseId={horseId} /></div>
    <div hidden={!shared}>
      {horseNotesApi ? <PublicNotes api={horseNotesApi} horseId={horseId} active={shared} />
        : <p className="notes-hint">Общие заметки недоступны без подключения к сайту.</p>}
    </div>
  </section>;
}
