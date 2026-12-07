import { Codicon } from "./Codicon";
import { useText } from "../language";

export type WorkspaceArea = "chat" | "projects";

/** The two places Familiar works in; tool views stay in the activity bar. */
export function WorkspaceSwitch({ area, running, onChange }: {
  area: WorkspaceArea;
  running: Partial<Record<WorkspaceArea, boolean>>;
  onChange: (area: WorkspaceArea) => void;
}) {
  const t = useText();
  return (
    <nav className="workspace-switch" aria-label={t("Workspace", "工作区")}>
      {([
        ["chat", "comment-discussion", t("Chat", "聊天"), t("Chat: talk, write, chart and draw, without a project", "聊天：无需项目即可聊天、写作、制图和绘画")],
        ["projects", "folder", t("Projects", "项目"), t("Projects: code, research and write in project sessions", "项目：在项目会话中编程、研究和写作")],
      ] as const).map(([id, icon, label, title]) => (
        <button key={id} className={area === id ? "selected" : ""} aria-pressed={area === id}
          title={title} onClick={() => onChange(id)}>
          <Codicon name={icon} /><span>{label}</span>
          {running[id] && <span className="workspace-running" title={t("A task is running", "有任务正在运行")} />}
        </button>
      ))}
    </nav>
  );
}
