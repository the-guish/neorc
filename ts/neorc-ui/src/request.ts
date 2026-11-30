// The request helper: same-origin requests, JSON writes, one error shape.
//
// The browser sends the session cookie, and an `Origin` that the manager
// checks a write against. Every refusal becomes an `ApiError` with the
// manager's `error` and `detail`. A 401 tells the listeners of
// `onUnauthorized` first: the page then shows the sign-in.

/** A refusal of the manager: `error` names its exception, `detail` says why. */
export class ApiError extends Error {
  readonly status: number;
  readonly error: string;
  readonly detail: string;

  constructor(status: number, error: string, detail: string) {
    super(`${status} ${error}: ${detail}`);
    this.name = "ApiError";
    this.status = status;
    this.error = error;
    this.detail = detail;
  }
}

/** The sentence to show a person when a call did not work. */
export function detailOf(failure: unknown): string {
  if (failure instanceof ApiError) return failure.detail;
  if (failure instanceof Error) return failure.message;
  return String(failure);
}

const unauthorized = new Set<() => void>();

/** Call `listener` whenever a request is answered 401; returns the stop. */
export function onUnauthorized(listener: () => void): () => void {
  unauthorized.add(listener);
  return () => {
    unauthorized.delete(listener);
  };
}

async function refused(response: Response): Promise<ApiError> {
  if (response.status === 401) {
    for (const listener of [...unauthorized]) listener();
  }
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    // Not JSON: a proxy's page, say. The status still names the failure.
  }
  if (
    typeof body === "object" &&
    body !== null &&
    typeof (body as { error?: unknown }).error === "string" &&
    typeof (body as { detail?: unknown }).detail === "string"
  ) {
    const { error, detail } = body as { error: string; detail: string };
    return new ApiError(response.status, error, detail);
  }
  return new ApiError(
    response.status,
    `HTTP${response.status}`,
    `The server answered ${response.status} ${response.statusText}`.trim(),
  );
}

export type Query = Record<
  string,
  string | number | boolean | readonly string[] | null | undefined
>;

/**
 * The path with its query; an undefined or null value is left out, and a
 * list gives its name once for each of its values.
 */
function withQuery(path: string, query: Query | undefined): string {
  const search = new URLSearchParams();
  for (const [name, value] of Object.entries(query ?? {})) {
    if (value === undefined || value === null) continue;
    if (typeof value === "object") for (const each of value) search.append(name, each);
    else search.set(name, String(value));
  }
  const tail = search.toString();
  return tail === "" ? path : `${path}?${tail}`;
}

async function request<T>(path: string, init: RequestInit, query?: Query): Promise<T> {
  if (!path.startsWith("/") || path.startsWith("//")) {
    throw new TypeError(`a path on this origin starts with one "/": ${path}`);
  }
  const response = await fetch(withQuery(path, query), {
    ...init,
    credentials: "same-origin",
  });
  if (!response.ok) throw await refused(response);
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export function getJson<T>(path: string, query?: Query, signal?: AbortSignal): Promise<T> {
  const init: RequestInit = { method: "GET", headers: { accept: "application/json" } };
  if (signal !== undefined) init.signal = signal;
  return request<T>(path, init, query);
}

/** A POST with a JSON body; `{}` when there is none. */
export function postJson<T>(path: string, body: unknown = {}): Promise<T> {
  return request<T>(path, {
    method: "POST",
    headers: { accept: "application/json", "content-type": "application/json" },
    body: JSON.stringify(body),
  });
}
