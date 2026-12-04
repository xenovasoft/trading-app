#!/usr/bin/env node
/**
 * Copies the three account endpoints, and every file they import, from
 * website/api/ into supabase/functions/api/_shared/.
 *
 * WHY COPIES
 * Vercel serves website/api/. The Supabase Edge Function `api` runs the same
 * handlers, but a function is deployed from its own folder only and cannot
 * reach files outside it. So the folder holds copies, and this script is the
 * only thing that writes them. website/api/ stays the one place to edit.
 *
 *   node supabase/sync-edge.mjs           write the copies
 *   node supabase/sync-edge.mjs --check   change nothing; exit 1 if any copy
 *                                         is missing, stale, or unexpected
 *
 * Run it after changing anything in website/api/ that the three endpoints
 * use, and before deploying the function. No dependencies.
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
export const SRC_DIR = path.join(ROOT, "website", "api");
export const OUT_DIR = path.join(ROOT, "supabase", "functions", "api", "_shared");
export const ENTRIES = ["auth.js", "account.js", "paper-control.js"];

// `import "x"`, `import a, { b } from "x"`, `export { a } from "x"`, also when
// the names are spread over several lines.
const IMPORT_RES = [
  /(?:^|\n)[ \t]*import\s*["']([^"']+)["']/g,
  /(?:^|\n)[ \t]*(?:import|export)\s+(?:[\w$*,\s]+|[\w$,\s]*\{[^}]*\})\s*from\s*["']([^"']+)["']/g,
];

function importsOf(text) {
  return IMPORT_RES.flatMap((re) => [...text.matchAll(re)].map((m) => m[1]));
}

export function banner(name) {
  return (
    `// GENERATED COPY of website/api/${name} -- do not edit here.\n` +
    `// Edit the original, then run: node supabase/sync-edge.mjs\n`
  );
}

// The entries plus everything they import, directly or not. Only files that
// sit beside them in website/api/ are allowed, so the copy is always complete.
export function neededFiles(srcDir = SRC_DIR, entries = ENTRIES) {
  const seen = new Set();
  const todo = [...entries];
  while (todo.length) {
    const name = todo.pop();
    if (seen.has(name)) continue;
    seen.add(name);
    const text = fs.readFileSync(path.join(srcDir, name), "utf8");
    if (/(?:^|[^\w$.])import\s*\(/.test(text)) {
      throw new Error(`${name} uses import(...): this script only follows plain import statements`);
    }
    for (const spec of importsOf(text)) {
      if (spec.startsWith("node:")) continue;
      if (!/^\.\/[A-Za-z0-9_.-]+\.js$/.test(spec)) {
        throw new Error(
          `${name} imports "${spec}": only node: built-ins and ./file.js beside it can run in the edge function`,
        );
      }
      todo.push(spec.slice(2));
    }
  }
  return [...seen].sort();
}

export function expected(srcDir = SRC_DIR, entries = ENTRIES) {
  const out = new Map();
  for (const name of neededFiles(srcDir, entries)) {
    out.set(name, banner(name) + fs.readFileSync(path.join(srcDir, name), "utf8"));
  }
  return out;
}

// What differs between what should be in outDir and what is. Empty = in sync.
export function problems(srcDir = SRC_DIR, outDir = OUT_DIR, entries = ENTRIES) {
  const want = expected(srcDir, entries);
  const found = [];
  for (const [name, text] of want) {
    const file = path.join(outDir, name);
    if (!fs.existsSync(file)) found.push(`missing: ${name}`);
    else if (fs.readFileSync(file, "utf8") !== text) found.push(`stale: ${name}`);
  }
  if (fs.existsSync(outDir)) {
    for (const name of fs.readdirSync(outDir)) {
      if (!want.has(name)) found.push(`unexpected: ${name}`);
    }
  }
  return found;
}

export function sync(srcDir = SRC_DIR, outDir = OUT_DIR, entries = ENTRIES) {
  const want = expected(srcDir, entries);
  fs.mkdirSync(outDir, { recursive: true });
  for (const name of fs.readdirSync(outDir)) {
    if (!want.has(name)) fs.rmSync(path.join(outDir, name), { recursive: true });
  }
  for (const [name, text] of want) fs.writeFileSync(path.join(outDir, name), text);
  return [...want.keys()];
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const rel = path.relative(ROOT, OUT_DIR);
  if (process.argv.includes("--check")) {
    const found = problems();
    if (found.length) {
      console.error(`${rel} is out of date:\n  ${found.join("\n  ")}\nrun: node supabase/sync-edge.mjs`);
      process.exit(1);
    }
    console.log(`${rel} matches website/api (${neededFiles().join(", ")})`);
  } else {
    console.log(`wrote ${rel}: ${sync().join(", ")}`);
  }
}
