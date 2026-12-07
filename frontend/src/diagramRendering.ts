import DOMPurify from "dompurify";
import { tidyMindmap } from "./mindmap";

export type Drawn = { svg: string } | { error: string };
const drawn = new Map<string, Drawn>();
const drawing = new Map<string, Promise<Drawn>>();
let queue: Promise<unknown> = Promise.resolve();
let drawCount = 0;

export const diagramKey = (source: string, dark: boolean) => `${dark ? "dark" : "light"}\n${source}`;
export const cachedDiagram = (source: string, dark: boolean) => drawn.get(diagramKey(source, dark));
export const diagramKind = (source: string) =>
  source.replace(/^\s*---[\s\S]*?\n---/, "").split("\n").map((l) => l.trim())
    .find((l) => l && !l.startsWith("%%"))?.split(/\s/)[0] ?? "";

// Read both explicit palettes, including light downloads while the page is dark, without changing the page's theme.
function themeTokens(dark: boolean) {
  const probe = document.createElement("div");
  for (const selector of [":root", ...(dark ? [':root[data-theme="dark"]'] : [])]) {
    for (const sheet of document.styleSheets) {
      try {
        for (const rule of sheet.cssRules) {
          if (!(rule instanceof CSSStyleRule) || rule.selectorText !== selector) continue;
          for (const name of rule.style) if (name.startsWith("--")) probe.style.setProperty(name, rule.style.getPropertyValue(name));
        }
      } catch { /* A host may also load a cross-origin stylesheet. */ }
    }
  }
  document.body.append(probe);
  const style = getComputedStyle(probe);
  const tokens = Object.fromEntries(["bg", "panel", "text", "dim", "border", "accent-text", "accent-soft", "code-bg", "sans", "ok", "branch", "warn", "error"]
    .map((name) => [name, style.getPropertyValue(`--${name}`).trim()]));
  probe.remove();
  return tokens;
}

const mix = (a: string, b: string, amount: number) => "#" + [1, 3, 5].map((i) =>
  Math.round(parseInt(a.slice(i, i + 2), 16) * (1 - amount) + parseInt(b.slice(i, i + 2), 16) * amount)
    .toString(16).padStart(2, "0")).join("");

function diagramTheme(dark: boolean) {
  const t = themeTokens(dark);
  const accent = t["accent-text"];
  const colors = [accent, t.ok, t.branch, t.warn, t.error,
    mix(accent, t.ok, .5), mix(t.branch, t.error, .4), mix(t.warn, t.ok, .5),
    mix(accent, t.branch, .5), mix(t.error, t.warn, .5), mix(t.ok, t.branch, .5)];
  const variables: Record<string, string | boolean> = {
    darkMode: dark, background: t.bg, fontFamily: t.sans, fontSize: "16px", dropShadow: "none", nodeShadow: false,
    primaryColor: mix(t.bg, accent, .08), primaryTextColor: t.text, primaryBorderColor: mix(t.bg, t.dim, .65),
    secondaryColor: t["accent-soft"], secondaryTextColor: t.text, secondaryBorderColor: accent,
    tertiaryColor: t.panel, tertiaryTextColor: t.text, tertiaryBorderColor: t.border,
    mainBkg: mix(t.bg, accent, .08), nodeBorder: mix(t.bg, t.dim, .65), nodeTextColor: t.text,
    textColor: t.text, lineColor: t.dim, edgeLabelBackground: t.bg,
    clusterBkg: t.panel, clusterBorder: t.border, titleColor: t.text,
    actorBkg: t.panel, actorBorder: t.dim, actorTextColor: t.text, actorLineColor: t.dim,
    signalColor: t.dim, signalTextColor: t.text, labelBoxBkgColor: t.panel, labelBoxBorderColor: t.border,
    labelTextColor: t.text, loopTextColor: t.text,
    activationBkgColor: t["accent-soft"], activationBorderColor: accent,
    noteBkgColor: t["code-bg"], noteBorderColor: t.dim, noteTextColor: t.text,
    attributeBackgroundColorOdd: t.bg, attributeBackgroundColorEven: t.panel,
    pieTitleTextColor: t.text, pieSectionTextColor: t.text, pieLegendTextColor: t.text,
    pieStrokeColor: t.bg, pieStrokeWidth: "2px", pieOuterStrokeColor: t.border,
    taskBkgColor: mix(t.bg, accent, .16), taskBorderColor: accent, taskTextColor: t.text,
    taskTextOutsideColor: t.text, taskTextLightColor: t.text, taskTextDarkColor: t.text,
    activeTaskBkgColor: t["accent-soft"], activeTaskBorderColor: accent,
    doneTaskBkgColor: t["code-bg"], doneTaskBorderColor: t.dim,
    critBkgColor: mix(t.bg, t.error, .16), critBorderColor: t.error,
    gridColor: t.border, sectionBkgColor: t.panel, altSectionBkgColor: t.bg,
    sectionBkgColor2: t.panel, sectionTitleColor: t.text, todayLineColor: t.error,
    git0: t["accent-soft"], gitBranchLabel0: t.text,
  };
  for (let i = 0; i < 12; i++) {
    const color = colors[(i + 10) % colors.length];  // cScale0 is the root; cScale1 is the first branch.
    variables[`cScale${i}`] = mix(t.bg, color, dark ? .20 : .13);
    variables[`cScaleLabel${i}`] = t.text;
    variables[`cScalePeer${i}`] = color;
    variables[`cScaleInv${i}`] = color;
    variables[`pie${i + 1}`] = mix(t.bg, color, dark ? .28 : .27);
  }
  return { variables, colors, t };
}

