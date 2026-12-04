/**
 * Start-up for the edge function: give the shared handlers the settings they
 * look for, under the names they look for them.
 *
 * Supabase puts a key that can write into every Edge Function's environment
 * by itself, so nobody has to copy a secret anywhere:
 *   SUPABASE_SECRET_KEYS       {"default":"sb_secret_..."}  (current keys)
 *   SUPABASE_SERVICE_ROLE_KEY  the older service_role key
 * The handlers read SUPABASE_SECRET_KEY, so that name is filled from the
 * first of those that exists. The older key is being retired by Supabase,
 * which is why the current one is preferred when both are there.
 *
 * index.ts loads this file before the handlers. The value is never logged
 * and never leaves the function.
 */
import { envDefault } from "./_shared/_env.js";

function defaultSecretKey(json) {
  try {
    const keys = JSON.parse(json);
    if (!keys || typeof keys !== "object") return undefined;
    const pick = typeof keys.default === "string" ? keys.default : Object.values(keys).find((v) => typeof v === "string");
    return pick || undefined;
  } catch {
    return undefined;
  }
}

export function applyEdgeEnv(deno = globalThis.Deno) {
  if (!deno || !deno.env) return;
  const get = (name) => {
    try {
      return deno.env.get(name) || undefined;
    } catch {
      return undefined;
    }
  };
  // Mirrored in case the runtime's process.env does not show Deno's variables.
  for (const name of ["SUPABASE_URL", "SUPABASE_SECRET_KEY", "AUTH_SECRET", "PAPER_CONTROL_TOKEN"]) {
    envDefault(name, get(name));
  }
  envDefault("SUPABASE_SECRET_KEY", defaultSecretKey(get("SUPABASE_SECRET_KEYS")) || get("SUPABASE_SERVICE_ROLE_KEY"));
}

applyEdgeEnv();
