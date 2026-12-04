// GENERATED COPY of website/api/_edge.js -- do not edit here.
// Edit the original, then run: node supabase/sync-edge.mjs
/**
 * Hands a request to the Supabase Edge Function `api` when this Vercel
 * project has no Supabase key of its own. The leading underscore keeps Vercel
 * from serving this file as an endpoint.
 *
 * WHY
 * /api/auth, /api/account and /api/paper-control need a key that can write.
 * Putting that key into Vercel is a manual step that has not been possible.
 * Supabase hands the same kind of key to its own Edge Functions without
 * anyone copying it, so the function in supabase/functions/api runs these
 * same three handlers, and Vercel passes the request along and relays the
 * answer. The browser only ever talks to Vercel, so the login cookie is set
 * for the Vercel address exactly as before.
 *
 * NOT A PROXY
 * The address and the three route names below are fixed. Nothing from the
 * request chooses where it goes; only the method (GET or POST), the query
 * string, a JSON body (64 KB at most), the session cookie and x-paper-token
 * travel.
 *
 * NO LOOPS
 * Every forwarded request carries FORWARDED_HEADER, and a request carrying it
 * is never forwarded again. The edge function stamps that header on every
 * request it handles, so the handlers running there cannot forward at all.
 */
import { COOKIE } from "./_lib.js";

export const EDGE_ORIGIN = "https://vjjnowmsvngijxvkvqhx.supabase.co";
const EDGE_PATH = "/functions/v1/api/";
export const EDGE_ROUTES = Object.freeze(["auth", "account", "paper-control"]);

// Request: "this already went through a forwarder".
export const FORWARDED_HEADER = "x-se-forwarded";
// Response: "this answer was written by the edge function", as opposed to
// Supabase's own 404 when the function isn't deployed.
export const EDGE_MARK_HEADER = "x-se-edge";
export const EDGE_MARK = "api";

const TIMEOUT_MS = 8000;
// Bytes. The edge function applies the same limit to calls that reach it
// directly, so going around Vercel buys nothing.
export const MAX_BODY = 64 * 1024;

function queryString(req) {
  const raw = typeof req.url === "string" ? req.url : "";
  const i = raw.indexOf("?");
  if (i >= 0) return raw.slice(i + 1).split("#")[0];
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(req.query || {})) {
    for (const one of Array.isArray(v) ? v : [v]) sp.append(k, String(one));
  }
  return sp.toString();
}

// Only our own session cookie goes to Supabase, whatever else the browser sent.
function sessionCookieOnly(header) {
  const mine = [];
  for (const part of String(header || "").split(";")) {
    const i = part.indexOf("=");
    if (i > 0 && part.slice(0, i).trim() === COOKIE) mine.push(part.trim());
  }
  return mine.join("; ");
}

// Only our own session cookie comes back, and never with a Domain attribute:
// it must belong to the address the browser is on, nothing wider. The edge
// function always marks it Secure; `plainHttp` (vercel dev on localhost, where
// a Secure cookie would not stick) is decided here, from how the browser
// reached this server, never from anything the edge function was told.
function cookiesToRelay(headers, plainHttp) {
  // getSetCookie() keeps several cookies apart. Runtimes without it only have
  // the joined form, which is still right for the one cookie we ever set.
  const joined = headers.get("set-cookie");
  const all = typeof headers.getSetCookie === "function" ? headers.getSetCookie() : joined ? [joined] : [];
  return all
    .filter((c) => c.startsWith(`${COOKIE}=`))
    .map((c) =>
      c
        .split(";")
        .filter((attr) => !/^\s*domain\s*=/i.test(attr) && !(plainHttp && /^\s*secure\s*$/i.test(attr)))
        .join(";"),
    );
}

function unavailable(res, detail) {
  res.status(502).json({ error: "accounts service unavailable", detail });
  return true;
}

/**
 * Returns true when it has answered the request (relayed, or failed with a
 * 4xx/502 of its own). Returns false when forwarding is not allowed -- an
 * unknown route, or a request that was already forwarded -- and the caller
 * should answer as it did before.
 */
export async function forwardToEdge(req, res, route) {
  if (!EDGE_ROUTES.includes(route)) return false;
  const inHeaders = req.headers || {};
  if (inHeaders[FORWARDED_HEADER]) return false;

  res.setHeader("Cache-Control", "no-store");
  const method = req.method;
  if (method !== "GET" && method !== "POST") {
    res.status(405).json({ error: "GET or POST only" });
    return true;
  }

  const url = new URL(EDGE_ORIGIN + EDGE_PATH + route);
  url.search = queryString(req);
  if (url.origin !== EDGE_ORIGIN || url.pathname !== EDGE_PATH + route) return false;

  const headers = { Accept: "application/json", [FORWARDED_HEADER]: "1" };
  const cookie = sessionCookieOnly(inHeaders.cookie);
  if (cookie) headers.Cookie = cookie;
  const token = inHeaders["x-paper-token"];
  if (typeof token === "string" && token) headers["x-paper-token"] = token;

  let body;
  if (method === "POST") {
    let raw;
    try {
      raw = req.body; // Vercel parses lazily and throws here on broken JSON
    } catch {
      // Passed on as text that is not JSON, so the handler there gives its
      // own "body must be JSON" at the point it always did (on /api/account
      // that is after the login check), instead of this file answering first.
      raw = "{";
    }
    if (typeof raw === "string") body = raw;
    // Raw bytes (application/octet-stream): with a key here the handlers find
    // no fields in them, so they must not start being read as JSON there.
    else if (raw instanceof Uint8Array) body = "{}";
    else body = JSON.stringify(raw == null ? {} : raw);
    if (body.length > MAX_BODY || new TextEncoder().encode(body).length > MAX_BODY) {
      res.status(413).json({ error: "request too large" });
      return true;
    }
    headers["Content-Type"] = "application/json";
  }

  let r;
  let text;
  try {
    r = await fetch(url, {
      method,
      headers,
      body,
      redirect: "error",
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    text = await r.text();
  } catch {
    return unavailable(res, "could not reach the accounts service -- please try again in a moment");
  }

  if (r.headers.get(EDGE_MARK_HEADER) !== EDGE_MARK) {
    return unavailable(
      res,
      `the accounts service did not answer (HTTP ${r.status}) -- the Supabase edge function "api" may not be deployed yet`,
    );
  }
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    return unavailable(res, "the accounts service gave an answer that could not be read");
  }

  const cookies = cookiesToRelay(r.headers, inHeaders["x-forwarded-proto"] === "http");
  if (cookies.length) res.setHeader("Set-Cookie", cookies);
  res.status(r.status).json(data);
  return true;
}
