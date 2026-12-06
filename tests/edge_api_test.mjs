/**
 * Offline tests for the Supabase Edge Function `api` and the Vercel forwarder.
 *
 *   node tests/edge_api_test.mjs
 *
 * Nothing here touches the network: global fetch is replaced for the whole
 * run, and any address the tests did not expect makes the test fail. No key
 * is read from anywhere; the "keys" below are made-up strings.
 *
 * What is covered
 *   - supabase/functions/api/adapter.js: web Request -> (req, res) -> Response
 *   - website/api/_edge.js: forwarding, relaying, the fixed target, the loop guard
 *   - the real handlers, end to end: browser -> Vercel handler without a key
 *     -> forwarder -> edge adapter -> the same handler with a key -> a fake
 *     Supabase REST API held in memory
 *   - supabase/functions/api/env.js: which injected key is used
 *   - supabase/sync-edge.mjs: the copies in _shared/ match website/api/
 * What is not: index.ts itself (needs Deno) and anything that needs a deploy.
 */
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import { registerHooks } from "node:module";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const API_DIR = path.join(ROOT, "website", "api");
const FN_DIR = path.join(ROOT, "supabase", "functions", "api");

// The repo's package.json says "commonjs" (for Capacitor), while these files
// are ES modules, which is how Vercel and Deno both read them. Tell Node the
// same, for these two folders only.
const esmRoots = [pathToFileURL(API_DIR).href + "/", pathToFileURL(FN_DIR).href + "/"];
registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".js") && esmRoots.some((r) => url.startsWith(r))) {
      return nextLoad(url, { ...context, format: "module" });
    }
    return nextLoad(url, context);
  },
});
const load = (...parts) => import(pathToFileURL(path.join(...parts)).href);

// A clean slate: none of the settings the handlers read may leak in from the
// shell that runs the tests.
const SETTINGS = ["SUPABASE_SECRET_KEY", "SUPABASE_URL", "AUTH_SECRET", "PAPER_CONTROL_TOKEN"];
for (const name of SETTINGS) delete process.env[name];

const realFetch = globalThis.fetch;
let fetchImpl = null;
const fetchLog = [];
globalThis.fetch = async (input, init = {}) => {
  const url = String(input instanceof Request ? input.url : input);
  fetchLog.push({ url, init });
  if (!fetchImpl) throw new Error(`unexpected network call in a test: ${url}`);
  return fetchImpl(url, init);
};
function useFetch(fn) {
  fetchImpl = fn;
  fetchLog.length = 0;
}

const vercel = {
  auth: (await load(API_DIR, "auth.js")).default,
  account: (await load(API_DIR, "account.js")).default,
  "paper-control": (await load(API_DIR, "paper-control.js")).default,
};
const edgeLib = await load(API_DIR, "_edge.js");
const lib = await load(API_DIR, "_lib.js");
const adapter = await load(FN_DIR, "adapter.js");
const edgeEnv = await load(FN_DIR, "env.js");
const sharedEnv = await load(FN_DIR, "_shared", "_env.js");
const edgeHandlers = {
  auth: (await load(FN_DIR, "_shared", "auth.js")).default,
  account: (await load(FN_DIR, "_shared", "account.js")).default,
  "paper-control": (await load(FN_DIR, "_shared", "paper-control.js")).default,
};
const syncer = await load(ROOT, "supabase", "sync-edge.mjs");

const EDGE = "https://vjjnowmsvngijxvkvqhx.supabase.co/functions/v1/api/";
const REST = "https://vjjnowmsvngijxvkvqhx.supabase.co/rest/v1/";
const TEST_KEY = "test-key-not-a-real-one";

/* ------------------------------------------------------------ helpers */

// What a Vercel handler is given. Written here, separately from the edge
// adapter's own makeRes(), so the two are not tested against themselves.
function vercelReq({ method = "GET", url = "/api/auth", headers = {}, body, query } = {}) {
  const h = { "x-forwarded-proto": "https" };
  for (const [k, v] of Object.entries(headers)) h[k.toLowerCase()] = v;
  return { method, url, headers: h, body, query: query || {} };
}
function vercelRes() {
  const res = {
    statusCode: 200,
    headers: {},
    payload: undefined,
    setHeader(n, v) {
      res.headers[n.toLowerCase()] = v;
      return res;
    },
    status(c) {
      res.statusCode = c;
      return res;
    },
    json(o) {
      res.payload = o;
      return res;
    },
  };
  return res;
}
function edgeAnswer(status, payload, { cookies = [], mark = true, raw } = {}) {
  const h = new Headers({ "content-type": "application/json" });
  if (mark) h.set("x-se-edge", "api");
  for (const c of cookies) h.append("set-cookie", c);
  return new Response(raw !== undefined ? raw : JSON.stringify(payload), { status, headers: h });
}
const header = (init, name) => new Headers(init.headers).get(name);

/* ------------------------------------------------------------ adapter */

test("adapter: GET with a query becomes req.method / req.query / lower-case headers", async () => {
  const req = await adapter.toNodeReq(
    new Request("https://x.supabase.co/functions/v1/api/auth?a=1&b=two&a=3", {
      headers: { Cookie: "se_session=abc; other=1", "X-Paper-Token": "tok", "X-Forwarded-Proto": "http" },
    }),
  );
  assert.equal(req.method, "GET");
  assert.deepEqual({ ...req.query }, { a: ["1", "3"], b: "two" });
  assert.equal(req.headers.cookie, "se_session=abc; other=1");
  assert.equal(req.headers["x-paper-token"], "tok");
  assert.equal(req.body, undefined);
  assert.equal(req.url, "/functions/v1/api/auth?a=1&b=two&a=3");
  // Whatever the caller or a gateway put in x-forwarded-proto, the handlers
  // are told https, so the cookie is always Secure.
  assert.equal(req.headers["x-forwarded-proto"], "https");
});

test("adapter: no header from the caller can take Secure off the cookie", async () => {
  // The function's address is public. A direct caller must not be able to
  // ask for a login cookie without Secure, whatever headers it sends.
  for (const h of [{ "x-se-proto": "http" }, { "x-forwarded-proto": "http" }, { "x-se-forwarded": "1", "x-se-proto": "http" }]) {
    const req = await adapter.toNodeReq(new Request("https://x/api/auth", { headers: h }));
    assert.equal(req.headers["x-forwarded-proto"], "https");
  }
  const serve = adapter.makeHandler(edgeHandlers);
  useFetch(null);
  process.env.SUPABASE_SECRET_KEY = TEST_KEY;
  try {
    const r = await serve(
      new Request(EDGE + "auth", {
        method: "POST",
        headers: { "content-type": "application/json", "x-se-proto": "http", "x-forwarded-proto": "http" },
        body: JSON.stringify({ action: "logout" }),
      }),
    );
    assert.equal(r.status, 200);
    assert.deepEqual(r.headers.getSetCookie(), ["se_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0; Secure"]);
  } finally {
    delete process.env.SUPABASE_SECRET_KEY;
  }
});

