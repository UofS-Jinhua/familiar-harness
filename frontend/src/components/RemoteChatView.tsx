import { useEffect, useMemo, useReducer, useState } from "react";
import { api, connectDevice, type AgentEvent, type TaskRecord } from "../api";
import { liveReducer } from "../live";
import { Codicon } from "./Codicon";
import type { RemoteChat } from "./DevicesSection";
import { basename } from "./ProjectMenu";
import { Transcript, type TaskView } from "./Transcript";
import { useText } from "../language";

interface Asked {
  kind: "approval" | "question";
  id: string;
  text: string; // the command, or the question
  reason?: string;
  options?: string[];
}

/** What the device is doing, from its event stream: which chat runs, and what it is waiting to be told. */
interface DeviceState {
  running: string | null; // the chat whose task runs there now
  asked: Asked[];
}

function deviceReducer(state: DeviceState, batch: AgentEvent[]): DeviceState {
  let { running, asked } = state;
  for (const e of batch) {
    if (e.type === "hello") {
      running = e.state?.busy ? e.state.chat_id ?? null : null;
      asked = [];
      for (const b of e.backlog ?? []) ({ asked } = askedAfter(asked, b));
    } else if (e.type === "task_started") {
      running = e.chat_id ?? null;
      asked = [];
    } else if (e.type === "task_finished") {
      if (e.chat_id === running) running = null;
      asked = [];
    } else {
      ({ asked } = askedAfter(asked, e));
    }
  }
  return { running, asked };
}

function askedAfter(asked: Asked[], e: AgentEvent): { asked: Asked[] } {
  if (e.type === "approval_request") return { asked: [...asked, { kind: "approval", id: e.id, text: e.command, reason: e.reason }] };
  if (e.type === "question_request") return { asked: [...asked, { kind: "question", id: e.id, text: e.question, options: e.options ?? [] }] };
  if (e.type === "approval_resolved" || e.type === "question_resolved") return { asked: asked.filter((a) => a.id !== e.id) };
  return { asked };
}

/**
 * A chat on another device, in the main area: its stored tasks, the running one live (folded from that
 * device's event stream the same way as this device's own, live.ts), and a box to act on it from here --
 * run a task there, add a message to the running one, stop it, answer what it asks (docs/devices.md, P3).
 * The task runs with that device's own models and settings.
 */
