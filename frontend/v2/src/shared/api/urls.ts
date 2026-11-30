/** URL 构造：下载走签发的临时链接（文件库）或公开页下载端点。 */

export function downloadLinksUrl(): string {
  return "/api/v2/files/download-links";
}

/** 后端只返回相对路径；绝对化在前端拼 origin（后端不感知外部访问域名与反代前缀）。 */
export function absoluteUrl(relative: string): string {
  return `${window.location.origin}${relative}`;
}

export function publicShareDownloadUrl(code: string): string {
  return `/api/s/${encodeURIComponent(code)}/download`;
}
