import { useLanguage, useText, type UiLanguage } from "../language";
import type { ChatRecord, ProjectEntry } from "../api";
import { ActionButton, ViewPane } from "./ActivityBar";
import { Codicon } from "./Codicon";
import { RevealButton } from "./Reveal";

function when(timestamp: number, language: UiLanguage): string {
  const date = new Date(timestamp * 1000);
  return date.toDateString() === new Date().toDateString()
    ? date.toLocaleTimeString(language, { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString(language, { month: "short", day: "numeric" });
}

/**
 * The Chat half of the workspace switch: conversations without a project, apart from the projects' sessions, the
 * way ChatGPT sits beside Codex. Each chat has a folder of its own for the stories, charts and pictures it makes.
 */
export function ChatView({ entry, inChat, selected, runningChat, onSelect, onNew, onDelete, onRefresh }: {
  entry: ProjectEntry | null;
  /** The window is on Chat now (rather than on a project). */
  inChat: boolean;
  selected: string | null;
  runningChat: string | null;
  onSelect: (chatId: string) => void;
  onNew: () => void;
  onDelete: (chat: ChatRecord) => void;
  onRefresh: () => void;
}) {
  const t = useText();
  const language = useLanguage();
  const chats = entry?.chats ?? [];
  return (
    <ViewPane title={t("Chat", "聊天")} actions={<>
      {selected && entry && <RevealButton path={`${entry.path.replace(/[\\/]+$/, "")}/${selected}`} />}
      <ActionButton icon="refresh" title={t("Refresh", "刷新")} onClick={onRefresh} />
    </>}>
      <button className={`new-chat-top ${inChat && selected === null ? "active" : ""}`} onClick={onNew}
        title={t("Talk, write, chart and draw, without a project", "无需打开项目即可聊天、写作、制图和绘画")}>
        <Codicon name="add" />
        <span>{t("New chat", "新建聊天")}</span>
      </button>
      <div className="list chat-list" role="list" aria-label={t("Chats without a project", "独立聊天")}>
        {chats.length === 0 && (
          <div className="view-empty">
            {t("Ask anything, write a story or a poem, chart some numbers or make a picture. No project needed.", "可以提问、写故事或诗、制作图表，或生成图片。")}
          </div>
        )}
        {chats.map((chat) => {
          const active = inChat && chat.id === selected;
          return (
            <div key={chat.id} role="listitem" tabIndex={0} className={`list-row chat-row ${active ? "selected" : ""}`}
              onClick={() => onSelect(chat.id)} onKeyDown={(e) => e.key === "Enter" && onSelect(chat.id)}>
              <span className="chat-twistie">
                {chat.id === runningChat || chat.running ? <Codicon name="loading" spin /> : <Codicon name="comment" />}
              </span>
              <span className="chat-text">
                <span className="chat-title">{chat.title || chat.last_task || t("(untitled)", "（无标题）")}</span>
                <span className="chat-meta">
                  {when(chat.updated || chat.created, language)} · {t(`${chat.task_count} message${chat.task_count === 1 ? "" : "s"}`, `${chat.task_count} 条消息`)}
                </span>
              </span>
              <span className="chat-actions" onClick={(e) => e.stopPropagation()}>
                {entry && <RevealButton path={`${entry.path.replace(/[\\/]+$/, "")}/${chat.id}`} />}
                <button className="action" title={t("Delete Chat (and its folder of files)", "删除聊天及其文件夹")} aria-label={t("Delete this chat", "删除此聊天")}
                  onClick={() => onDelete(chat)}>
                  <Codicon name="trash" />
                </button>
              </span>
            </div>
          );
        })}
      </div>
    </ViewPane>
  );
}