export function RemoteChatView({ chat, onClose, onChat }: {
  chat: RemoteChat;
  onClose: () => void;
  /** A new chat got its id from the device. */
  onChat: (chat: RemoteChat) => void;
}) {
  const t = useText();
  const [stored, setStored] = useState<TaskRecord[]>([]);
  const [error, setError] = useState("");
  const [online, setOnline] = useState(false);
  const [live, dispatch] = useReducer(liveReducer, null);
  const [device, dispatchDevice] = useReducer(deviceReducer, { running: null, asked: [] });
  const [reload, setReload] = useState(0);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!chat.chatId) {
      setStored([]);
      return;
    }
    api.deviceChat(chat.address, chat.chatId).then((d) => { setStored(d.tasks); setError(""); })
      .catch((e) => setError(String(e.message ?? e)));
  }, [chat.address, chat.chatId, reload]);

  useEffect(() => {
    const socket = connectDevice(chat.address, (events) => {
      dispatch(events);
      dispatchDevice(events);
      // A task over there ended: read the chat again, so the finished task shows as stored.
      if (events.some((e) => e.type === "task_finished")) setReload((n) => n + 1);
    }, setOnline);
    return () => socket.close();
  }, [chat.address]);

  const tasks: TaskView[] = useMemo(() => {
    // As on this device (App.tsx): a chain's links and its stored costs, so the result card shows its total.
    const views: TaskView[] = stored.map((t) => ({ id: t.id, task: t.task, events: t.events, live: false,
                                                   started: t.created, finished: t.finished,
                                                   continues: t.continues, cost: t.cost }));
    if (live && chat.chatId && live.chatId === chat.chatId) {
      const index = views.findIndex((v) => v.id === live.taskId);
      const saved = views[index];
      const view: TaskView = { id: live.taskId ?? "live", task: live.task, events: live.events, live: live.running,
                               started: live.started, finished: live.running ? null : live.finished,
                               continues: saved?.continues,
                               cost: !live.running && saved?.finished != null ? saved.cost : undefined };
      if (index >= 0) views[index] = view;
      else views.push(view);
    }
    return views;
  }, [stored, live, chat.chatId]);

  const runningHere = !!chat.chatId && device.running === chat.chatId;
  const runningElsewhere = device.running !== null && !runningHere;
  const act = async (name: "run" | "steer" | "stop" | "answer", body: Record<string, unknown>) => {
    setBusy(true);
    setError("");
    try {
      return await api.deviceAct(chat.address, name, body);
    } catch (e: any) {
      setError(String(e.message ?? e));
      return null;
    } finally {
      setBusy(false);
    }
  };
  const send = async () => {
    const message = text.trim();
    if (!message) return;
    const result = runningHere
      ? await act("steer", { chat_id: chat.chatId, text: message })
      : await act("run", chat.chatId ? { chat_id: chat.chatId, task: message } : { folder: chat.folder, task: message });
    if (result) {
      setText("");
      if (!chat.chatId && result.chat_id) onChat({ ...chat, chatId: result.chat_id, title: message.split("\n")[0].slice(0, 80) });
    }
  };
  const asked = runningHere ? device.asked : [];

  return (
    <>
      <div className="chat-header remote-header">
        <Codicon name="device-desktop" />
        <span className="remote-where">{chat.device}</span>
        <span className="dim">· {basename(chat.folder)} ·</span>
        <span className="chat-header-title">{chat.chatId ? chat.title : t("New session", "新会话")}</span>
        <span className={`chip ${online ? "running" : "muted"}`} title={online ? t("Following it live", "正在实时跟随") : t("Reconnecting to the device…", "正在重新连接该设备…")}>
          {online ? t("live", "实时") : t("offline", "离线")}
        </span>
        <span className="spacer" />
        <button className="action" title={t("Close", "关闭")} aria-label={t("Close this device's session", "关闭这台设备的会话")} onClick={onClose}><Codicon name="close" /></button>
      </div>
      {error && <div className="info small tone-error">{error}</div>}
      <Transcript key={`${chat.address}/${chat.chatId}`} tasks={tasks} onOpenAttachment={() => {}} readOnly
        empty={<div className="view-empty">
          {chat.chatId ? t("No tasks in this session yet.", "此会话还没有任务。")
            : t(`A new session in ${basename(chat.folder)} on ${chat.device}. Describe a task below; it runs there, with that device's models and settings.`,
              `${chat.device} 上 ${basename(chat.folder)} 的新会话。在下面描述任务；任务在那台设备上运行，使用它的模型和设置。`)}
        </div>} />
      {asked.map((a) => (
        <div key={a.id} className={`remote-ask ${a.kind}`}>
          <div className="small">
            <Codicon name={a.kind === "approval" ? "shield" : "question"} />{" "}
            {a.kind === "approval" ? t(`${chat.device} asks to run a command that ${a.reason}:`, `${chat.device} 请求运行一条命令。需要确认的原因：${a.reason}`)
              : t(`${chat.device} asks:`, `${chat.device} 提问：`)}
          </div>
          {a.kind === "approval" ? <pre className="command">{a.text}</pre> : <div className="remote-question">{a.text}</div>}
          <div className="row-actions">
            {a.kind === "approval" ? (
              <>
                <button className="danger" disabled={busy} onClick={() => act("answer", { chat_id: chat.chatId, kind: "approval", id: a.id, allow: false })}>{t("Deny", "拒绝")}</button>
                <button className="primary" disabled={busy} onClick={() => act("answer", { chat_id: chat.chatId, kind: "approval", id: a.id, allow: true })}>{t("Allow", "允许")}</button>
              </>
            ) : (a.options ?? []).map((o) => (
              <button key={o} disabled={busy} onClick={() => act("answer", { chat_id: chat.chatId, kind: "question", id: a.id, text: o })}>{o}</button>
            ))}
          </div>
        </div>
      ))}
      <div className="composer remote-composer">
        <textarea value={text} onChange={(e) => setText(e.target.value)} rows={3} disabled={runningElsewhere}
          placeholder={runningElsewhere ? t(`${chat.device} is running a task in another chat; wait for it, or stop it there.`, `${chat.device} 正在另一个会话里运行任务；等它结束，或在那边停止它。`)
            : runningHere ? t(`Message the running task on ${chat.device} (it reads this before its next step); Enter sends`, `给 ${chat.device} 上运行中的任务留言（它在下一步之前阅读）；Enter 发送`)
            : asked.some((a) => a.kind === "question") ? t("Or type your own answer above…", "或者输入你自己的回答…")
            : t(`Describe a task to run on ${chat.device} (Enter to run, Shift+Enter for a new line)`, `描述要在 ${chat.device} 上运行的任务（Enter 运行，Shift+Enter 换行）`)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              const open = asked.find((a) => a.kind === "question");
              if (open && text.trim()) {
                void act("answer", { chat_id: chat.chatId, kind: "question", id: open.id, text: text.trim() }).then((r) => r && setText(""));
              } else void send();
            }
          }} />
        <div className="remote-actions">
          <span className="dim small">{t(`Runs on ${chat.device} with its own models and settings.`, `在 ${chat.device} 上运行，使用它自己的模型和设置。`)}</span>
          <span className="spacer" />
          {runningHere && (
            <button className="danger" disabled={busy} onClick={() => act("stop", { chat_id: chat.chatId })}>
              <Codicon name="debug-stop" /> {t("Stop", "停止")}
            </button>
          )}
          <button className="primary" disabled={busy || runningElsewhere || !text.trim()} onClick={() => void send()}>
            {runningHere ? t("Send", "发送") : t("Run", "运行")}
          </button>
        </div>
      </div>
    </>
  );
}
