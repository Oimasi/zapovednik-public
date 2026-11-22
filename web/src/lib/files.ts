export const MAX_FILE_BYTES = 20 * 1024 * 1024;
export const MIN_SIDE_PX = 200;
export const ACCEPTED_TYPES = "image/jpeg,image/png,image/webp";

export type ImageKind = "jpeg" | "png" | "webp";

/** Тип изображения по сигнатуре файла, а не по расширению или MIME. */
export function sniffImageType(bytes: Uint8Array): ImageKind | null {
  if (bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) return "jpeg";
  if (bytes[0] === 0x89 && bytes[1] === 0x50 && bytes[2] === 0x4e && bytes[3] === 0x47) return "png";
  const ascii = String.fromCharCode(...bytes.slice(0, 12));
  if (ascii.startsWith("RIFF") && ascii.slice(8, 12) === "WEBP") return "webp";
  return null;
}

/** Проверка файла до декодирования. Возвращает текст ошибки или null. */
export async function checkUploadFile(file: Blob): Promise<string | null> {
  if (file.size > MAX_FILE_BYTES) {
    return `Файл весит ${(file.size / 1024 / 1024).toFixed(1)} МБ. Можно до 20 МБ — уменьшите снимок или выберите другой.`;
  }
  const head = new Uint8Array(await file.slice(0, 12).arrayBuffer());
  if (!sniffImageType(head)) {
    return "Это не похоже на фотографию в формате JPEG, PNG или WebP. Выберите другой файл.";
  }
  return null;
}

/** Проверка размеров уже декодированного изображения. */
export function checkImageSize(width: number, height: number): string | null {
  if (Math.min(width, height) < MIN_SIDE_PX) {
    return `Снимок слишком маленький (${width}×${height} пикселей). Нужно хотя бы ${MIN_SIDE_PX} пикселей по короткой стороне.`;
  }
  return null;
}
