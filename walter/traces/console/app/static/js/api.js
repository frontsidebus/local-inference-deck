/* Same-origin JSON API client. Errors carry the server's message, which is shown as text. */

export class ApiError extends Error {
  constructor(status, code, message, detail = null) {
    super(message);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

async function send(path, init) {
  let r;
  try {
    r = await fetch(path, { credentials: "same-origin", cache: "no-store", ...init });
  } catch {
    throw new ApiError(0, "network", "the console is unreachable");
  }
  // oauth2-proxy answers an expired session with a redirect or 401: reload to sign in again
  if (r.status === 401 || r.redirected) {
    throw new ApiError(401, "signed_out", "session expired: reload the page to sign in again");
  }
  let body = null;
  try { body = await r.json(); } catch { /* not JSON */ }
  if (!r.ok) {
    const e = body && body.error;
    throw new ApiError(r.status, (e && e.code) || "http_" + r.status, (e && e.message) || "request failed (" + r.status + ")", e || null);
  }
  return body;
}

export const get = (path, params = {}) => {
  const qs = new URLSearchParams(Object.entries(params).filter(([, v]) => v != null && v !== "")).toString();
  return send(qs ? path + "?" + qs : path);
};

export const post = (path, body) =>
  send(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
