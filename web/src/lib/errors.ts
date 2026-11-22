export class ApiError extends Error {
  readonly retryable: boolean;

  constructor(message: string, { retryable = false }: { retryable?: boolean } = {}) {
    super(message);
    this.name = "ApiError";
    this.retryable = retryable;
  }
}

export function errorText(error: unknown): string {
  return error instanceof ApiError ? error.message : "Непредвиденная ошибка";
}