test("adapter: a body over the limit is refused before any handler runs", async () => {
  let ran = 0;
  const serve = adapter.makeHandler({
    auth: (req, res) => {
      ran++;
      res.status(200).json({ bytes: JSON.stringify(req.body).length });
    },
  });
  const post = (body, headers = { "content-type": "application/json" }) =>
    serve(new Request("https://x/functions/v1/api/auth", { method: "POST", headers, body, duplex: "half" }));

  // at the limit: fine
  const pad = (n) => JSON.stringify({ p: "x".repeat(n - 8) });
  assert.equal(pad(edgeLib.MAX_BODY).length, edgeLib.MAX_BODY);
  let r = await post(pad(edgeLib.MAX_BODY));
  assert.equal(r.status, 200);
  assert.equal(ran, 1);

  // one byte over, with a truthful length
  r = await post(pad(edgeLib.MAX_BODY + 1));
  assert.equal(r.status, 413);
  assert.deepEqual(await r.json(), { error: "request too large" });
  assert.equal(r.headers.get("x-se-edge"), "api");
  assert.equal(r.headers.get("cache-control"), "no-store");

  // the limit is in bytes: fewer characters than the limit, more bytes
  r = await post(JSON.stringify({ p: "\u00e9".repeat(40000) }));
  assert.equal(r.status, 413);

  // no declared length at all (a stream): counted as it arrives, and the
  // rest of the stream is never pulled
  let pulled = 0;
  const endless = new ReadableStream({
    pull(c) {
      pulled++;
      if (pulled > 1000) throw new Error("the adapter kept reading past the limit");
      c.enqueue(new Uint8Array(8192).fill(120));
    },
  });
  r = await post(endless);
  assert.equal(r.status, 413);
  assert.ok(pulled < 20, `read ${pulled} chunks`);

  // a declared length that lies low does not help either
  let sent = 0;
  const lying = new ReadableStream({
    pull(c) {
      if (++sent > 1000) throw new Error("kept reading");
      c.enqueue(new Uint8Array(8192).fill(120));
    },
  });
  const req = new Request("https://x/functions/v1/api/auth", { method: "POST", body: lying, duplex: "half" });
  Object.defineProperty(req, "headers", { value: new Headers({ "content-length": "10", "content-type": "application/json" }) });
  r = await serve(req);
  assert.equal(r.status, 413);
  assert.equal(ran, 1);
});

test("adapter: POST with JSON arrives parsed; anything unparseable stays a string", async () => {
  const post = (body, type = "application/json") =>
    adapter.toNodeReq(new Request("https://x/api/auth", { method: "POST", body, headers: { "Content-Type": type } }));

  assert.deepEqual((await post('{"action":"login","username":"bob"}')).body, { action: "login", username: "bob" });
  assert.deepEqual((await post('{"a":1}', "application/json; charset=utf-8")).body, { a: 1 });
  assert.equal((await post("{not json")).body, "{not json");
  assert.equal((await post('{"a":1}', "text/plain")).body, '{"a":1}');
  assert.equal((await post("")).body, "");
  // and the handlers' own parser accepts every one of those shapes
  assert.deepEqual(lib.parseBody(await post('{"a":1}')), { a: 1 });
  assert.deepEqual(lib.parseBody(await post('{"a":1}', "text/plain")), { a: 1 });
  assert.deepEqual(lib.parseBody(await post("")), {});
  assert.throws(() => lib.parseBody({ body: "{not json" }));
});

test("adapter: every request is stamped as already forwarded", async () => {
  const req = await adapter.toNodeReq(new Request("https://x/api/auth"));
  assert.equal(req.headers[edgeLib.FORWARDED_HEADER], "1");
});

test("adapter: routes by the last path segment, 404 for everything else", async () => {
  const seen = [];
  const mk = (name) => async (req, res) => {
    seen.push(name);
    res.status(200).json({ route: name, method: req.method });
  };
  const serve = adapter.makeHandler({ auth: mk("auth"), account: mk("account"), "paper-control": mk("paper-control") });

  for (const [url, want] of [
    ["https://p.supabase.co/functions/v1/api/auth", "auth"],
    ["http://edge-runtime.internal/api/account", "account"],
    ["https://p.supabase.co/functions/v1/api/paper-control?x=1", "paper-control"],
    ["https://p.supabase.co/functions/v1/api/auth/", "auth"],
  ]) {
    const r = await serve(new Request(url));
    assert.equal(r.status, 200, url);
    assert.equal((await r.json()).route, want);
  }
  for (const url of [
    "https://p.supabase.co/functions/v1/api",
    "https://p.supabase.co/functions/v1/api/",
    "https://p.supabase.co/functions/v1/api/nope",
    "https://p.supabase.co/functions/v1/api/auth/extra",
    "https://p.supabase.co/functions/v1/api/constructor",
    "https://p.supabase.co/functions/v1/api/__proto__",
    "https://p.supabase.co/functions/v1/api/toString",
    "https://p.supabase.co/",
  ]) {
    const r = await serve(new Request(url));
    assert.equal(r.status, 404, url);
    assert.deepEqual(await r.json(), { error: "not found" });
    assert.equal(r.headers.get("x-se-edge"), "api");
  }
  assert.deepEqual(seen, ["auth", "account", "paper-control", "auth"]);
});

test("adapter: status, JSON body and several Set-Cookie headers come out separately", async () => {
  const serve = adapter.makeHandler({
    auth: async (req, res) => {
      res.setHeader("Cache-Control", "no-store");
      res.setHeader("Set-Cookie", ["a=1; Path=/; HttpOnly", "b=2; Path=/; Max-Age=0"]);
      return res.status(201).json({ ok: true, n: 2 });
    },
    account: async (req, res) => {
      res.setHeader("Set-Cookie", "only=1; Path=/; HttpOnly; SameSite=Lax; Secure");
      return res.status(401).json({ error: "log in first" });
    },
  });
  const r = await serve(new Request("https://x/api/auth", { method: "POST", body: "{}" }));
  assert.equal(r.status, 201);
  assert.deepEqual(r.headers.getSetCookie(), ["a=1; Path=/; HttpOnly", "b=2; Path=/; Max-Age=0"]);
  assert.equal(r.headers.get("cache-control"), "no-store");
  assert.match(r.headers.get("content-type"), /^application\/json/);
  assert.equal(r.headers.get("x-se-edge"), "api");
  assert.deepEqual(await r.json(), { ok: true, n: 2 });

  const one = await serve(new Request("https://x/api/account"));
  assert.equal(one.status, 401);
  assert.deepEqual(one.headers.getSetCookie(), ["only=1; Path=/; HttpOnly; SameSite=Lax; Secure"]);
  assert.equal(one.headers.get("cache-control"), "no-store"); // added when the handler set none
});

test("adapter: send(), end(), and a handler that throws", async () => {
  const serve = adapter.makeHandler({
    auth: async (req, res) => res.status(202).send("plain words"),
    account: async (req, res) => res.send({ viaSend: true }),
    "paper-control": async () => {
      throw new Error("boom with details that must not leak");
    },
  });
  const a = await serve(new Request("https://x/api/auth"));
  assert.equal(a.status, 202);
  assert.equal(await a.text(), "plain words");
  assert.match(a.headers.get("content-type"), /^text\/plain/);

  const b = await serve(new Request("https://x/api/account"));
  assert.deepEqual(await b.json(), { viaSend: true });

  const realError = console.error;
  console.error = () => {};
  try {
    const c = await serve(new Request("https://x/api/paper-control", { method: "POST" }));
    assert.equal(c.status, 500);
    assert.deepEqual(await c.json(), { error: "internal error" });
  } finally {
    console.error = realError;
  }

  const res = adapter.makeRes();
  res.setHeader("X-One", "1");
  assert.equal(res.getHeader("x-one"), "1");
  res.status(204).end();
  const d = adapter.toResponse(res);
  assert.equal(d.status, 204);
  assert.equal(await d.text(), "");
});

/* ---------------------------------------------------------- forwarder */

