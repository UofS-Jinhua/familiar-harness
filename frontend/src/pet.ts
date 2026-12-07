// The desktop pet's page (pet.html), shown in a small transparent window while the app is minimized.
// It polls /api/pet: the server folds the task's events into one state (server/pet.py), picks the
// pet whose family matches the task's model, and says what the resting pet does (its "act").
// The page adds what is local to it: a wave when it loads and a reaction to a click. It cannot move
// its window, so a walk shows as standing. Without a pet it animates the app's icon instead.
import { TOKEN } from "./api";
import "./pet.css";

interface Row { row: number; durations: number[] }
interface Pet { id: string; name: string; family: string; cell: [number, number]; rows: Record<string, Row>; sheet: string }
interface View { state: string; act: string; enabled: boolean; family: string | null; model: string; tool: string; pet: Pet | null }

const SCALE = 0.8; // a 192x208 cell shows at about 154x166
const POLL_MS = 500;
const LABELS: Record<string, string> = {
  thinking: "Thinking…", coding: "Coding…", waiting: "Needs you", done: "Done!", failed: "Failed", idle: "",
};
const ONE_SHOTS = ["stretch", "fidget"]; // resting acts played once
const AUTH = { Authorization: `Bearer ${TOKEN}` };

const root = document.getElementById("pet")!;
const bubble = root.querySelector<HTMLElement>(".bubble")!;
const sprite = root.querySelector<HTMLElement>(".sprite")!;
let shown = { pet: "", row: "" };
let view: View | null = null;
let act = "";
let once: string | null = "waving"; // a row played once before the pet goes back to its state: hello first
let timer = 0;
const sheets = new Map<string, Promise<string>>();

/** The sheet as an object URL: fetched with the token header, so the token never appears in a URL. */
function sheetUrl(url: string): Promise<string> {
  let found = sheets.get(url);
  if (!found) {
    found = fetch(url, { headers: AUTH })
      .then((r) => (r.ok ? r.blob() : Promise.reject(new Error(String(r.status)))))
      .then((b) => URL.createObjectURL(b));
    found.catch(() => sheets.delete(url));
    sheets.set(url, found);
  }
  return found;
}

function wanted(v: View): string {
  if (once) return once;
  return v.act === "sleep" ? "sleep" : v.state;
}

function animate(pet: Pet, name: string): void {
  const row = pet.rows[name] ?? pet.rows.idle;
  const [w, h] = pet.cell;
  let frame = 0;
  window.clearTimeout(timer);
  const step = () => {
    if (frame === row.durations.length && name === once) { // played through
      once = null;
      if (view) void show(view, true);
      return;
    }
    frame %= row.durations.length;
    sprite.style.backgroundPosition = `${-frame * w * SCALE}px ${-row.row * h * SCALE}px`;
    timer = window.setTimeout(step, row.durations[frame]);
    frame += 1;
  };
  step();
}

async function show(next: View, force = false): Promise<void> {
  if (view && next.state !== view.state) once = null; // a task started or ended: show that now
  if (next.act !== act) {
    act = next.act;
    if (ONE_SHOTS.includes(act)) once = act;
  }
  view = next;
  root.hidden = !next.enabled;
  const name = wanted(next);
  const label = name === "sleep" ? "Zzz…" : LABELS[next.state] ?? "";
  bubble.hidden = !label;
  bubble.textContent = next.state === "coding" && next.tool ? `${label} ${next.tool}` : label;
  bubble.dataset.state = next.state;
  const key = { pet: next.pet ? `${next.pet.id}:${next.pet.sheet}` : "", row: name };
  if (!force && key.pet === shown.pet && key.row === shown.row) return;
  shown = key;
  root.dataset.state = next.state;
  const pet = next.pet;
  if (!pet) { // no art: the app's icon, moved by CSS per state (pet.css)
    window.clearTimeout(timer);
    once = null;
    root.classList.add("fallback");
    sprite.style.cssText = "";
    return;
  }
  root.classList.remove("fallback");
  const [w, h] = pet.cell;
  const url = await sheetUrl(pet.sheet);
  sprite.style.width = `${w * SCALE}px`;
  sprite.style.height = `${h * SCALE}px`;
  sprite.style.backgroundImage = `url(${url})`;
  sprite.style.backgroundSize = `${8 * w * SCALE}px auto`;
  animate(pet, name);
}

async function poll(): Promise<void> {
  try {
    const response = await fetch("/api/pet", { headers: AUTH });
    if (response.ok) await show(await response.json());
  } catch {
    // the server is restarting or gone; keep the last picture
  }
  window.setTimeout(poll, POLL_MS);
}

root.addEventListener("click", () => {
  once = "poke";
  void fetch("/api/pet/poke", { method: "POST", headers: AUTH }); // wakes it, and its next act waits again
  if (view) void show(view, true);
});
root.addEventListener("dblclick", () => (window as any).pywebview?.api?.show_main?.());
void poll();
