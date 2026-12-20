/** Names only. The operator secret and session key never leave the server. */

export const SESSION_COOKIE = "airgap_operator";
export const CSRF_COOKIE = "airgap_operator_csrf";
export const CSRF_HEADER = "x-airgap-csrf";

export function readCookie(cookieHeader: string, name: string): string {
  for (const part of cookieHeader.split(";")) {
    const index = part.indexOf("=");
    if (index === -1) {
      continue;
    }
    if (part.slice(0, index).trim() === name) {
      return decodeURIComponent(part.slice(index + 1).trim());
    }
  }
  return "";
}