test("forwarder: GET keeps method and query, sends only what it should", async () => {
  useFetch(async () => edgeAnswer(200, { user: { id: 7, username: "bob" } }));
  const req = vercelReq({
    url: "/api/auth?a=1&b=two",
    headers: {
      Cookie: "theme=dark; se_session=tok.en; _ga=xyz",
      Authorization: "Bearer should-not-travel",
      Host: "trading-app-8whr.vercel.app",
      "X-Custom": "nope",
    },
  });
  const res = vercelRes();
  assert.equal(await edgeLib.forwardToEdge(req, res, "auth"), true);

  assert.equal(fetchLog.length, 1);
  const { url, init } = fetchLog[0];
  assert.equal(url, EDGE + "auth?a=1&b=two");
  assert.equal(init.method, "GET");
  assert.equal(init.body, undefined);
  assert.equal(init.redirect, "error");
  assert.equal(header(init, "cookie"), "se_session=tok.en");
  assert.equal(header(init, "x-se-forwarded"), "1");
  assert.equal(header(init, "x-se-proto"), null);
  assert.equal(header(init, "authorization"), null);
  assert.equal(header(init, "x-custom"), null);
  assert.equal(header(init, "x-paper-token"), null);
  assert.deepEqual(
    Object.keys(init.headers).map((k) => k.toLowerCase()).sort(),
    ["accept", "cookie", "x-se-forwarded"],
  );

  assert.equal(res.statusCode, 200);
  assert.deepEqual(res.payload, { user: { id: 7, username: "bob" } });
  assert.equal(res.headers["cache-control"], "no-store");
  assert.equal(res.headers["set-cookie"], undefined);
});

test("forwarder: POST relays JSON body, status and every Set-Cookie", async () => {
  useFetch(async () =>
    edgeAnswer(409, { error: "that username is taken" }, {
      cookies: [
        "se_session=abc.def; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000; Secure",
        "se_session=second; Path=/; Domain=evil.example; HttpOnly; SameSite=Lax; Max-Age=5; Secure",
        "tracker=1; Path=/",
      ],
    }),
  );
  const req = vercelReq({
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Paper-Token": "tok123" },
    body: { action: "register", username: "bob", password: "long enough" },
  });
  const res = vercelRes();
  assert.equal(await edgeLib.forwardToEdge(req, res, "auth"), true);

  const { url, init } = fetchLog[0];
  assert.equal(url, EDGE + "auth");
  assert.equal(init.method, "POST");
  assert.deepEqual(JSON.parse(init.body), { action: "register", username: "bob", password: "long enough" });
  assert.equal(header(init, "content-type"), "application/json");
  assert.equal(header(init, "x-paper-token"), "tok123");
  assert.equal(header(init, "cookie"), null);

  assert.equal(res.statusCode, 409);
  assert.deepEqual(res.payload, { error: "that username is taken" });
  // both of ours, each on its own; the Domain attribute and the foreign cookie are gone
  assert.deepEqual(res.headers["set-cookie"], [
    "se_session=abc.def; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000; Secure",
    "se_session=second; Path=/; HttpOnly; SameSite=Lax; Max-Age=5; Secure",
  ]);
});

test("forwarder: a string body travels as it is; a broken or binary body is left to the handler", async () => {
  useFetch(async () => edgeAnswer(200, { ok: true }));
  const res = vercelRes();
  await edgeLib.forwardToEdge(vercelReq({ method: "POST", body: '{"action":"logout"}' }), res, "auth");
  assert.equal(fetchLog[0].init.body, '{"action":"logout"}');

  useFetch(async () => edgeAnswer(200, { ok: true }));
  const none = vercelRes();
  await edgeLib.forwardToEdge(vercelReq({ method: "POST" }), none, "account");
  assert.equal(fetchLog[0].init.body, "{}");

  // Vercel throws on reading a broken JSON body. It is passed on as text
  // that is not JSON, so the handler itself says so, where it always did.
  useFetch(async () => edgeAnswer(400, { error: "body must be JSON" }));
  const bad = vercelRes();
  const req = vercelReq({ method: "POST" });
  Object.defineProperty(req, "body", {
    get() {
      throw new Error("Invalid JSON");
    },
  });
  assert.equal(await edgeLib.forwardToEdge(req, bad, "auth"), true);
  assert.equal(fetchLog.length, 1);
  assert.throws(() => JSON.parse(fetchLog[0].init.body));
  assert.throws(() => lib.parseBody({ body: fetchLog[0].init.body }));
  assert.equal(bad.statusCode, 400);
  assert.deepEqual(bad.payload, { error: "body must be JSON" });

  // Raw bytes are never read as JSON: with a key here the handlers find no
  // fields in a Buffer, so the edge function is given none either.
  useFetch(async () => edgeAnswer(400, { error: "action must be login, register or logout" }));
  const bytes = vercelRes();
  await edgeLib.forwardToEdge(
    vercelReq({ method: "POST", body: new TextEncoder().encode('{"action":"logout"}') }),
    bytes,
    "auth",
  );
  assert.equal(fetchLog[0].init.body, "{}");
  assert.equal(bytes.statusCode, 400);

  // too large: refused here, without a network call
  useFetch(null);
  const big = vercelRes();
  await edgeLib.forwardToEdge(vercelReq({ method: "POST", body: "x".repeat(70000) }), big, "auth");
  assert.equal(big.statusCode, 413);
  assert.equal(fetchLog.length, 0);

  // counted in bytes, as the edge function counts
  const wide = vercelRes();
  await edgeLib.forwardToEdge(vercelReq({ method: "POST", body: { p: "\u00e9".repeat(40000) } }), wide, "auth");
  assert.equal(wide.statusCode, 413);
  assert.equal(fetchLog.length, 0);
});

test("forwarder: Secure stays on the relayed cookie unless this server itself was reached over http", async () => {
  const fromEdge = "se_session=abc.def; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000; Secure";
  const run = async (headers) => {
    useFetch(async () => edgeAnswer(200, { ok: true }, { cookies: [fromEdge] }));
    const res = vercelRes();
    await edgeLib.forwardToEdge(vercelReq({ method: "POST", headers, body: { action: "login" } }), res, "auth");
    return res.headers["set-cookie"];
  };
  assert.deepEqual(await run({}), [fromEdge]);
  assert.deepEqual(await run({ "x-forwarded-proto": "https" }), [fromEdge]);
  // headers a browser can add change nothing
  assert.deepEqual(await run({ "x-se-proto": "http" }), [fromEdge]);
  assert.deepEqual(await run({ "x-forwarded-proto": "https,http" }), [fromEdge]);
  // plain-http localhost (vercel dev): HttpOnly and SameSite stay, Secure goes
  assert.deepEqual(await run({ "x-forwarded-proto": "http" }), [
    "se_session=abc.def; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000",
  ]);
});

test("forwarder: only the three fixed routes, only the fixed host", async () => {
  useFetch(null);
  for (const route of ["", "nope", "paper", "../auth", "auth/../../rest/v1/app_users", "auth?x", "AUTH",
    "https://evil.example/", "//evil.example/auth", undefined, null, 5, ["auth"]]) {
    const res = vercelRes();
    assert.equal(await edgeLib.forwardToEdge(vercelReq(), res, route), false, String(route));
    assert.equal(res.payload, undefined);
  }
  assert.equal(fetchLog.length, 0);
  assert.deepEqual([...edgeLib.EDGE_ROUTES], ["auth", "account", "paper-control"]);
  assert.equal(edgeLib.EDGE_ORIGIN, "https://vjjnowmsvngijxvkvqhx.supabase.co");

  // Nothing in the request can move the target: not the path, the query, or Host.
  for (const url of ["/api/auth?@evil.example/x", "//evil.example/api/auth?y=1", "/api/auth?a=1#frag",
    "https://evil.example/api/auth?z=1", "/api/auth?x=/../../rest/v1/app_users", "/api/auth?a=1\\@evil.example"]) {
    useFetch(async () => edgeAnswer(200, {}));
    await edgeLib.forwardToEdge(
      vercelReq({ url, headers: { Host: "evil.example", "X-Forwarded-Host": "evil.example" } }),
      vercelRes(),
      "auth",
    );
    assert.equal(fetchLog.length, 1, url);
    const sent = new URL(fetchLog[0].url);
    assert.equal(sent.origin, "https://vjjnowmsvngijxvkvqhx.supabase.co", url);
    assert.equal(sent.pathname, "/functions/v1/api/auth", url);
    assert.equal(sent.hash, "", url);
  }

  // without req.url the query object is used instead
  useFetch(async () => edgeAnswer(200, {}));
  await edgeLib.forwardToEdge(vercelReq({ url: undefined, query: { a: "1", b: ["x", "y"] } }), vercelRes(), "account");
  assert.equal(fetchLog[0].url, EDGE + "account?a=1&b=x&b=y");
});

