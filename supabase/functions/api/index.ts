// Supabase Edge Function "api": the website's /api/auth, /api/account and
// /api/paper-control, run here because Supabase gives its own functions a
// key that can write. The handlers in _shared/ are copies of website/api/
// made by supabase/sync-edge.mjs -- edit them there, not here.
//
// Deploy with JWT verification off (the handlers do their own login check,
// as they do on Vercel); see docs/user-accounts.md.
import "./env.js"; // first, so the key is in place before the handlers load
import { makeHandler } from "./adapter.js";
import auth from "./_shared/auth.js";
import account from "./_shared/account.js";
import paperControl from "./_shared/paper-control.js";

Deno.serve(makeHandler({ auth, account, "paper-control": paperControl }));
