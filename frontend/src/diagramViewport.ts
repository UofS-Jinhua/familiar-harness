export type DiagramView = { mode: "auto" | "fit" | "manual"; scale: number; left: number; top: number };
export type DiagramViews = Map<string, DiagramView>;

/** One scroll canvas for inline and enlarged diagrams. Only SVG dimensions change; nothing is drawn again. */
export function mountViewport(figure: HTMLElement, markup: string, views: DiagramViews, key: string, enlarge?: () => void) {
  const toolbar = document.createElement("div");
  toolbar.className = "mermaid-toolbar";
  toolbar.setAttribute("role", "group");
  toolbar.setAttribute("aria-label", "Diagram zoom");
  const box = document.createElement("div");
  box.className = "mermaid-svg";
  box.tabIndex = 0;
  box.setAttribute("role", "region");
  box.setAttribute("aria-label", "Diagram. Plus and minus to zoom, 0 to fit. Drag to pan; double-click to toggle fit and 100%.");
  box.title = "Ctrl/⌘ + wheel to zoom · Drag to pan · Double-click to fit / 100%";
  const canvas = document.createElement("div");
  canvas.className = "mermaid-canvas";
  canvas.innerHTML = markup;
  const svg = canvas.querySelector("svg")!;
  const [, , width, height] = (svg.getAttribute("viewBox") ?? "").split(/[\s,]+/).map(Number);
  const w = width > 0 ? width : 640;
  const h = height > 0 ? height : 400;
  box.append(canvas);
  figure.append(toolbar, box);
  const restored = views.get(key);
  const view: DiagramView = restored ?? { mode: enlarge ? "auto" : "fit", scale: 1, left: 0, top: 0 };
  views.set(key, view);
  const readout = document.createElement("output");
  readout.className = "mermaid-scale";
  readout.setAttribute("aria-label", "Zoom level");
  let offsetX = 0, offsetY = 0;
  let availableWidth = 0, availableHeight = 0;
  const autoScale = () => Math.max(.6, Math.min(1, (box.clientWidth - 32) / w));
  const fitScale = () => Math.min((box.clientWidth - 32) / w, (box.clientHeight - 32) / h);
  const remember = () => { if (box.isConnected) { view.left = box.scrollLeft; view.top = box.scrollTop; } };
  const paint = () => {
    const sw = w * view.scale, sh = h * view.scale;
    const cw = Math.max(box.clientWidth, sw + 32), ch = Math.max(box.clientHeight, sh + 32);
    offsetX = (cw - sw) / 2; offsetY = (ch - sh) / 2;
    canvas.style.width = `${cw}px`; canvas.style.height = `${ch}px`;
    svg.style.cssText = `position:absolute;left:${offsetX}px;top:${offsetY}px;width:${sw}px;height:${sh}px;max-width:none;min-width:0;margin:0`;
    readout.textContent = `${Math.round(view.scale * 100)}%`;
    box.classList.toggle("can-pan", sw + 32 > box.clientWidth + 1 || sh + 32 > box.clientHeight + 1);
    fitButton.setAttribute("aria-pressed", String(view.mode === "fit"));
    naturalButton.setAttribute("aria-pressed", String(view.mode === "manual" && view.scale === 1));
  };
  const zoom = (scale: number, mode: DiagramView["mode"] = "manual", x = box.clientWidth / 2, y = box.clientHeight / 2) => {
    const dx = (box.scrollLeft + x - offsetX) / view.scale;
    const dy = (box.scrollTop + y - offsetY) / view.scale;
    view.scale = Math.max(.01, Math.min(8, scale)); view.mode = mode;
    paint();
    box.scrollLeft = offsetX + dx * view.scale - x;
    box.scrollTop = offsetY + dy * view.scale - y;
    remember();
  };
  const button = (label: string, title: string, action: () => void) => {
    const b = document.createElement("button");
    b.type = "button"; b.textContent = label; b.title = title;
    b.setAttribute("aria-label", title);
    b.addEventListener("click", action); toolbar.append(b);
    return b;
  };
  button("−", "Zoom out (-)", () => zoom(view.scale / 1.25));
  toolbar.append(readout);
  button("+", "Zoom in (+)", () => zoom(view.scale * 1.25));
  const fitButton = button("Fit", "Fit whole diagram (0)", () => zoom(fitScale(), "fit"));
  const naturalButton = button("100%", "Natural size", () => zoom(1));
  if (enlarge) button("Enlarge", "Enlarge diagram", enlarge);

  const resize = () => {
    if (!box.isConnected) return;
    if (enlarge) box.style.height = `${Math.min(window.innerHeight * .75, Math.max(180, h * autoScale() + 32))}px`;
    if (availableWidth === box.clientWidth && availableHeight === box.clientHeight) return;
    availableWidth = box.clientWidth; availableHeight = box.clientHeight;
    view.scale = view.mode === "fit" ? fitScale() : view.mode === "auto" ? autoScale() : view.scale;
    paint();
    box.scrollLeft = restored ? view.left : (box.scrollWidth - box.clientWidth) / 2;
    box.scrollTop = view.top;
    remember();
  };
  resize();
  const observer = new ResizeObserver(resize);
  observer.observe(box);
  box.addEventListener("scroll", remember);
  box.addEventListener("wheel", (e) => {
    if (!e.ctrlKey && !e.metaKey) return;  // overflow:hidden lets ordinary wheels scroll the conversation.
    e.preventDefault();
    const rect = box.getBoundingClientRect();
    const delta = e.deltaY * (e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? box.clientHeight : 1);
    // A mouse wheel notch (~100px) is one 1.2× step; a trackpad pinch sends many small deltas and zooms smoothly.
    const factor = Math.abs(delta) >= 50 ? 1.2 ** -Math.sign(delta) : Math.exp(-delta * .01);
    zoom(view.scale * factor, "manual", e.clientX - rect.left, e.clientY - rect.top);
  }, { passive: false });
  box.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (["+", "=", "-", "0", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(e.key)) e.preventDefault();
    if (e.key === "+" || e.key === "=") zoom(view.scale * 1.25);
    if (e.key === "-") zoom(view.scale / 1.25);
    if (e.key === "0") zoom(fitScale(), "fit");
    if (e.key === "ArrowLeft") box.scrollLeft -= 48;
    if (e.key === "ArrowRight") box.scrollLeft += 48;
    if (e.key === "ArrowUp") box.scrollTop -= 48;
    if (e.key === "ArrowDown") box.scrollTop += 48;
    remember();
  });
  let drag: { x: number; y: number; left: number; top: number; moved: boolean } | null = null;
  let suppressClick = false;
  let clickTimer = 0;
  box.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || e.pointerType === "touch") return;
    box.focus({ preventScroll: true });
    suppressClick = false;
    drag = { x: e.clientX, y: e.clientY, left: box.scrollLeft, top: box.scrollTop, moved: false };
  });
  box.addEventListener("pointermove", (e) => {
    if (!drag || !box.classList.contains("can-pan")) return;
    if (!drag.moved && Math.hypot(e.clientX - drag.x, e.clientY - drag.y) < 5) return;
    drag.moved = true;
    box.setPointerCapture(e.pointerId);
    box.classList.add("panning");
    box.scrollLeft = drag.left - (e.clientX - drag.x);
    box.scrollTop = drag.top - (e.clientY - drag.y);
    remember(); e.preventDefault();
  });
  const endDrag = () => { suppressClick = drag?.moved ?? false; drag = null; box.classList.remove("panning"); };
  box.addEventListener("pointerup", endDrag);
  box.addEventListener("pointercancel", endDrag);
  box.addEventListener("lostpointercapture", () => { if (drag) endDrag(); });
  box.addEventListener("click", () => {
    if (suppressClick) { suppressClick = false; return; }
    if (enlarge) { window.clearTimeout(clickTimer); clickTimer = window.setTimeout(enlarge, 500); }
  });
  box.addEventListener("dblclick", (e) => {
    e.preventDefault(); window.clearTimeout(clickTimer);
    zoom(view.mode === "fit" ? 1 : fitScale(), view.mode === "fit" ? "manual" : "fit");
  });
  return () => { remember(); observer.disconnect(); window.clearTimeout(clickTimer); };
}