test("forwarder: other methods are refused here, without a network call", async () => {
  useFetch(null);
  for (const method of ["PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"]) {
    const res = vercelRes();
    assert.equal(await edgeLib.forwardToEdge(vercelReq({ method }), res, "auth"), true);
    assert.equal(res.statusCode, 405);
  }
  assert.equal(fetchLog.length, 0);
});

test("loop guard: a request that was already forwarded is never forwarded again", async () => {
  useFetch(null);
  const res = vercelRes();
  const req = vercelReq({ headers: { "x-se-forwarded": "1" } });
  assert.equal(await edgeLib.forwardToEdge(req, res, "auth"), false);
  assert.equal(fetchLog.length, 0);

  // ...so the handler falls back to the answer it always gave without a key
  for (const [name, method] of [["auth", "GET"], ["account", "GET"], ["paper-control", "POST"]]) {
    const r = vercelRes();
    await vercel[name](vercelReq({ method, headers: { "x-se-forwarded": "1" }, body: { action: "disarm" } }), r);
    assert.equal(r.statusCode, 501, name);
    assert.equal(r.payload.error, "SUPABASE_SECRET_KEY not configured");
    assert.equal(r.headers["cache-control"], "no-store");
  }
  assert.equal(fetchLog.length, 0);
});

test("loop guard: inside the edge function a missing key is a 501, never a forward", async () => {
  useFetch(null);
  const serve = adapter.makeHandler(edgeHandlers);
  for (const [route, method] of [["auth", "GET"], ["auth", "POST"], ["account", "GET"], ["paper-control", "POST"]]) {
    // no marker header on the way in: a direct call, or a misconfigured caller
    const r = await serve(
      new Request(EDGE + route, method === "POST"
        ? { method, body: '{"action":"disarm"}', headers: { "content-type": "application/json" } }
        : { method }),
    );
    assert.equal(r.status, 501, route);
    assert.equal((await r.json()).error, "SUPABASE_SECRET_KEY not configured");
    assert.equal(r.headers.get("x-se-edge"), "api");
  }
  assert.equal(fetchLog.length, 0, "the edge function called out");
});

test("forwarder: unreachable, undeployed or garbled answers become a plain 502", async () => {
  useFetch(async () => {
    throw new TypeError("fetch failed: ECONNREFUSED 10.0.0.1 secret-looking-detail");
  });
  let res = vercelRes();
  assert.equal(await edgeLib.forwardToEdge(vercelReq(), res, "auth"), true);
  assert.equal(res.statusCode, 502);
  assert.equal(res.payload.error, "accounts service unavailable");
  assert.doesNotMatch(JSON.stringify(res.payload), /ECONNREFUSED|secret-looking/);
  assert.equal(res.headers["cache-control"], "no-store");

  // Supabase's own answer when the function does not exist: no marker header
  useFetch(async () => edgeAnswer(404, { code: "NOT_FOUND", message: "Requested function was not found" }, {
    mark: false,
    cookies: ["se_session=forged; Path=/"],
  }));
  res = vercelRes();
  await edgeLib.forwardToEdge(vercelReq(), res, "auth");
  assert.equal(res.statusCode, 502);
  assert.match(res.payload.detail, /HTTP 404/);
  assert.match(res.payload.detail, /deployed/);
  assert.equal(res.headers["set-cookie"], undefined);

  // deployed with JWT verification left on
  useFetch(async () => edgeAnswer(401, { code: 401, message: "Missing authorization header" }, { mark: false }));
  res = vercelRes();
  await edgeLib.forwardToEdge(vercelReq(), res, "account");
  assert.equal(res.statusCode, 502);
  assert.match(res.payload.detail, /HTTP 401/);

  useFetch(async () => edgeAnswer(200, null, { raw: "<html>gateway error</html>" }));
  res = vercelRes();
  await edgeLib.forwardToEdge(vercelReq(), res, "auth");
  assert.equal(res.statusCode, 502);

  // a timeout looks the same as any other failure to reach it
  useFetch(async (url, init) => {
    assert.ok(init.signal instanceof AbortSignal);
    throw new DOMException("The operation was aborted due to timeout", "TimeoutError");
  });
  res = vercelRes();
  await edgeLib.forwardToEdge(vercelReq(), res, "auth");
  assert.equal(res.statusCode, 502);
});

/* ------------------------------------------------- the real handlers */

// A stand-in for the Supabase REST API, holding just the tables and the
// query shapes the handlers use.
function fakeSupabase() {
  const db = { app_users: [], user_paper: [], wallet_tx: [], paper_state: [], calls: [] };
  let nextUser = 1;
  let nextTx = 1;
  const reply = (status, data) =>
    new Response(data === undefined ? "" : JSON.stringify(data), { status, headers: { "content-type": "application/json" } });
  const eq = (sp, row) => {
    for (const [k, v] of sp) {
      if (k === "select" || k === "order") continue;
      assert.ok(v.startsWith("eq."), `unsupported filter ${k}=${v}`);
      if (String(row[k]) !== v.slice(3)) return false;
    }
    return true;
  };
  db.handle = async (url, init) => {
    const u = new URL(url);
    const table = u.pathname.slice("/rest/v1/".length);
    const method = init.method || "GET";
    const h = new Headers(init.headers);
    assert.equal(h.get("apikey"), TEST_KEY, "REST call without the key");
    assert.equal(h.get("authorization"), `Bearer ${TEST_KEY}`);
    const body = init.body ? JSON.parse(init.body) : undefined;
    db.calls.push({ method, table, query: u.search, body, prefer: h.get("prefer") });
    assert.ok(Array.isArray(db[table]), `unknown table ${table}`);

    if (method === "GET") {
      let rows = db[table].filter((r) => eq(u.searchParams, r));
      if (u.searchParams.get("order") === "id.desc") rows = [...rows].sort((a, b) => b.id - a.id);
      return reply(200, rows);
    }
    if (method === "POST" && table === "app_users") {
      const row = body[0];
      if (db.app_users.some((x) => x.username === row.username)) return reply(409, { code: "23505" });
      const made = { id: nextUser++, ...row };
      db.app_users.push(made);
      return reply(201, [{ id: made.id, username: made.username }]);
    }
    if (method === "POST" && table === "wallet_tx") {
      db.wallet_tx.push({ id: nextTx++, created_at: new Date().toISOString(), ...body[0] });
      return reply(201);
    }
    if (method === "POST" && (table === "user_paper" || table === "paper_state")) {
      assert.equal(h.get("prefer"), "resolution=merge-duplicates");
      const keyCol = table === "user_paper" ? "user_id" : "id";
      const at = db[table].findIndex((x) => x[keyCol] === body[0][keyCol]);
      if (at >= 0) db[table][at] = { ...db[table][at], ...body[0] };
      else db[table].push({ ...body[0] });
      return reply(201);
    }
    if (method === "PATCH" && table === "user_paper") {
      const hit = db.user_paper.filter((r) => eq(u.searchParams, r));
      for (const r of hit) Object.assign(r, body);
      return reply(200, hit);
    }
    throw new Error(`fake Supabase: unsupported ${method} ${table}`);
  };
  return db;
}

