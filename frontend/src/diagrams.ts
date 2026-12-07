import { copyText } from "./components/CopyButton";
import { mountViewport, type DiagramViews } from "./diagramViewport";
import type { Drawn } from "./diagramRendering";

// Keep theme construction and mind-map geometry out of the main bundle as well as Mermaid itself.
let renderer: typeof import("./diagramRendering") | undefined;
let loading: Promise<typeof import("./diagramRendering")> | undefined;
const loadRenderer = () => loading ??= import("./diagramRendering").then((m) => (renderer = m));
const figureSource = new WeakMap<Element, string>();

const flash = (button: Element, text: string, back: string) => {
  button.textContent = text;
  window.setTimeout(() => (button.textContent = back), 1200);
};

function fillFigure(figure: HTMLElement, source: string, dark: boolean, result: Drawn, views: DiagramViews, enlarge?: () => void) {
  figure.dataset.theme = dark ? "dark" : "light";
  figure.replaceChildren();
  let dispose = () => {};
  if ("svg" in result) {
    dispose = mountViewport(figure, result.svg, views, `${enlarge ? "inline" : "overlay"}\n${source}`, enlarge);
  } else {
    const error = document.createElement("div");
    error.className = "mermaid-error";
    error.textContent = `Diagram not drawn: ${result.error}`;
    const pre = document.createElement("pre");
    const code = document.createElement("code");
    code.textContent = source; pre.append(code); figure.append(error, pre);
  }
  const caption = document.createElement("figcaption");
  for (const [act, label] of [["copy", "Copy source"], ["download", "Download SVG"]] as const) {
    if (act === "download" && !("svg" in result)) continue;
    const button = document.createElement("button");
    button.type = "button"; button.className = "mermaid-action"; button.textContent = label;
    button.addEventListener("click", async () => {
      if (act === "download") void downloadDiagram(source);
      else if (await copyText(source)) flash(button, "Copied", label);
    });
    caption.append(button);
  }
  figure.append(caption);
  return dispose;
}

export function showDiagram(figure: HTMLElement, source: string, dark: boolean, views: DiagramViews, enlarge?: () => void) {
  let active = true;
  let dispose = () => {};
  const fill = (result: Drawn) => {
    if (active && figure.isConnected) dispose = fillFigure(figure, source, dark, result, views, enlarge);
  };
  const done = renderer?.cachedDiagram(source, dark);
  if (done) fill(done);
  else void loadRenderer().then((m) => m.drawMermaid(source, dark)).then(fill);
  return () => { active = false; dispose(); };
}

/** Replace only closed fences. This runs before paint, synchronously for previously drawn diagrams. */
export function showDiagrams(box: HTMLElement, dark: boolean, views: DiagramViews, enlarge: (source: string) => void) {
  for (const code of box.querySelectorAll("pre:not(.mermaid-open) > code.language-mermaid")) {
    const pre = code.parentElement!;
    if (pre.closest(".mermaid-diagram")) continue;
    const figure = document.createElement("figure");
    figure.className = "mermaid-diagram";
    figureSource.set(figure, code.textContent ?? "");
    pre.replaceWith(figure); figure.append(pre);
  }
  const cleanup = [...box.querySelectorAll<HTMLElement>("figure.mermaid-diagram")].map((figure) => {
    const source = figureSource.get(figure) ?? "";
    return showDiagram(figure, source, dark, views, () => enlarge(source));
  });
  return () => cleanup.forEach((dispose) => dispose());
}

async function downloadDiagram(source: string) {
  const m = await loadRenderer();
  const result = await m.drawMermaid(source, false);
  if (!("svg" in result)) return;
  const svg = /^<svg[^>]*\sxmlns=/.test(result.svg) ? result.svg : result.svg.replace(/^<svg/, '<svg xmlns="http://www.w3.org/2000/svg"');
  const url = URL.createObjectURL(new Blob([svg], { type: "image/svg+xml" }));
  const link = document.createElement("a");
  link.href = url; link.download = `${m.diagramKind(source) || "diagram"}.svg`; link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
