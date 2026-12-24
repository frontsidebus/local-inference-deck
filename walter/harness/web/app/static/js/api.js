/* Same-origin JSON API client. Errors carry the server's message, which is shown as text.
   Every request that changes state is JSON, DELETE included: the server refuses anything else. */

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
    throw new ApiError(0, "network", "the harness is unreachable");
  }
  let body = null;
  try { body = await r.json(); } catch { /* not JSON, or 204 */ }
  // the edge answers an expired session with a redirect or 401: reload to sign in again
  if (r.status === 401 || r.redirected) {
    throw new ApiError(401, "signed_out", "session expired: reload the page to sign in again");
  }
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

const write = (method) => (path, body = {}) =>
  send(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

export const post = write("POST");
export const put = write("PUT");
export const patch = write("PATCH");
export const del = write("DELETE");

/* A path segment from an id or a slug */
export const seg = (v) => encodeURIComponent(String(v));