/** Draw once per theme and source. Streaming inserts this same sanitized SVG on every delta. */
export function drawMermaid(source: string, dark: boolean): Promise<Drawn> {
  const key = diagramKey(source, dark);
  const done = drawn.get(key);
  if (done) return Promise.resolve(done);
  const pending = drawing.get(key);
  if (pending) return pending;
  // initialize() changes the whole library, so render and post-processing share one queue.
  const job = queue.then(async (): Promise<Drawn> => {
    try {
      const mermaid = (await import("mermaid")).default;
      const { variables, colors, t } = diagramTheme(dark);
      const mindmap = diagramKind(source) === "mindmap";
      mermaid.initialize({
        startOnLoad: false, securityLevel: "strict", suppressErrorRendering: true, htmlLabels: false,
        // Settings the diagram's own front matter or %%{init}%% may not override (and, for a mind map, its layout).
        secure: ["secure", "securityLevel", "startOnLoad", "maxTextSize", "maxEdges", "suppressErrorRendering", "htmlLabels", ...(mindmap ? ["layout"] : [])],
        theme: "base", themeVariables: variables, fontFamily: t.sans,
        ...(mindmap ? { layout: "dagre" } : {}),
        flowchart: { wrappingWidth: 280, padding: 16, nodeSpacing: 36, rankSpacing: 48 },
        mindmap: { padding: 10, maxNodeWidth: 220 },
      });
      const id = `mermaid-${++drawCount}`;
      const { svg } = await mermaid.render(id, source);
      const host = document.createElement("div");
      host.style.cssText = "position:absolute;visibility:hidden;pointer-events:none;top:0;left:0";
      host.innerHTML = DOMPurify.sanitize(svg, { USE_PROFILES: { svg: true, svgFilters: true } });
      const picture = host.querySelector("svg")!;
      const style = document.createElementNS("http://www.w3.org/2000/svg", "style");
      style.textContent = `
        #${id} { background: ${t.bg}; }
        #${id} .node > rect.label-container { rx: 4px; ry: 4px; }
        #${id} .flowchart-link { stroke-width: 1.5px; }
        #${id} .mindmap-node > :is(circle, rect, polygon) ~ .label text { text-anchor: middle; }
        #${id} .mindmap-node > line { display: none; }
        #${id} .mindmap-node.section-root .text-inner-tspan { font-weight: 600; }
        #${id} .mindmap-node[data-depth="1"] .text-inner-tspan { font-weight: 600; }
        #${id} .edge { stroke-width: 1.75px; stroke-linecap: round; }
        ${colors.map((c, i) => `#${id} .section-edge-${i} { stroke: ${c}; }`).join("\n")}
      `;
      picture.append(style);
      document.body.append(host);
      try {
        if (mindmap) tidyMindmap(picture);
        // Fixes live inside the file too. Sanitize the final result, including all post-processing.
        return { svg: DOMPurify.sanitize(picture.outerHTML, { USE_PROFILES: { svg: true, svgFilters: true } }) };
      } finally { host.remove(); }
    } catch (e) {
      return { error: String((e as Error)?.message ?? e).trim() || "The diagram could not be drawn." };
    }
  });
  queue = job;
  drawing.set(key, job);
  void job.then((result) => {
    drawing.delete(key);
    if (drawn.size >= 200) drawn.delete(drawn.keys().next().value!);
    drawn.set(key, result);
  });
  return job;
}
