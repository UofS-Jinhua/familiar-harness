import DOMPurify from "dompurify";
import { marked } from "marked";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type MouseEvent } from "react";
import { createPortal } from "react-dom";
import { copyText } from "./components/CopyButton";
import { showDiagram, showDiagrams } from "./diagrams";
import type { DiagramViews } from "./diagramViewport";
import { usePageDark } from "./theme";

marked.setOptions({ gfm: true, breaks: true });

const escapeHtml = (s: string) =>
  s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

// Raw HTML in the model's text (a block or an inline tag) shows as the literal text the model wrote,
// never as real buttons, forms or images: answers often quote HTML outside a code span.
// A ```mermaid block still being streamed (no closing fence yet) is marked so it stays code until it is whole.
marked.use({
  renderer: {
    html({ text, block }) {
      if (!block) return escapeHtml(text);
      return `<p>${escapeHtml(text.replace(/\n+$/, "")).replace(/\n/g, "<br>")}</p>\n`;
    },
    code({ text, lang, raw }) {
      if ((lang ?? "").trim().split(/\s/)[0].toLowerCase() !== "mermaid") return false;
      const closed = /\n[ \t]*(`{3,}|~{3,})$/.test(raw.trimEnd());
      return `<pre${closed ? "" : ` class="mermaid-open"`}><code class="language-mermaid">${escapeHtml(text)}</code></pre>\n`;
    },
  },
});

/** Render model-written Markdown; the HTML is sanitized because the model can emit anything. */
export function Markdown({ text, className }: { text: string; className?: string }) {
  const html = useMemo(() => DOMPurify.sanitize(marked.parse(text, { async: false }) as string), [text]);
  const box = useRef<HTMLDivElement>(null);
  const expanded = useRef<HTMLDivElement>(null);
  const dialog = useRef<HTMLDivElement>(null);
  const views = useRef<DiagramViews>(new Map());
  const dark = usePageDark();
  const [zoomed, setZoomed] = useState<string | null>(null);

  // Before paint: each streaming delta resets the HTML; cached diagrams and their view are put straight back.
  useLayoutEffect(() => {
    if (!box.current) return;
    const dispose = showDiagrams(box.current, dark, views.current, setZoomed);
    for (const pre of box.current.querySelectorAll("pre")) {
      if (pre.querySelector(":scope > .copy-code")) continue;
      const button = document.createElement("button");
      button.className = "copy-code"; button.type = "button"; button.textContent = "Copy";
      pre.appendChild(button);
    }
    return dispose;
  }, [html, dark]);

  useLayoutEffect(() => {
    if (zoomed === null || !expanded.current) return;
    return showDiagram(expanded.current, zoomed, dark, views.current);
  }, [zoomed, dark]);

  useEffect(() => {
    if (zoomed === null) return;
    const previous = document.activeElement as HTMLElement | null;
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    dialog.current?.querySelector<HTMLButtonElement>("button")?.focus();
    const keydown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setZoomed(null);
      if (e.key !== "Tab") return;
      const focusable = dialog.current?.querySelectorAll<HTMLElement>('button, [tabindex="0"]');
      if (!focusable?.length) return;
      const first = focusable[0], last = focusable[focusable.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    };
    window.addEventListener("keydown", keydown);
    return () => {
      document.body.style.overflow = overflow;
      window.removeEventListener("keydown", keydown);
      if (previous?.isConnected) previous.focus({ preventScroll: true });
      else box.current?.querySelector<HTMLElement>(".mermaid-svg")?.focus({ preventScroll: true });
    };
  }, [zoomed]);

  const onClick = async (e: MouseEvent<HTMLDivElement>) => {
    const button = (e.target as Element).closest(".copy-code");
    const pre = button?.parentElement;
    if (!button || !pre) return;
    const code = pre.querySelector("code");
    if (await copyText((code ?? pre).textContent ?? "")) {
      button.textContent = "Copied";
      window.setTimeout(() => (button.textContent = "Copy"), 1200);
    }
  };

  return (
    <>
      <div ref={box} className={`markdown ${className ?? ""}`} onClick={onClick} dangerouslySetInnerHTML={{ __html: html }} />
      {zoomed !== null && createPortal(
        <div className="mermaid-zoom" onClick={(e) => { if (e.target === e.currentTarget) setZoomed(null); }}>
          <div ref={dialog} className="mermaid-zoom-panel" role="dialog" aria-modal="true" aria-label="Enlarged diagram">
            <header><span>Diagram</span><button type="button" aria-label="Close enlarged diagram" onClick={() => setZoomed(null)}>Close (Esc)</button></header>
            <div ref={expanded} className="mermaid-diagram" />
          </div>
        </div>,
        document.body,
      )}
    </>
  );
}
