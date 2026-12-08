import { useRef } from "react";

/**
 * The thin handle between two panes: dragging it resizes the pane on its *side*. The width follows the
 * pointer while dragging and *onDone* gets the final one, to be remembered for the next start; a double
 * click goes back to the default (*onReset*). With *onCollapse*, dragging well past the minimum (to under half of
 * it) hides the pane on release instead, as VS Code's side bar does.
 */
export function Sash({ side, width, min, max, onWidth, onDone, onReset, onCollapse }: {
  /** Which pane this handle resizes: the one on its left (the side bar) or on its right (the editor area). */
  side: "left" | "right";
  width: number;
  min: number;
  max: number;
  onWidth: (width: number) => void;
  onDone: (width: number) => void;
  onReset: () => void;
  onCollapse?: () => void;
}) {
  const start = useRef<{ x: number; width: number; last: number; collapse: boolean } | null>(null);
  const clamp = (w: number) => Math.round(Math.min(max, Math.max(min, w)));
  return (
    <div className="sash" role="separator" aria-orientation="vertical" aria-valuenow={width}
      onPointerDown={(e) => {
        e.preventDefault();
        e.currentTarget.setPointerCapture(e.pointerId);
        start.current = { x: e.clientX, width, last: width, collapse: false };
        document.body.classList.add("resizing");
      }}
      onPointerMove={(e) => {
        if (!start.current) return;
        const moved = e.clientX - start.current.x;
        const wanted = start.current.width + (side === "left" ? moved : -moved);
        const next = clamp(wanted);
        start.current.last = next;
        start.current.collapse = !!onCollapse && wanted < min / 2;
        e.currentTarget.classList.toggle("collapsing", start.current.collapse);
        onWidth(next);
      }}
      onPointerUp={(e) => {
        if (!start.current) return;
        e.currentTarget.releasePointerCapture(e.pointerId);
        document.body.classList.remove("resizing");
        e.currentTarget.classList.remove("collapsing");
        if (start.current.collapse) onCollapse!();
        else onDone(start.current.last);
        start.current = null;
      }}
      onDoubleClick={onReset} />
  );
}

/**
 * The handle above a pane at the bottom of a column (the side bar's Devices): dragging it up makes that pane
 * taller. Like *Sash*, the height follows the pointer and *onDone* gets the final one to remember.
 */
export function RowSash({ height, min, max, onHeight, onDone, onReset }: {
  height: number;
  min: number;
  max: () => number;
  onHeight: (height: number) => void;
  onDone: (height: number) => void;
  onReset: () => void;
}) {
  const start = useRef<{ y: number; height: number; last: number; max: number } | null>(null);
  return (
    <div className="row-sash" role="separator" aria-orientation="horizontal" aria-valuenow={height}
      onPointerDown={(e) => {
        e.preventDefault();
        e.currentTarget.setPointerCapture(e.pointerId);
        start.current = { y: e.clientY, height, last: height, max: Math.max(min, max()) };
        document.body.classList.add("resizing-rows");
      }}
      onPointerMove={(e) => {
        if (!start.current) return;
        const next = Math.round(Math.min(start.current.max, Math.max(min, start.current.height - (e.clientY - start.current.y))));
        start.current.last = next;
        onHeight(next);
      }}
      onPointerUp={(e) => {
        if (!start.current) return;
        e.currentTarget.releasePointerCapture(e.pointerId);
        document.body.classList.remove("resizing-rows");
        onDone(start.current.last);
        start.current = null;
      }}
      onDoubleClick={onReset} />
  );
}
