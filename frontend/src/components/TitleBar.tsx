import { useEffect, useState, type ReactNode } from "react";
import { REMOTE_NAME } from "../api";
import { Codicon } from "./Codicon";
import { useText } from "../language";

/** The desktop window's controls, when the page draws the title bar (desktop.py, winframe.py); else null. */
function useWindowFrame(): { maximized: boolean } | null {
  const [frame, setFrame] = useState<{ maximized: boolean } | null>(null);
  useEffect(() => {
    let alive = true;
    let timer = 0;
    const bridge = () => (window as any).pywebview?.api;
    const update = async () => {
      const api = bridge();
      if (!api?.window_frame) return;
      try {
        if (await api.window_frame()) {
          const maximized = Boolean(await api.window_maximized());
          if (alive) setFrame({ maximized });
        }
      } catch {
        // an older desktop app without the calls keeps its system title bar
      }
    };
    // Maximizing by double click or Win+Up resizes the page too.
    const onResize = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(update, 150);
    };
    void update();
    window.addEventListener("pywebviewready", update);
    window.addEventListener("resize", onResize);
    return () => {
      alive = false;
      window.clearTimeout(timer);
      window.removeEventListener("pywebviewready", update);
      window.removeEventListener("resize", onResize);
    };
  }, []);
  return frame;
}

function WindowControls({ maximized }: { maximized: boolean }) {
  const t = useText();
  const maximize = maximized ? t("Restore Down", "还原窗口") : t("Maximize", "最大化");
  const api = (window as any).pywebview?.api;
  return (
    <div className="window-controls">
      <button className="window-control" title={t("Minimize", "最小化")} aria-label={t("Minimize", "最小化")} onClick={() => api?.window_minimize()}>
        <Codicon name="chrome-minimize" />
      </button>
      <button className="window-control" title={maximize} aria-label={maximize}
        onClick={() => api?.window_toggle_maximize()}>
        <Codicon name={maximized ? "chrome-restore" : "chrome-maximize"} />
      </button>
      <button className="window-control close" title={t("Close", "关闭")} aria-label={t("Close", "关闭")} onClick={() => api?.window_close()}>
        <Codicon name="chrome-close" />
      </button>
    </div>
  );
}

/** The top strip: the folder menu on the left, the command center in the middle, layout toggles on the right.
 *  In the Windows desktop window it is also the window's title bar: drag it, and its buttons minimize or close. */
export function TitleBar({ project, folderName, onCommandCenter, sidebarOpen, onToggleSidebar, editorOpen, onToggleEditor,
  home, onHome, dark, onToggleTheme, monitor }: {
  /** The folder button and its recent projects (see ProjectMenu.tsx). */
  project: ReactNode;
  folderName: string;
  onCommandCenter: () => void;
  sidebarOpen: boolean;
  onToggleSidebar: () => void;
  editorOpen: boolean;
  onToggleEditor: () => void;
  home: boolean;
  onHome: () => void;
  /** The page is dark now; the button switches to the other theme. */
  dark: boolean;
  onToggleTheme: () => void;
  /** The monitor's capsule (MonitorView.tsx), first on the right. */
  monitor?: ReactNode;
}) {
  const t = useText();
  const themeAction = dark ? t("Switch to the light theme", "切换到浅色主题") : t("Switch to the dark theme", "切换到深色主题");
  const frame = useWindowFrame();
  return (
    <header className={`titlebar ${frame ? "window-frame" : ""}`}>
      <div className="titlebar-left">
        <button className={`home-button ${home ? "active" : ""}`} onClick={onHome} aria-pressed={home}
          title={t("Home: running sessions and background tasks", "首页：会话和后台任务")} aria-label={t("Home", "首页")}>
          <img className="app-icon" src="icon.png" alt="" width={16} height={16} />
          <span className="app-name">Familiar</span>
        </button>
        {project}
      </div>
      <button className="command-center" onClick={onCommandCenter} title={t("Search files by name (Ctrl+P), or type > for commands (Ctrl+Shift+P)", "按名称搜索文件 (Ctrl+P)，或输入 > 查看命令 (Ctrl+Shift+P)")}>
        <Codicon name="search" />
        <span>{REMOTE_NAME ? `[${REMOTE_NAME}] ` : ""}{folderName || "Familiar"}</span>
      </button>
      <div className="titlebar-right">
        {monitor}
        <button className="action" onClick={onToggleTheme} title={themeAction} aria-label={themeAction}>
          <Codicon name="color-mode" />
        </button>
        <button className="action" onClick={onToggleSidebar} aria-pressed={sidebarOpen}
          title={t("Toggle Primary Side Bar (Ctrl+B)", "切换主侧栏 (Ctrl+B)")} aria-label={t("Toggle Primary Side Bar", "切换主侧栏")}>
          <Codicon name={sidebarOpen ? "layout-sidebar-left" : "layout-sidebar-left-off"} />
        </button>
        <button className="action" onClick={onToggleEditor} aria-pressed={editorOpen}
          title={t("Toggle Editor Area (files and diffs)", "切换编辑器（文件和差异）")} aria-label={t("Toggle Editor Area", "切换编辑器")}>
          <Codicon name={editorOpen ? "layout-sidebar-right" : "layout-sidebar-right-off"} />
        </button>
        {frame && <WindowControls maximized={frame.maximized} />}
      </div>
    </header>
  );
}