// Production as it will be: Vercel has no key; the edge function has one.
// The key exists only while the edge function is handling a request.
function production(db, { edgeEnvVars = {} } = {}) {
  const serve = adapter.makeHandler(edgeHandlers);
  const hops = [];
  useFetch(async (url, init) => {
    if (url.startsWith(REST)) {
      assert.ok(process.env.SUPABASE_SECRET_KEY, "the Vercel side reached the database by itself");
      return db.handle(url, init);
    }
    assert.ok(url.startsWith(EDGE), `unexpected address ${url}`);
    hops.push({ url, init });
    const saved = {};
    const inside = { SUPABASE_SECRET_KEY: TEST_KEY, ...edgeEnvVars };
    for (const [k, v] of Object.entries(inside)) {
      saved[k] = process.env[k];
      process.env[k] = v;
    }
    try {
      return await serve(new Request(url, { method: init.method, headers: init.headers, body: init.body }));
    } finally {
      for (const k of Object.keys(inside)) {
        if (saved[k] === undefined) delete process.env[k];
        else process.env[k] = saved[k];
      }
    }
  });
  return hops;
}

// A browser on the Vercel site: remembers cookies the way a browser would.
function browser() {
  const jar = new Map();
  return {
    jar,
    async call(name, method = "GET", body, extraHeaders = {}) {
      const headers = { ...extraHeaders };
      if (jar.size) headers.cookie = [...jar].map(([k, v]) => `${k}=${v}`).join("; ");
      if (method === "POST") headers["content-type"] = "application/json";
      const res = vercelRes();
      await vercel[name](vercelReq({ method, url: `/api/${name}`, headers, body }), res);
      const set = res.headers["set-cookie"];
      for (const c of set ? [].concat(set) : []) {
        const [pair, ...attrs] = c.split(";").map((s) => s.trim());
        const i = pair.indexOf("=");
        const maxAge = attrs.find((a) => /^max-age=/i.test(a));
        if (maxAge && Number(maxAge.split("=")[1]) <= 0) jar.delete(pair.slice(0, i));
        else jar.set(pair.slice(0, i), pair.slice(i + 1));
      }
      return res;
    },
  };
}

test("end to end: register, session cookie, wallet, start and stop -- all through the edge function", async () => {
  assert.equal(process.env.SUPABASE_SECRET_KEY, undefined);
  const db = fakeSupabase();
  const hops = production(db);
  const b = browser();

  let r = await b.call("auth");
  assert.equal(r.statusCode, 200);
  assert.deepEqual(r.payload, { user: null });

  r = await b.call("auth", "POST", { action: "register", username: "Tester_1", password: "correct horse" });
  assert.equal(r.statusCode, 200);
  assert.deepEqual(r.payload, { ok: true, user: { id: 1, username: "tester_1" } });
  // the cookie exactly as the handler writes it: for this origin only
  const set = [].concat(r.headers["set-cookie"]);
  assert.equal(set.length, 1);
  assert.match(set[0], /^se_session=v1\.1\.[\w-]+\.\d+\.[\w-]+; Path=\/; HttpOnly; SameSite=Lax; Max-Age=2592000; Secure$/);
  assert.doesNotMatch(set[0], /domain/i);
  assert.equal(r.headers["cache-control"], "no-store");
  // the password never reached the table in the clear
  assert.match(db.app_users[0].password_hash, /^pbkdf2_sha256\$210000\$/);

  r = await b.call("auth");
  assert.deepEqual(r.payload, { user: { id: 1, username: "tester_1" } });

  r = await b.call("auth", "POST", { action: "register", username: "tester_1", password: "another pass" });
  assert.equal(r.statusCode, 409);

  r = await b.call("account");
  assert.equal(r.statusCode, 200);
  assert.equal(r.payload.wallet.balance, 0);
  assert.equal(r.payload.paper.status, "DISARMED");

  r = await b.call("account", "POST", { action: "deposit", amount: 500, method: "instant" });
  assert.equal(r.statusCode, 200);
  assert.equal(r.payload.detail, "$500.00 added to your wallet");

  r = await b.call("account", "POST", { action: "deposit", amount: 50, card: "4000 0000 0000 0002" });
  assert.equal(r.statusCode, 402);

  r = await b.call("account", "POST", { action: "start", amount: 200, leverage: 2 });
  assert.equal(r.statusCode, 200);
  assert.equal(db.user_paper[0].requested, "arm:200:2");

  r = await b.call("account");
  assert.equal(r.payload.wallet.balance, 300);
  assert.equal(r.payload.wallet.in_trading, 200);
  assert.equal(r.payload.paper.pending_request, "arm:200:2");

  r = await b.call("account", "POST", { action: "start", amount: 10 });
  assert.equal(r.statusCode, 409);

  r = await b.call("account", "POST", { action: "stop" });
  assert.equal(r.statusCode, 200);
  assert.match(r.payload.detail, /start cancelled; \$200\.00 returned/);

  r = await b.call("account");
  assert.equal(r.payload.wallet.balance, 500);
  assert.equal(r.payload.wallet.in_trading, 0);

  // leverage: only for a running account, one change at a time, 1-10
  r = await b.call("account", "POST", { action: "leverage", leverage: 2 });
  assert.equal(r.statusCode, 409);
  db.user_paper[0].payload = { status: "ARMED", account: { balance: 200, max_leverage: 1 } };
  db.user_paper[0].requested = null;
  r = await b.call("account", "POST", { action: "leverage", leverage: 11 });
  assert.equal(r.statusCode, 400);
  r = await b.call("account", "POST", { action: "leverage", leverage: 1 });
  assert.equal(r.statusCode, 400);
  r = await b.call("account", "POST", { action: "leverage", leverage: 3 });
  assert.equal(r.statusCode, 200);
  assert.equal(db.user_paper[0].requested, "lev:3");
  r = await b.call("account", "POST", { action: "leverage", leverage: 2 });
  assert.equal(r.statusCode, 409);
  assert.equal(db.user_paper[0].requested, "lev:3");
  // Stop still wins over a waiting leverage change
  r = await b.call("account", "POST", { action: "stop" });
  assert.equal(r.statusCode, 200);
  assert.equal(db.user_paper[0].requested, "disarm");
  db.user_paper[0].payload = null;
  db.user_paper[0].requested = null;

  // broken JSON: the handler's own 400, relayed
  r = await b.call("account", "POST", "{nope");
  assert.equal(r.statusCode, 400);
  assert.deepEqual(r.payload, { error: "body must be JSON" });

  r = await b.call("auth", "POST", { action: "logout" });
  assert.equal(r.statusCode, 200);
  assert.match([].concat(r.headers["set-cookie"])[0], /^se_session=; Path=\/; HttpOnly; SameSite=Lax; Max-Age=0; Secure$/);
  assert.equal(b.jar.size, 0);

  r = await b.call("account");
  assert.equal(r.statusCode, 401);
  assert.deepEqual(r.payload, { error: "log in first" });

  r = await b.call("auth", "POST", { action: "login", username: "tester_1", password: "wrong password" });
  assert.equal(r.statusCode, 401);
  r = await b.call("auth", "POST", { action: "login", username: "tester_1", password: "correct horse" });
  assert.equal(r.statusCode, 200);
  assert.equal(b.jar.has("se_session"), true);

  // every hop went to the fixed address, marked, and nothing reached the
  // database from the Vercel side
  assert.ok(hops.length >= 17);
  for (const hop of hops) {
    assert.match(hop.url, /^https:\/\/vjjnowmsvngijxvkvqhx\.supabase\.co\/functions\/v1\/api\/(auth|account)$/);
    assert.equal(header(hop.init, "x-se-forwarded"), "1");
    assert.equal(header(hop.init, "apikey"), null);
    assert.equal(header(hop.init, "authorization"), null);
  }
  assert.equal(process.env.SUPABASE_SECRET_KEY, undefined);
});

