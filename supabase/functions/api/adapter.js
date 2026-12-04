/**
 * Lets the Vercel-style handlers in _shared/ answer a web Request.
 *
 * They are written as handler(req, res). From `req` they read method,
 * headers (lower-case names), body (parsed JSON or a string) and query; on
 * `res` they call setHeader(), status() and json(). This file builds those
 * two objects from a Request and turns what the handler did into a Response.
 *
 * Plain JavaScript with no Deno-only calls, so tests/edge_api_test.mjs runs
 * it under Node. index.ts only wires it to Deno.serve.
 */
import { EDGE_MARK, EDGE_MARK_HEADER, FORWARDED_HEADER, MAX_BODY } from "./_shared/_edge.js";

class BodyTooLarge extends Error {}

// This address is public, so the size limit the Vercel side applies before
// forwarding has to hold here too. The declared length is checked first, then
// the bytes are counted as they arrive, because the length can be missing or
// wrong; nothing beyond the limit is kept.
async function readBody(request) {
  if (Number(request.headers.get("content-length")) > MAX_BODY) throw new BodyTooLarge();
  if (!request.body) return "";
  const reader = request.body.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_BODY) {
      reader.cancel().catch(() => {});
      throw new BodyTooLarge();
    }
    chunks.push(value);
  }
  const all = new Uint8Array(size);
  let at = 0;
  for (const chunk of chunks) {
    all.set(chunk, at);
    at += chunk.byteLength;
  }
  return new TextDecoder().decode(all);
}

export function lastSegment(pathname) {
  const parts = String(pathname || "").split("/").filter(Boolean);
  return parts.length ? parts[parts.length - 1] : "";
}

export async function toNodeReq(request) {
  const url = new URL(request.url);

  const headers = Object.create(null);
  for (const [name, value] of request.headers) headers[name.toLowerCase()] = value;
  // The handlers add `Secure` to the cookie unless this says http. This
  // address is only ever reached over https, and no header from the caller
  // may say otherwise: anyone can call it directly. (The Vercel side drops
  // `Secure` itself for plain-http localhost; see _edge.js.)
  headers["x-forwarded-proto"] = "https";
  // Loop guard: nothing that runs inside this function may forward again.
  headers[FORWARDED_HEADER] = "1";

  const query = Object.create(null);
  for (const [k, v] of url.searchParams) {
    query[k] = k in query ? [].concat(query[k], v) : v;
  }

  // As Vercel does: a JSON body arrives parsed. Anything that doesn't parse
  // stays a string, and the handler's own check answers "body must be JSON".
  let body;
  if (request.method !== "GET" && request.method !== "HEAD") {
    const text = await readBody(request);
    body = text;
    if ((headers["content-type"] || "").toLowerCase().includes("application/json")) {
      try {
        body = JSON.parse(text);
      } catch {
        body = text;
      }
    }
  }

  return { method: request.method, url: url.pathname + url.search, headers, query, body };
}

export function makeRes() {
  const headers = new Map(); // lower-case name -> string | string[]
  const res = {
    statusCode: 200,
    body: null,
    ended: false,
    headers,
    status(code) {
      res.statusCode = Number(code);
      return res;
    },
    setHeader(name, value) {
      headers.set(String(name).toLowerCase(), Array.isArray(value) ? value.map(String) : String(value));
      return res;
    },
    getHeader(name) {
      return headers.get(String(name).toLowerCase());
    },
    removeHeader(name) {
      headers.delete(String(name).toLowerCase());
    },
    json(value) {
      if (!headers.has("content-type")) headers.set("content-type", "application/json; charset=utf-8");
      return res.end(JSON.stringify(value));
    },
    send(value) {
      if (value != null && typeof value === "object" && !(value instanceof Uint8Array)) return res.json(value);
      if (typeof value === "string" && !headers.has("content-type")) {
        headers.set("content-type", "text/plain; charset=utf-8");
      }
      return res.end(value);
    },
    end(value) {
      if (!res.ended) {
        if (value != null) res.body = value;
        res.ended = true;
      }
      return res;
    },
  };
  return res;
}

export function toResponse(res, method = "GET") {
  const headers = new Headers();
  for (const [name, value] of res.headers) {
    // Each Set-Cookie must stay a header of its own; joined with commas
    // browsers would read only the first.
    if (Array.isArray(value)) for (const one of value) headers.append(name, one);
    else headers.set(name, value);
  }
  if (!headers.has("cache-control")) headers.set("cache-control", "no-store");
  headers.set(EDGE_MARK_HEADER, EDGE_MARK);
  const status = Number.isInteger(res.statusCode) && res.statusCode >= 200 && res.statusCode <= 599 ? res.statusCode : 500;
  const empty = method === "HEAD" || status === 204 || status === 205 || status === 304;
  return new Response(empty ? null : res.body == null ? "" : res.body, { status, headers });
}

function plain(status, payload, method) {
  return toResponse(makeRes().status(status).json(payload), method);
}

/**
 * routes: { auth: handler, account: handler, "paper-control": handler }.
 * The last part of the path picks the handler; anything else is a 404. This
 * function only ever answers -- it never calls another address itself.
 */
export function makeHandler(routes) {
  const table = new Map(Object.entries(routes));
  return async function serve(request) {
    let route = "";
    try {
      route = lastSegment(new URL(request.url).pathname);
    } catch {
      // unreadable address: falls through to 404
    }
    const handler = table.get(route);
    if (typeof handler !== "function") return plain(404, { error: "not found" }, request.method);

    const res = makeRes();
    try {
      await handler(await toNodeReq(request), res);
    } catch (e) {
      if (e instanceof BodyTooLarge) return plain(413, { error: "request too large" }, request.method);
      console.error(`api/${route} failed:`, e && e.message ? e.message : String(e));
      return plain(500, { error: "internal error" }, request.method);
    }
    return toResponse(res, request.method);
  };
}
