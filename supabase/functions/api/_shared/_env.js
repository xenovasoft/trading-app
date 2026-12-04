// GENERATED COPY of website/api/_env.js -- do not edit here.
// Edit the original, then run: node supabase/sync-edge.mjs
/**
 * Where the endpoints read their settings from. The leading underscore keeps
 * Vercel from serving this file as an endpoint of its own.
 *
 * On Vercel this is process.env and nothing else. The same handlers also run
 * inside the Supabase Edge Function `api` (supabase/functions/api), where the
 * key arrives under a different name; that function calls envDefault() once
 * at start-up to fill in the names the handlers expect. Nothing on Vercel
 * calls envDefault(), so there envVar(name) is exactly process.env[name].
 */
import process from "node:process";

const fallback = Object.create(null);

export function envVar(name) {
  let value;
  try {
    value = process.env[name];
  } catch {
    // a runtime that refuses the read: treated as "not set"
  }
  return value || fallback[name] || undefined;
}

// Give `name` a value only if it has none. Tries the real environment first;
// if that is read-only (some edge runtimes refuse writes) the value is kept in
// memory instead, so envVar() finds it either way.
export function envDefault(name, value, env = process.env) {
  if (!value || envVar(name)) return;
  try {
    env[name] = value;
  } catch {
    // read-only environment
  }
  if (envVar(name) !== value) fallback[name] = value;
}

// The Supabase key, or undefined when there is none. A value that could not
// be sent as an HTTP header anyway (a line break or other stray character
// from a bad paste) also counts as none: the runtime's "invalid header value"
// error quotes the whole value, and the handlers put error text into their
// answers, so using such a key would hand it to whoever called.
export function secretKey() {
  const key = String(envVar("SUPABASE_SECRET_KEY") || "").trim();
  return /^[\x21-\x7e]+$/.test(key) ? key : undefined;
}
