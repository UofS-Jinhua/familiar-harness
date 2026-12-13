import { useText } from "../language";
import { useCallback, useEffect, useMemo, useState } from "react";
import { api, type ProcessInfo } from "../api";
import { pollWhileVisible } from "../poll";
import { ViewPane } from "./ActivityBar";
import { Codicon } from "./Codicon";
import { confirmAction } from "./ConfirmDialog";
import { basename } from "./ProjectMenu";
import { samePath } from "./Sidebar";

const REFRESH_MS = 2000;

function uptime(seconds: number): string {
  const s = Math.round(seconds);
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

function megabytes(bytes: number): string {
  return bytes ? `${Math.round(bytes / 1048576)} MB` : "";
}

/** Each process after its parent, with its depth, so a server shows under the shell that started it. */
function inTreeOrder(list: ProcessInfo[]): { item: ProcessInfo; depth: number }[] {
  const children = new Map<number, ProcessInfo[]>();
  for (const p of list) if (p.parent) children.set(p.parent, [...(children.get(p.parent) ?? []), p]);
  const out: { item: ProcessInfo; depth: number }[] = [];
  const walk = (p: ProcessInfo, depth: number) => {
    out.push({ item: p, depth });
    for (const c of children.get(p.pid) ?? []) walk(c, depth + 1);
  };
  for (const p of list) if (!p.parent) walk(p, 0);
  return out;
}

/**
 * The side bar's Processes view: what Familiar's tasks started that still runs (dev servers, watchers),
 * by project and chat, with Stop. A task stops what it left running when it ends; this is for the ones
 * running now, or a crashed run's leftovers. Refreshed every 2 seconds while it is shown.
 */
export function ProcessesView({ workDir, onChanged, onOpenChat }: {
  workDir: string;
  /** The count changed (the status bar and the activity bar show it). */
  onChanged: (count: number) => void;
  /** Open the chat a process belongs to. */
  onOpenChat: (folder: string, chatId: string) => void;
}) {
  const t = useText();
  const [list, setList] = useState<ProcessInfo[] | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(() => {
    api.processes().then((r) => { setList(r.processes); setError(""); onChanged(r.processes.length); })
      .catch((e) => setError(String(e.message ?? e)));
  }, [onChanged]);
  useEffect(() => {
    load();
    return pollWhileVisible(load, REFRESH_MS);
  }, [load]);

  const groups = useMemo(() => {
    const byFolder = new Map<string, Map<string, ProcessInfo[]>>();
    for (const p of list ?? []) {
      const chats = byFolder.get(p.folder) ?? new Map<string, ProcessInfo[]>();
      chats.set(p.chat_id, [...(chats.get(p.chat_id) ?? []), p]);
      byFolder.set(p.folder, chats);
    }
    // This window's project first.
    return [...byFolder.entries()].sort(([a], [b]) => Number(samePath(b, workDir)) - Number(samePath(a, workDir)));
  }, [list, workDir]);

  const stop = async (body: Parameters<typeof api.stopProcesses>[0], what: string) => {
    if (!(await confirmAction({ title: `Stop ${what}?`, message: "Everything it started is stopped too.",
      confirmLabel: "Stop", danger: true }))) return;
    setBusy(true);
    try {
      await api.stopProcesses(body);
    } catch (e: any) {
      setError(String(e.message ?? e));
    } finally {
      setBusy(false);
      load();
    }
  };

  const actions = (
    <>
      <button className="action" title={t("Refresh", "刷新")} aria-label={t("Refresh", "刷新")} onClick={load}><Codicon name="refresh" /></button>
      {list && list.length > 0 && (
        <button className="action" title={t("Stop all", "全部停止")} aria-label={t("Stop all", "全部停止")} disabled={busy}
          onClick={() => stop({ all: true }, `all ${list.length} processes`)}><Codicon name="debug-stop" /></button>
      )}
    </>
  );

  return (
    <ViewPane title={t("Running processes", "运行进程")} actions={actions}>
      {error && <div className="info small tone-error">{error}</div>}
      {list === null ? <div className="view-empty">{t("Looking…", "正在查找…")}</div> : list.length === 0 ? (
        <div className="view-empty">
          {t("Nothing the agent started is running. Dev servers, watchers and anything else its commands leave in the background show up here, with a Stop button.", "暂无助手启动的后台进程。开发服务器、监视进程等会在此显示，可在这里停止。")}
        </div>
      ) : groups.map(([folder, chats]) => (
        <section key={folder} className="process-group">
          <div className="list-row process-folder" title={folder}>
            <Codicon name={samePath(folder, workDir) ? "folder-opened" : "folder"} /> <span>{basename(folder) || folder}</span>
          </div>
          {[...chats.entries()].map(([chatId, items]) => (
            <div key={chatId} className="process-chat">
              <div className="list-row process-chat-head">
                <button className="link-button" title={t("Open this session", "打开此会话")} onClick={() => onOpenChat(folder, chatId)}>
                  <Codicon name="comment" /> {items[0].chat_title || `chat ${chatId}`}
                </button>
                <button className="action" title={t("Stop everything this session started", "停止此会话启动的所有进程")} aria-label={t("Stop this session's processes", "停止此会话的进程")}
                  disabled={busy} onClick={() => stop({ chat_id: chatId }, `everything this session started (${items.length})`)}>
                  <Codicon name="debug-stop" />
                </button>
              </div>
              {inTreeOrder(items).map(({ item, depth }) => (
                <div key={item.pid} className={`process-row ${item.orphaned ? "orphaned" : ""}`}
                  style={{ paddingLeft: 26 + depth * 12 }} title={`${item.command}\n${item.cwd}`}>
                  <div className="process-line">
                    <span className="mono">{item.pid}</span>
                    {item.ports.map((p) => <span key={p} className="chip">:{p}</span>)}
                    {item.orphaned && <span className="chip warn" title={t("The Familiar that started it is no longer running", "启动此进程的 Familiar 已退出")}>{t("orphaned", "孤立进程")}</span>}
                    <span className="dim">{uptime(item.uptime)}</span>
                    <span className="dim">{megabytes(item.memory)}</span>
                    <span className="spacer" />
                    {depth === 0 && (
                      <button className="action" title={`Stop ${item.pid} and what it started`} aria-label={`Stop process ${item.pid}`}
                        disabled={busy} onClick={() => stop({ pids: [item.pid] }, `process ${item.pid}`)}>
                        <Codicon name="debug-stop" />
                      </button>
                    )}
                  </div>
                  <div className="mono process-command">{item.command || item.name}</div>
                </div>
              ))}
            </div>
          ))}
        </section>
      ))}
    </ViewPane>
  );
}
