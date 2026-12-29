import type { ApiError } from "./types";

/** 客户端唯一 fetch 入口：统一 headers、错误解析、401 登出回调、网络异常中文映射。 */

export class ApiRequestError extends Error {
  readonly code: string;
  readonly status: number;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "ApiRequestError";
    this.status = status;
    this.code = code;
  }
}

type UnauthorizedHandler = () => void;

let onUnauthorized: UnauthorizedHandler | null = null;

export function setUnauthorizedHandler(handler: UnauthorizedHandler | null): void {
  onUnauthorized = handler;
}

/** 触发已注册的未授权处理器，供 client 之外检测到会话失效的通道（如 WS 4401）复用同一登出链路。 */
export function triggerUnauthorized(): void {
  onUnauthorized?.();
}

const NETWORK_MESSAGE = "网络异常，请检查连接后重试";

/** 成功响应体无法按 JSON 解析时的统一中文文案（G4.1：不把解析异常的英文原文带给用户）。 */
const INVALID_BODY_MESSAGE = "服务器返回了无效数据，请稍后重试";

function isAbortError(error: unknown): boolean {
  return (
    (error instanceof DOMException || error instanceof Error) &&
    error.name === "AbortError"
  );
}

export interface RequestOptions {
  signal?: AbortSignal;
  /** 附加请求头（公开分享页的 Bearer 访问令牌）。 */
  headers?: Record<string, string>;
  /** 401 不触发全局登出回调，由调用方自己处理（会话刷新用它丢弃慢到的旧响应）。 */
  skipUnauthorized?: boolean;
}

async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  options?: RequestOptions,
): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      method,
      headers: {
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        ...options?.headers,
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: "same-origin",
      signal: options?.signal,
    });
  } catch (error) {
    // G4.2：主动取消与 AbortError 原样传播，只有真实网络失败映射为 network_error。
    if (options?.signal?.aborted === true || isAbortError(error)) throw error;
    throw new ApiRequestError(0, "network_error", NETWORK_MESSAGE);
  }
  if (response.status === 401) {
    const bearer = options?.headers?.Authorization !== undefined;
    const skipUnauthorized = options?.skipUnauthorized === true;
    // 带 Bearer 令牌的是公开分享访问，401 属于页面内业务结果，不触发会话登出。
    if (!bearer && !skipUnauthorized) onUnauthorized?.();
    const error = await parseError(response);
    // 会话 401 沿用 归档参考 固定文案（登录页自行覆盖为“用户名或密码无效”）。
    const fallback = bearer ? "请先登录" : "会话已过期，请重新登录";
    const message = bearer || skipUnauthorized ? (error?.message ?? fallback) : fallback;
    throw new ApiRequestError(401, error?.code ?? "unauthenticated", message);
  }

  if (!response.ok) {
    const error = await parseError(response);
    throw new ApiRequestError(
      response.status,
      error?.code ?? `http_${response.status}`,
      error?.message ?? httpFallbackMessage(response.status),
    );
  }

  if (response.status === 204) {
    return undefined as T;
  }
  try {
    return (await response.json()) as T;
  } catch {
    // G4.1：成功但非 JSON 的响应转成中文业务错误，不泄漏解析异常原文。
    throw new ApiRequestError(response.status, "invalid_response", INVALID_BODY_MESSAGE);
  }
}

async function parseError(response: Response): Promise<ApiError | null> {
  try {
    const payload = (await response.json()) as { error?: ApiError };
    if (payload?.error && typeof payload.error.code === "string") {
      return payload.error;
    }
    return null;
  } catch {
    return null;
  }
}

function httpFallbackMessage(status: number): string {
  if (status >= 500) return "服务器错误，请稍后重试";
  if (status === 404) return "资源不存在";
  if (status === 403) return "没有执行该操作的权限";
  if (status === 429) return "请求过于频繁，请稍后重试";
  if (status >= 400) return "请求无效";
  return `请求失败（${status}）`;
}

export const api = {
  get: <T>(path: string, options?: RequestOptions) => request<T>("GET", path, undefined, options),
  post: <T>(path: string, body?: unknown, options?: RequestOptions) =>
    request<T>("POST", path, body, options),
  put: <T>(path: string, body?: unknown, options?: RequestOptions) =>
    request<T>("PUT", path, body, options),
  patch: <T>(path: string, body?: unknown, options?: RequestOptions) =>
    request<T>("PATCH", path, body, options),
  del: <T>(path: string, body?: unknown, options?: RequestOptions) =>
    request<T>("DELETE", path, body, options),
};

/** 统一错误文案：只有受控的 ApiRequestError 使用自身中文文案，其余异常回退调用方文案。 */
export function errorMessage(caught: unknown, fallback: string): string {
  return caught instanceof ApiRequestError ? caught.message : fallback;
}
