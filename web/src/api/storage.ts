import { emptyStore, type DemoStorage, type DemoStore } from "./demo.ts";

// v2: записи с ракурсом, процентами и целью; записи v1 несовместимы и не читаются.
const STORE_KEY = "osob.demo.v2";

export function createBrowserStorage(getStorage: () => Pick<Storage, "getItem" | "setItem">): DemoStorage {
  let memoryStore = emptyStore();
  // После отказа не читаем устаревшую копию поверх новых записей в памяти.
  let persistent = true;

  return {
    read(): DemoStore {
      if (persistent) {
        try {
          const raw = getStorage().getItem(STORE_KEY);
          if (raw !== null) {
            const parsed = JSON.parse(raw) as DemoStore | null;
            if (!parsed || !parsed.requests || typeof parsed.requests !== "object"
              || Array.isArray(parsed.requests) || !Array.isArray(parsed.decisions)) {
              throw new Error("Повреждено демо-хранилище");
            }
            memoryStore = parsed;
          }
        } catch {
          persistent = false;
        }
      }
      return structuredClone(memoryStore);
    },
    write(store: DemoStore): boolean {
      memoryStore = structuredClone(store);
      if (!persistent) return false;
      try {
        getStorage().setItem(STORE_KEY, JSON.stringify(store));
        return true;
      } catch {
        persistent = false;
        return false;
      }
    },
  };
}
