export interface ApiErrorInput {
  code: string;
  message: string;
  requestId?: string | null;
  status?: number | null;
  retryable?: boolean;
}

export interface ApiErrorJson {
  code: string;
  message: string;
  request_id: string | null;
  status: number | null;
  retryable: boolean;
}

/**
 * Normalized error surfaced to every CommerceMind frontend.
 *
 * `request_id` is kept as a first-class field so pages can show a safe support
 * reference without exposing raw backend responses or credentials.
 */
export class ApiError extends Error {
  readonly code: string;
  readonly requestId: string | null;
  readonly status: number | null;
  readonly retryable: boolean;

  constructor(input: ApiErrorInput) {
    super(input.message);
    this.name = "ApiError";
    this.code = input.code;
    this.requestId = input.requestId ?? null;
    this.status = input.status ?? null;
    this.retryable = input.retryable ?? false;
  }

  toJSON(): ApiErrorJson {
    return {
      code: this.code,
      message: this.message,
      request_id: this.requestId,
      status: this.status,
      retryable: this.retryable,
    };
  }
}