test("end to end: a cookie from plain-http localhost has no Secure, as before", async () => {
  const db = fakeSupabase();
  production(db);
  const res = vercelRes();
  await vercel.auth(
    vercelReq({
      method: "POST",
      headers: { "x-forwarded-proto": "http" },
      body: { action: "register", username: "local_dev", password: "correct horse" },
    }),
    res,
  );
  assert.equal(res.statusCode, 200);
  assert.match([].concat(res.headers["set-cookie"])[0], /; HttpOnly; SameSite=Lax; Max-Age=2592000$/);
});

test("end to end: the shared account's Start/Stop through the edge function", async () => {
  const db = fakeSupabase();
  const hops = production(db);
  const b = browser();

  let r = await b.call("paper-control", "POST", { action: "arm", balance: 2500, leverage: 3 });
  assert.equal(r.statusCode, 200);
  assert.equal(r.payload.requested, "arm");
  assert.equal(db.paper_state[0].id, 1);
  assert.equal(db.paper_state[0].requested, "arm:2500:3");

  r = await b.call("paper-control", "POST", { action: "disarm" });
  assert.equal(r.statusCode, 200);
  assert.equal(db.paper_state[0].requested, "disarm");

  r = await b.call("paper-control", "POST", { action: "arm", leverage: 50 });
  assert.equal(r.statusCode, 400);
  r = await b.call("paper-control", "GET");
  assert.equal(r.statusCode, 405); // answered on Vercel, before any forwarding
  assert.equal(hops.length, 3);
  assert.equal(hops[0].url, EDGE + "paper-control");
});

test("end to end: x-paper-token reaches a token check that lives in the edge function", async () => {
  const db = fakeSupabase();
  production(db, { edgeEnvVars: { PAPER_CONTROL_TOKEN: "let-me-in" } });
  const b = browser();
  let r = await b.call("paper-control", "POST", { action: "disarm" });
  assert.equal(r.statusCode, 401);
  r = await b.call("paper-control", "POST", { action: "disarm" }, { "x-paper-token": "wrong" });
  assert.equal(r.statusCode, 401);
  r = await b.call("paper-control", "POST", { action: "disarm" }, { "x-paper-token": "let-me-in" });
  assert.equal(r.statusCode, 200);
  assert.equal(db.paper_state.length, 1);
});

test("parity: odd requests get the same answer through the edge function as with a key on Vercel", async () => {
  // Each request is answered twice by the real handlers: once with a key on
  // "Vercel", once without (so it goes through the forwarder and the edge
  // function). Status and body must match, and so must what reached the tables.
  const brokenJson = (req) =>
    Object.defineProperty(req, "body", {
      get() {
        throw new Error("Invalid JSON"); // what Vercel does on reading a broken JSON body
      },
    });
  const bytes = (text) => (req) => Object.assign(req, { body: new TextEncoder().encode(text) });
  const cases = [
    // [endpoint, logged in?, how the body is damaged, expected status]
    ["auth", false, brokenJson, 400],
    ["account", false, brokenJson, 401], // the login check comes first, as it always did
    ["account", true, brokenJson, 400],
    ["paper-control", false, brokenJson, 400],
    ["auth", false, bytes('{"action":"logout"}'), 400],
    ["account", true, bytes('{"action":"deposit","amount":5,"method":"instant"}'), 400],
    ["paper-control", false, bytes('{"action":"disarm"}'), 400],
  ];
  const run = async (withKey, [name, loggedIn, damage]) => {
    const db = fakeSupabase();
    if (withKey) {
      useFetch(async (url, init) => {
        assert.ok(url.startsWith(REST), `forwarded although a key is set: ${url}`);
        return db.handle(url, init);
      });
      process.env.SUPABASE_SECRET_KEY = TEST_KEY;
    } else {
      production(db);
    }
    try {
      const headers = { "content-type": "application/json" };
      if (loggedIn) {
        process.env.SUPABASE_SECRET_KEY = TEST_KEY;
        headers.cookie = `se_session=${lib.signSession(lib.config().secret, 7, "parity")}`;
        if (!withKey) delete process.env.SUPABASE_SECRET_KEY;
      }
      const res = vercelRes();
      await vercel[name](damage(vercelReq({ method: "POST", url: `/api/${name}`, headers })), res);
      return { status: res.statusCode, payload: res.payload, cookie: res.headers["set-cookie"], writes: db.calls.filter((c) => c.method !== "GET") };
    } finally {
      delete process.env.SUPABASE_SECRET_KEY;
    }
  };
  for (const c of cases) {
    const label = `${c[0]} ${c[1] ? "logged in" : "logged out"} ${c[2] === brokenJson ? "broken JSON" : "raw bytes"}`;
    const direct = await run(true, c);
    const viaEdge = await run(false, c);
    assert.equal(direct.status, c[3], label);
    assert.deepEqual(viaEdge, direct, label);
    assert.deepEqual(direct.writes, [], label);
  }
});

test("with a key of its own, Vercel does the work itself and never forwards", async () => {
  const db = fakeSupabase();
  useFetch(async (url, init) => {
    assert.ok(url.startsWith(REST), `forwarded although a key is set: ${url}`);
    return db.handle(url, init);
  });
  process.env.SUPABASE_SECRET_KEY = TEST_KEY;
  try {
    const b = browser();
    let r = await b.call("auth");
    assert.deepEqual(r.payload, { user: null });
    r = await b.call("auth", "POST", { action: "register", username: "direct", password: "correct horse" });
    assert.equal(r.statusCode, 200);
    assert.match([].concat(r.headers["set-cookie"])[0], /^se_session=v1\.1\..*; Path=\/; HttpOnly; SameSite=Lax; Max-Age=2592000; Secure$/);
    r = await b.call("account", "POST", { action: "deposit", amount: 25, method: "instant" });
    assert.equal(r.statusCode, 200);
    r = await b.call("account");
    assert.equal(r.payload.wallet.balance, 25);
    r = await b.call("paper-control", "POST", { action: "disarm" });
    assert.equal(r.statusCode, 200);
    assert.ok(fetchLog.length > 0);
    assert.ok(fetchLog.every((c) => c.url.startsWith(REST)));
  } finally {
    delete process.env.SUPABASE_SECRET_KEY;
  }
});

test("a key that could not be sent as a header is never used, so it cannot show up in an error", async () => {
  // Node and Deno both quote the offending value in their "invalid header
  // value" error, and the handlers put error text into their answers.
  const BROKEN = "sb_secret_MADEUP_first-line\nMADEUP_second-line";
  const seen = [];
  const note = (r) => seen.push(JSON.stringify(r));
  process.env.SUPABASE_SECRET_KEY = BROKEN;
  try {
    assert.equal(sharedEnv.secretKey(), undefined);
    assert.ok(lib.config().error);

    // On Vercel: treated as no key, so the request is handed on. The real
    // Headers class checks what would be sent.
    useFetch(async (url, init) => {
      assert.ok(url.startsWith(EDGE), `the broken key was used against ${url}`);
      new Headers(init.headers);
      return edgeAnswer(200, { ok: true });
    });
    for (const [name, body] of [
      ["auth", { action: "login", username: "someone", password: "correct horse" }],
      ["account", { action: "stop" }],
      ["paper-control", { action: "disarm" }],
    ]) {
      const res = vercelRes();
      await vercel[name](vercelReq({ method: "POST", url: `/api/${name}`, body }), res);
      assert.equal(res.statusCode, 200, name);
      note(res.payload);
    }

    // Inside the edge function: a 501, and nothing went anywhere.
    useFetch(null);
    const serve = adapter.makeHandler(edgeHandlers);
    for (const name of ["auth", "account", "paper-control"]) {
      const r = await serve(
        new Request(EDGE + name, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ action: "login", username: "someone", password: "correct horse" }),
        }),
      );
      assert.equal(r.status, 501, name);
      note(await r.text());
    }
    assert.equal(fetchLog.length, 0);
  } finally {
    delete process.env.SUPABASE_SECRET_KEY;
  }
  for (const text of seen) assert.doesNotMatch(text, /MADEUP/);

  // Spaces or a line break around an otherwise good key are only trimmed.
  process.env.SUPABASE_SECRET_KEY = `  ${TEST_KEY}\n`;
  try {
    assert.equal(sharedEnv.secretKey(), TEST_KEY);
    assert.equal(lib.config().key, TEST_KEY);
  } finally {
    delete process.env.SUPABASE_SECRET_KEY;
  }
  for (const odd of ["", "   ", "a b", "a\tb", "a\rb", "caf\u00e9", "\u201cquoted\u201d"]) {
    process.env.SUPABASE_SECRET_KEY = odd;
    try {
      assert.equal(sharedEnv.secretKey(), undefined, JSON.stringify(odd));
    } finally {
      delete process.env.SUPABASE_SECRET_KEY;
    }
  }
});

