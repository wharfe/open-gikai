/**
 * Which files in data/threads/ are published per-date thread files (#53).
 *
 * summarize.py writes a resume sidecar, {date}.progress.json, into the same
 * directory. It is an object, not a thread array, so every reader that walks
 * data/threads/ has to skip it. That predicate used to be copied into each
 * reader, and copies break one at a time: #52's crash moved from
 * validate-data.mjs to generate-sitemap.mjs because only one copy was fixed.
 *
 * Single source of truth for the JS side: Next.js (import
 * "@/lib/thread-files.mjs") and the node-run build scripts, which cannot
 * import TypeScript — hence plain ESM, as with ministry.mjs. The Python side
 * has its own single copy in scripts/pipeline/thread_files.py.
 *
 * Not shared with apps/mcp: `vercel deploy` uploads apps/mcp alone, so it
 * cannot import anything from the repo root and keeps its own copy.
 */

/**
 * @param {string} name A file name (or path) inside data/threads/.
 * @returns {boolean}
 */
export function isThreadFile(name) {
  return name.endsWith(".json") && !name.endsWith(".progress.json");
}
