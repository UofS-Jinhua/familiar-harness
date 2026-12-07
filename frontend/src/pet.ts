// The desktop pet's page (pet.html), shown in a small transparent window while the app is minimized.
// It polls /api/pet: the server folds the task's events into one state (server/pet.py), and picks the
// pet whose family matches the task's model. Without a pet it animates the app's icon instead.
import { TOKEN } from "./api";
import "./pet.css";

interface Row { row: number; durations: number[] }
interface Pet { id: string; name: string; family: string; cell: [number, number]; rows: Record<string, Row>; sheet: string }
interface View { state: string; enabled: boolean; family: string | null; model: string; tool: string; pet: Pet | null }

const SCALE = 0.8; // a 192x208 cell shows at about 154x166
const POLL_MS = 500;
const LABELS: Record<string, string> = {
  thinking: "Thinking…", coding: "Coding…", waiting: "Needs you", done: "Done!", failed: "Failed", idle: "",
};

const root = document.getElementById("pet")!;
const bubble = root.querySelector<HTMLElement>(".bubble")!;
const sprite = root.querySelector<HTMLElement>(".sprite")!;
let shown: { pet: string; state: string } = { pet: "", state: "" };
let timer = 0;
const sheets = new Map<string, Promise<string>>();

/** The sheet as an object URL: fetched with the token header, so the token never appears in a URL. */
function sheetUrl(url: string): Promise<string> {
  let found = sheets.get(url);
  if (!found) {
    found = fetch(url, { headers: { Authorization: `Bearer ${TOKEN}` } })
      .then((r) => (r.ok ? r.blob() : Promise.reject(new Error(String(r.status)))))
      .then((b) => URL.createObjectURL(b));
    found.catch(() => sheets.delete(url));
    sheets.set(url, found);
  }
  return found;
}

function animate(pet: Pet, state: string): void {
  const row = pet.rows[state] ?? pet.rows.idle;
  const [w, h] = pet.cell;
  let frame = 0;
  window.clearTimeout(timer);
  const step = () => {
    sprite.style.backgroundPosition = `${-frame * w * SCALE}px ${-row.row * h * SCALE}px`;
    const wait = row.durations[frame];
    frame = (frame + 1) % row.durations.length;
    timer = window.setTimeout(step, wait);
  };
  step();
}

async function show(view: View): Promise<void> {
  root.hidden = !view.enabled;
  const label = LABELS[view.state] ?? "";
  bubble.hidden = !label;
  bubble.textContent = view.state === "coding" && view.tool ? `${label} ${view.tool}` : label;
  bubble.dataset.state = view.state;
  const key = { pet: view.pet ? `${view.pet.id}:${view.pet.sheet}` : "", state: view.state };
  if (key.pet === shown.pet && key.state === shown.state) return;
  shown = key;
  root.dataset.state = view.state;
  const pet = view.pet;
  if (!pet) { // no art: the app's icon, moved by CSS per state (pet.css)
    window.clearTimeout(timer);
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
  animate(pet, view.state);
}

async function poll(): Promise<void> {
  try {
    const response = await fetch("/api/pet", { headers: { Authorization: `Bearer ${TOKEN}` } });
    if (response.ok) await show(await response.json());
  } catch {
    // the server is restarting or gone; keep the last picture
  }
  window.setTimeout(poll, POLL_MS);
}

root.addEventListener("dblclick", () => (window as any).pywebview?.api?.show_main?.());
void poll();