/* ------------------------------------------------------- edge start-up */

function fakeDeno(vars) {
  return { env: { get: (name) => vars[name] } };
}

test("edge start-up: the key Supabase injects becomes SUPABASE_SECRET_KEY", async () => {
  try {
    edgeEnv.applyEdgeEnv(fakeDeno({ SUPABASE_SERVICE_ROLE_KEY: "legacy-service-role" }));
    assert.equal(process.env.SUPABASE_SECRET_KEY, "legacy-service-role");
    assert.equal(sharedEnv.envVar("SUPABASE_SECRET_KEY"), "legacy-service-role");

    delete process.env.SUPABASE_SECRET_KEY;
    edgeEnv.applyEdgeEnv(
      fakeDeno({
        SUPABASE_SERVICE_ROLE_KEY: "legacy-service-role",
        SUPABASE_SECRET_KEYS: JSON.stringify({ other: "sb_secret_other", default: "sb_secret_default" }),
        SUPABASE_URL: "https://vjjnowmsvngijxvkvqhx.supabase.co",
      }),
    );
    assert.equal(process.env.SUPABASE_SECRET_KEY, "sb_secret_default");
    assert.equal(process.env.SUPABASE_URL, "https://vjjnowmsvngijxvkvqhx.supabase.co");

    delete process.env.SUPABASE_SECRET_KEY;
    edgeEnv.applyEdgeEnv(fakeDeno({ SUPABASE_SECRET_KEYS: JSON.stringify({ billing: "sb_secret_billing" }) }));
    assert.equal(process.env.SUPABASE_SECRET_KEY, "sb_secret_billing");

    delete process.env.SUPABASE_SECRET_KEY;
    edgeEnv.applyEdgeEnv(fakeDeno({ SUPABASE_SECRET_KEYS: "not json", SUPABASE_SERVICE_ROLE_KEY: "legacy-2" }));
    assert.equal(process.env.SUPABASE_SECRET_KEY, "legacy-2");

    // a key that is already set is left alone
    edgeEnv.applyEdgeEnv(fakeDeno({ SUPABASE_SERVICE_ROLE_KEY: "something-else" }));
    assert.equal(process.env.SUPABASE_SECRET_KEY, "legacy-2");

    // nothing injected, or not running under Deno at all: nothing happens
    delete process.env.SUPABASE_SECRET_KEY;
    edgeEnv.applyEdgeEnv(fakeDeno({}));
    edgeEnv.applyEdgeEnv(undefined);
    edgeEnv.applyEdgeEnv({ env: { get() { throw new Error("no permission"); } } });
    assert.equal(process.env.SUPABASE_SECRET_KEY, undefined);
  } finally {
    for (const name of SETTINGS) delete process.env[name];
  }
});

test("edge start-up: works even where the environment cannot be written", async () => {
  const readOnly = new Proxy({}, {
    set() {
      throw new TypeError("NotSupported: env is read-only here");
    },
  });
  assert.equal(sharedEnv.envVar("SE_TEST_READ_ONLY"), undefined);
  sharedEnv.envDefault("SE_TEST_READ_ONLY", "kept in memory", readOnly);
  assert.equal(sharedEnv.envVar("SE_TEST_READ_ONLY"), "kept in memory");
  assert.equal(process.env.SE_TEST_READ_ONLY, undefined);

  // a silently ignored write is caught the same way
  sharedEnv.envDefault("SE_TEST_IGNORED", "also kept", new Proxy({}, { set: () => true }));
  assert.equal(sharedEnv.envVar("SE_TEST_IGNORED"), "also kept");

  // and an empty value never becomes a setting
  sharedEnv.envDefault("SE_TEST_EMPTY", "");
  sharedEnv.envDefault("SE_TEST_EMPTY", undefined);
  assert.equal(sharedEnv.envVar("SE_TEST_EMPTY"), undefined);
});

test("sessions: signed with one key, refused with another", () => {
  // The edge function derives its signing key from the key Supabase injects.
  // A machine holding a different key derives a different one, so a cookie
  // from one is simply "not logged in" on the other -- never an error.
  const secretFor = (key) => {
    process.env.SUPABASE_SECRET_KEY = key;
    try {
      return lib.config().secret;
    } finally {
      delete process.env.SUPABASE_SECRET_KEY;
    }
  };
  const a = secretFor("key-in-the-edge-function");
  const b = secretFor("key-on-another-machine");
  assert.notEqual(a, b);
  const token = lib.signSession(a, 3, "bob");
  assert.deepEqual(lib.readSession(a, token), { id: 3, username: "bob" });
  assert.equal(lib.readSession(b, token), null);
});

/* --------------------------------------------------- copies and bundle */

test("sync: the copies in _shared/ match website/api/", () => {
  assert.deepEqual(syncer.problems(), []);
  assert.deepEqual(syncer.neededFiles(), ["_edge.js", "_env.js", "_lib.js", "account.js", "auth.js", "paper-control.js"]);
  const run = spawnSync(process.execPath, [path.join(ROOT, "supabase", "sync-edge.mjs"), "--check"], { encoding: "utf8" });
  assert.equal(run.status, 0, run.stderr);
});

