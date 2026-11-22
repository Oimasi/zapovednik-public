import { ApiError } from "../lib/errors.ts";

export const MAX_NOTE_TEXT = 600;
export const NOTES_LIST_LIMIT = 30;
export const NOTE_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

interface LocalNote {
  id: string;
  text: string;
}

export interface SharedNote extends LocalNote {
  createdAt: string;
  canDelete: boolean;
}

export interface HorseNotesApi {
  listHorseNotes(horseId: string): Promise<SharedNote[]>;
  publishHorseNote(horseId: string, text: string, key: string): Promise<SharedNote>;
  deleteHorseNote(horseId: string, noteId: string): Promise<void>;
}

export function normalizeNote(text: string): string {
  const value = text.replace(/\r\n?/g, "\n").replace(/^[ \n\t\u00a0]+|[ \n\t\u00a0]+$/g, "");
  if (!/\P{White_Space}/u.test(value) || Array.from(value).length > MAX_NOTE_TEXT || /[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]/u.test(value)) {
    throw new ApiError(`Введите от 1 до ${MAX_NOTE_TEXT} символов обычного текста.`);
  }
  return value;
}

type NoteStorage = Pick<Storage, "getItem" | "setItem">;
const localKey = (horseId: string) => `osob:horse-notes:local:v1:${horseId}`;

export function readLocalNotes(storage: NoteStorage, horseId: string): LocalNote[] {
  const raw = storage.getItem(localKey(horseId));
  if (raw === null) return [];
  const notes: unknown = JSON.parse(raw);
  if (!Array.isArray(notes) || notes.length > NOTES_LIST_LIMIT || notes.some((n) =>
    !n || typeof n.id !== "string" || !NOTE_ID.test(n.id) || typeof n.text !== "string" || normalizeNote(n.text) !== n.text)) {
    throw new Error("Invalid local notes");
  }
  return notes;
}

export function saveLocalNote(storage: NoteStorage, horseId: string, draft: string, editId?: string): LocalNote[] {
  const text = normalizeNote(draft);
  const notes = readLocalNotes(storage, horseId);
  if (editId && !notes.some((note) => note.id === editId)) throw new ApiError("Эта заметка уже удалена.");
  if (!editId && notes.length >= NOTES_LIST_LIMIT) throw new ApiError("Удалите старую заметку, чтобы добавить новую.");
  const next = editId ? notes.map((note) => note.id === editId ? { id: editId, text } : note)
    : [{ id: crypto.randomUUID(), text }, ...notes];
  storage.setItem(localKey(horseId), JSON.stringify(next));
  return next;
}

export function deleteLocalNote(storage: NoteStorage, horseId: string, noteId: string): LocalNote[] {
  const notes = readLocalNotes(storage, horseId).filter((note) => note.id !== noteId);
  storage.setItem(localKey(horseId), JSON.stringify(notes));
  return notes;
}
