// Thin fetch wrapper. Session is an HttpOnly cookie, so nothing to attach.
export class ApiError extends Error {
  constructor(status, detail, data) {
    super(typeof detail === 'string' ? detail : JSON.stringify(detail));
    this.status = status;
    this.data = data;
  }
}

async function request(method, path, body, opts = {}) {
  const init = { method, credentials: 'same-origin', headers: {} };
  if (body instanceof FormData) {
    init.body = body;
  } else if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const res = await fetch(`/api${path}`, init);
  let data = null;
  const text = await res.text();
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!res.ok) {
    if (res.status === 401 && !opts.allow401) window.dispatchEvent(new Event('panel:unauthorized'));
    if (res.status === 423) window.dispatchEvent(new Event('panel:setup-required'));
    const detail = data?.detail ?? res.statusText;
    throw new ApiError(res.status, Array.isArray(detail) ? detail.map((d) => d.msg).join('; ') : detail, data);
  }
  return data;
}

export const api = {
  get: (p, o) => request('GET', p, undefined, o),
  post: (p, b, o) => request('POST', p, b ?? {}, o),
  put: (p, b, o) => request('PUT', p, b ?? {}, o),
  del: (p, o) => request('DELETE', p, undefined, o),
};

export const errMsg = (e) => e?.message || String(e);