test("sync: --check notices stale, missing and stray files", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "edge-sync-"));
  try {
    const out = path.join(tmp, "_shared");
    assert.deepEqual(syncer.problems(syncer.SRC_DIR, out).length, 6); // nothing there yet
    syncer.sync(syncer.SRC_DIR, out);
    assert.deepEqual(syncer.problems(syncer.SRC_DIR, out), []);
    assert.ok(fs.readFileSync(path.join(out, "auth.js"), "utf8").startsWith("// GENERATED COPY of website/api/auth.js"));

    fs.appendFileSync(path.join(out, "auth.js"), "\n// hand edit\n");
    fs.rmSync(path.join(out, "_lib.js"));
    fs.writeFileSync(path.join(out, "stray.js"), "");
    assert.deepEqual(syncer.problems(syncer.SRC_DIR, out).sort(), ["missing: _lib.js", "stale: auth.js", "unexpected: stray.js"]);

    syncer.sync(syncer.SRC_DIR, out);
    assert.deepEqual(syncer.problems(syncer.SRC_DIR, out), []);

    // a source that imports from outside website/api/ cannot be bundled
    const src = path.join(tmp, "src");
    fs.mkdirSync(src);
    fs.writeFileSync(path.join(src, "auth.js"), 'import x from "../outside.js";\n');
    assert.throws(() => syncer.neededFiles(src, ["auth.js"]), /only node: built-ins/);
    fs.writeFileSync(path.join(src, "auth.js"), 'import x from "some-package";\n');
    assert.throws(() => syncer.neededFiles(src, ["auth.js"]), /only node: built-ins/);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("bundle: index.ts reaches every file in the function folder, and nothing outside it", () => {
  // The Supabase CLI finds the files to upload by scanning for import
  // statements with this pattern (pkg/function in supabase/cli). Scanning the
  // same way here catches a string that would look like a path to it.
  const cliPattern = /(?:import|export)\s+(?:{[^{}]+}|.*?)\s*(?:from)?\s*['"](.*?)['"]|import\(\s*['"](.*?)['"]\)/gi;
  const all = new Set();
  const walk = (dir) => {
    for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
      const p = path.join(dir, e.name);
      if (e.isDirectory()) walk(p);
      else all.add(p);
    }
  };
  walk(FN_DIR);

  const reached = new Set();
  const todo = [path.join(FN_DIR, "index.ts")];
  while (todo.length) {
    const file = todo.pop();
    if (reached.has(file)) continue;
    reached.add(file);
    for (const m of fs.readFileSync(file, "utf8").matchAll(cliPattern)) {
      const spec = (m[1] || m[2] || "").trim();
      if (!spec.startsWith(".") && !spec.startsWith("/")) continue; // node: built-ins, plain words
      const target = path.resolve(path.dirname(file), spec);
      assert.ok(target.startsWith(FN_DIR + path.sep), `${path.basename(file)}: "${spec}" points outside the function folder`);
      assert.ok(fs.existsSync(target), `${path.basename(file)}: "${spec}" does not exist`);
      todo.push(target);
    }
  }
  assert.deepEqual([...reached].sort(), [...all].sort());
});

test("bundle: the function's code uses nothing Deno would lack", () => {
  const files = [
    ...fs.readdirSync(FN_DIR).filter((f) => /\.(js|ts)$/.test(f)).map((f) => path.join(FN_DIR, f)),
    ...fs.readdirSync(path.join(FN_DIR, "_shared")).map((f) => path.join(FN_DIR, "_shared", f)),
  ];
  assert.equal(files.length, 9);
  for (const file of files) {
    const name = path.relative(FN_DIR, file);
    const code = fs.readFileSync(file, "utf8").replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|\s)\/\/.*$/gm, "$1");
    for (const m of code.matchAll(/from\s*["']([^"']+)["']|import\s*["']([^"']+)["']/g)) {
      const spec = m[1] || m[2];
      assert.ok(spec.startsWith("node:") || /^\.\/[\w./-]+\.js$/.test(spec), `${name}: import "${spec}"`);
    }
    if (/\bBuffer\b/.test(code)) assert.match(code, /import \{ Buffer \} from "node:buffer"/, `${name}: Buffer without an import`);
    if (/\bprocess\./.test(code)) assert.match(code, /import process from "node:process"/, `${name}: process without an import`);
    assert.doesNotMatch(code, /\brequire\s*\(|\b__dirname\b|\b__filename\b|\bmodule\.exports\b/, name);
  }
  // index.ts stays a wiring file: env first, then the three routes
  const index = fs.readFileSync(path.join(FN_DIR, "index.ts"), "utf8").replace(/^\s*\/\/.*$/gm, "").trim();
  const lines = index.split("\n").map((l) => l.replace(/\s*\/\/.*$/, "").trim()).filter(Boolean);
  assert.deepEqual(lines, [
    'import "./env.js";',
    'import { makeHandler } from "./adapter.js";',
    'import auth from "./_shared/auth.js";',
    'import account from "./_shared/account.js";',
    'import paperControl from "./_shared/paper-control.js";',
    'Deno.serve(makeHandler({ auth, account, "paper-control": paperControl }));',
  ]);
  assert.doesNotMatch(fs.readFileSync(path.join(FN_DIR, "adapter.js"), "utf8"), /\bfetch\s*\(/);
});

test("index.ts itself runs: start-up order, key choice and routing, with a stand-in for Deno", () => {
  // index.ts holds no TypeScript-only syntax, so Node can run a copy of the
  // whole function folder as it is. `Deno` is replaced by a stand-in with a
  // made-up environment; the database address is made up too, so a call to
  // it proves the settings were in place BEFORE the handlers were loaded
  // (they read the address once, at import).
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "edge-index-"));
  try {
    fs.cpSync(FN_DIR, path.join(dir, "api"), { recursive: true });
    fs.copyFileSync(path.join(dir, "api", "index.ts"), path.join(dir, "api", "index.mjs"));
    fs.writeFileSync(path.join(dir, "package.json"), '{"type":"module"}');
    fs.writeFileSync(
      path.join(dir, "run.mjs"),
      `
      const vars = JSON.parse(process.argv[2]);
      let served;
      globalThis.Deno = { env: { get: (k) => vars[k] }, serve: (h) => { served = h; } };
      const calls = [];
      globalThis.fetch = async (url, init = {}) => {
        const h = new Headers(init.headers);
        calls.push({ url: String(url), apikey: h.get("apikey"), authorization: h.get("authorization") });
        return new Response("[]", { status: 200 });
      };
      await import("./api/index.mjs");
      const out = {};
      const call = async (name, p, init) => {
        const r = await served(new Request("http://edge-runtime.internal/api/" + p, init));
        out[name] = { status: r.status, mark: r.headers.get("x-se-edge"), cookies: r.headers.getSetCookie(), body: await r.text() };
      };
      const json = (o) => ({ method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(o) });
      await call("who", "auth");
      await call("logout", "auth", json({ action: "logout" }));
      await call("login", "auth", json({ action: "login", username: "alice", password: "whatever" }));
      await call("account", "account");
      await call("stop", "paper-control", json({ action: "disarm" }));
      await call("other", "nope");
      console.log(JSON.stringify({ out, calls }));
      `,
    );
    const run = (vars) => {
      const env = { ...process.env };
      for (const name of SETTINGS) delete env[name];
      const r = spawnSync(process.execPath, [path.join(dir, "run.mjs"), JSON.stringify(vars)], { encoding: "utf8", env });
      assert.equal(r.status, 0, r.stderr);
      return JSON.parse(r.stdout);
    };

    const url = "https://made-up-project.example.test";
    let got = run({ SUPABASE_URL: url, SUPABASE_SECRET_KEYS: '{"default":"made-up-new"}', SUPABASE_SERVICE_ROLE_KEY: "made-up-old" });
    assert.deepEqual(got.out.who, { status: 200, mark: "api", cookies: [], body: '{"user":null}' });
    assert.equal(got.out.logout.status, 200);
    assert.deepEqual(got.out.logout.cookies, ["se_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0; Secure"]);
    assert.equal(got.out.login.status, 401);
    assert.equal(got.out.account.status, 401);
    assert.equal(got.out.stop.status, 200);
    assert.equal(got.out.other.status, 404);
    assert.equal(got.calls.length, 2);
    for (const c of got.calls) {
      assert.ok(c.url.startsWith(url + "/rest/v1/"), c.url);
      assert.equal(c.apikey, "made-up-new");
      assert.equal(c.authorization, "Bearer made-up-new");
    }

    got = run({ SUPABASE_URL: url, SUPABASE_SERVICE_ROLE_KEY: "made-up-old" });
    assert.equal(got.out.stop.status, 200);
    assert.ok(got.calls.every((c) => c.apikey === "made-up-old" && c.url.startsWith(url)));

    // no key at all: a 501 from every route, and nothing is called -- not the
    // database, and above all not a forward
    got = run({});
    for (const name of ["who", "logout", "login", "account", "stop"]) assert.equal(got.out[name].status, 501, name);
    assert.deepEqual(got.calls, []);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test.after(() => {
  globalThis.fetch = realFetch;
});
