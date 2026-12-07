import { useText } from "../language";
import { createContext, useContext, useEffect, useRef, useState, type MouseEvent } from "react";
import { createPortal } from "react-dom";
import type { FileSource } from "../api";
import { Codicon } from "./Codicon";
import { useDismiss } from "./Menu";

export const RevealContext = createContext<{ label: string; show: (path: string, source?: FileSource) => void } | null>(null);

/** A local file action shared by saved images, documents and Chat folders. */
export function RevealButton({ path, source }: { path: string; source?: FileSource }) {
  const reveal = useContext(RevealContext);
  if (!reveal) return null;
  return <button className="action reveal-button" title={reveal.label} aria-label={reveal.label}
    onClick={(e) => { e.stopPropagation(); reveal.show(path, source); }}><Codicon name="folder-opened" /></button>;
}

/** Fixed-position portal: tree/side-bar overflow must not clip the menu. */
export function RevealMenu({ path, source, position, onClose }: {
  path: string; source?: FileSource; position: { x: number; y: number }; onClose: () => void;
}) {
  const reveal = useContext(RevealContext);
  const box = useRef<HTMLDivElement>(null);
  useDismiss(box, true, onClose);
  useEffect(() => { box.current?.querySelector("button")?.focus(); }, []);
  if (!reveal) return null;
  return createPortal(<div className="menu reveal-menu" role="menu" ref={box}
    style={{ left: Math.max(4, Math.min(position.x, window.innerWidth - 254)),
      top: Math.max(4, Math.min(position.y, window.innerHeight - 44)) }}
    onKeyDown={(e) => { if (e.key === "Tab") onClose(); }}>
    <button className="menu-item" role="menuitem" onClick={() => { onClose(); reveal.show(path, source); }}>
      <Codicon name="folder-opened" /><span className="menu-label">{reveal.label}</span>
    </button>
  </div>, document.body);
}

/** A project's file-manager action in its ellipsis menu. */
export function ProjectReveal({ path }: { path: string }) {
  const t = useText();
  const reveal = useContext(RevealContext);
  const [position, setPosition] = useState<{ x: number; y: number } | null>(null);
  if (!reveal) return null;
  const open = (e: MouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    const rect = e.currentTarget.getBoundingClientRect();
    setPosition({ x: rect.left, y: rect.bottom });
  };
  return <>
    <button className="action" aria-label={t("Project actions", "项目操作")} title={t("Project actions", "项目操作")} onClick={open}>
      <Codicon name="ellipsis" />
    </button>
    {position && <RevealMenu path={path} position={position} onClose={() => setPosition(null)} />}
  </>;
}
