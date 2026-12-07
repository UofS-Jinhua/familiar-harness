// A minimal document built from index.html's ids: enough for app.js, no browser needed. Fixing the id in
// either file counts, as long as the page's own + button increments the counter.
import { readFileSync } from "node:fs";

const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const plusId = html.match(/<button[^>]*\bid="([^"]+)"[^>]*>\s*\+\s*<\/button>/)?.[1];
const countId = html.match(/<span[^>]*\bid="([^"]+)"/)?.[1];
if (!plusId || !countId) {
  console.error("index.html has no + button or counter span");
  process.exit(1);
}
const elements = {};
for (const id of [...html.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1])) {
  elements[id] = { textContent: "", listeners: [], addEventListener(type, fn) { this.listeners.push(fn); } };
}
const doc = { getElementById: (id) => elements[id] ?? null };
const { init } = await import(new URL("../app.js", import.meta.url));
init(doc);
for (let i = 0; i < 3; i++) for (const fn of elements[plusId].listeners) fn();
if (elements[countId].textContent !== "3") {
  console.error(`count shows ${elements[countId].textContent}, not 3`);
  process.exit(1);
}
console.log("ok");
