const DEFAULT_LOGIN_REDIRECT = "/tasks";

export function resolveLoginRedirect(from: string | undefined): string {
  if (!from) return DEFAULT_LOGIN_REDIRECT;
  try {
    const currentOrigin = window.location.origin;
    const target = new URL(from, currentOrigin);
    if (target.origin !== currentOrigin || target.pathname === "/login") {
      return DEFAULT_LOGIN_REDIRECT;
    }
    return `${target.pathname}${target.search}${target.hash}`;
  } catch {
    return DEFAULT_LOGIN_REDIRECT;
  }
}
