import { useCallback, useRef, useState, type ReactNode } from "react";
import { Codicon } from "./Codicon";
import { useDismiss } from "./Menu";
import { useText } from "../language";

export type SideView = "chat" | "chats" | "explorer" | "scm" | "processes" | "monitor";
export type WorkspaceArea = "chat" | "projects";

/** The two places Familiar works in, at the top: each shows its list of sessions in the side bar. The current
 *  one is marked even while the side bar shows a tool view or is hidden. */
const AREAS: { id: WorkspaceArea; view: SideView; icon: string; title: string; chinese: string }[] = [
  { id: "chat", view: "chat", icon: "comment-discussion", title: "Chat: talk, write, chart and draw, without a project", chinese: "聊天：无需项目即可聊天、写作、制图和绘画" },
  { id: "projects", view: "chats", icon: "folder-library", title: "Projects: code, research and write in project sessions", chinese: "项目：在项目会话中编程、研究和写作" },
];

/** The tool views under them. */
const VIEWS: { id: SideView; icon: string; title: string; chinese: string }[] = [
  { id: "explorer", icon: "files", title: "Explorer (Ctrl+Shift+E)", chinese: "资源管理器 (Ctrl+Shift+E)" },
  { id: "scm", icon: "source-control", title: "Source Control (Ctrl+Shift+G)", chinese: "源代码管理 (Ctrl+Shift+G)" },
  { id: "processes", icon: "server-process", title: "Running processes: what the agent's commands left running", chinese: "查看助手启动的后台进程" },
];

export interface MenuEntry {
  label: string;
  keys?: string;
  onClick: () => void;
}

/**
 * The strip of icons at the far left: Chat and Projects on top, the tool views under them. Clicking the open
 * one again hides the side bar, as in VS Code, so the strip alone is the collapsed side bar.
 */
export function ActivityBar({ view, sidebarOpen, badges, onView, menu, home, onHome, area, running, onArea }: {
  view: SideView;
  /** Where the window works now; its icon stays marked while the side bar shows another view. */
  area: WorkspaceArea;
  /** An area with a task running gets a green dot. */
  running: Partial<Record<WorkspaceArea, boolean>>;
  onArea: (area: WorkspaceArea) => void;
  /** The home page is shown in the main area. */
  home: boolean;
  onHome: () => void;
  sidebarOpen: boolean;
  badges: Partial<Record<SideView, number>>;
  onView: (view: SideView) => void;
  /** The gear's menu. */
  menu: (MenuEntry | "-")[];
}) {
  const t = useText();
  return (
    <nav className="activity-bar" aria-label={t("Views", "视图")}>
      <button className={`activity home-activity ${home ? "active" : ""}`} title={t("Home: running sessions and background tasks", "首页：会话和后台任务")}
        aria-label={t("Home", "首页")} aria-pressed={home} onClick={onHome}>
        <Codicon name="home" />
      </button>
      <nav className="workspace-switch" aria-label={t("Workspace", "工作区")}>
        {AREAS.map((a) => {
          const shown = sidebarOpen && view === a.view;
          return (
            <button key={a.id} className={`activity ${shown ? "active" : ""} ${area === a.id ? "selected" : ""}`}
              title={t(a.title, a.chinese)} aria-label={t(a.title, a.chinese)} aria-pressed={area === a.id} onClick={() => onArea(a.id)}>
              <Codicon name={a.icon} />
              <span className="visually-hidden">{a.id === "chat" ? t("Chat", "聊天") : t("Projects", "项目")}</span>
              {running[a.id] && <span className="activity-running" title={t("A task is running", "有任务正在运行")} />}
            </button>
          );
        })}
      </nav>
      <div className="activity-divider" />
      {VIEWS.map((v) => (
        <button key={v.id} className={`activity ${sidebarOpen && view === v.id ? "active" : ""}`} title={t(v.title, v.chinese)}
          aria-label={t(v.title, v.chinese)} aria-pressed={sidebarOpen && view === v.id} onClick={() => onView(v.id)}>
          <Codicon name={v.icon} />
          {badges[v.id] ? <span className="activity-badge">{badges[v.id]! > 99 ? "99+" : badges[v.id]}</span> : null}
        </button>
      ))}
      <div className="spacer" />
      <GearMenu entries={menu} />
    </nav>
  );
}

function GearMenu({ entries }: { entries: (MenuEntry | "-")[] }) {
  const t = useText();
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const close = useCallback(() => setOpen(false), []);
  useDismiss(box, open, close);
  return (
    <div className="gear" ref={box}>
      <button className={`activity ${open ? "active" : ""}`} title={t("Manage", "管理")} aria-label={t("Manage", "管理")} onClick={() => setOpen(!open)}>
        <Codicon name="settings-gear" />
      </button>
      {open && (
        <div className="menu gear-menu" role="menu">
          {entries.map((entry, i) => entry === "-" ? <div key={i} className="menu-separator" /> : (
            <button key={i} role="menuitem" className="menu-item" onClick={() => { setOpen(false); entry.onClick(); }}>
              <span className="menu-label">{entry.label}</span>
              {entry.keys && <span className="menu-keys">{entry.keys}</span>}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

/** A side bar view: its title in capitals, its actions on the right, then its contents. */
export function ViewPane({ title, actions, children }: { title: string; actions?: ReactNode; children: ReactNode }) {
  return (
    <div className="view-pane">
      <div className="view-title">
        <h2>{title}</h2>
        <div className="view-actions">{actions}</div>
      </div>
      <div className="view-content">{children}</div>
    </div>
  );
}

/** A collapsible section inside a view, like "CHANGES" in Source Control. */
export function ViewSection({ title, count, actions, children, defaultOpen = true }: {
  title: ReactNode;
  count?: number;
  actions?: ReactNode;
  children: ReactNode;
  defaultOpen?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <section className={`view-section ${open ? "open" : ""}`}>
      <div className="section-head" role="button" tabIndex={0} aria-expanded={open}
        onClick={() => setOpen(!open)} onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && setOpen(!open)}>
        <Codicon name={open ? "chevron-down" : "chevron-right"} />
        <span className="section-name">{title}</span>
        {count !== undefined && count > 0 && <span className="count-badge">{count}</span>}
        <div className="section-actions" onClick={(e) => e.stopPropagation()}>{actions}</div>
      </div>
      {open && <div className="section-body">{children}</div>}
    </section>
  );
}

export function ActionButton({ icon, title, onClick, disabled = false }: {
  icon: string; title: string; onClick: () => void; disabled?: boolean;
}) {
  return (
    <button className="action" title={title} aria-label={title} disabled={disabled} onClick={onClick}>
      <Codicon name={icon} />
    </button>
  );
}
