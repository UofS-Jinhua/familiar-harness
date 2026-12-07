import { createContext, useContext, useEffect, useRef, useState } from "react";
import { api, type AgentEvent, type TaskRecord } from "../api";
import { Transcript, type TaskView } from "./Transcript";
import { useText } from "../language";

// A sub-agent's run (a Task, or a reader in research mode) as a session of its own, like Claude Code's
// sub-agent view: its steps, thinking, tool calls and answers, which the caller never sees. Finished runs
// come from the store; a running one streams as `subtask_event`s, which the server sends to the page but
// never stores with the caller's task.

/** What the page has seen of one sub-agent's run as it happened. */
export interface SubStream {
  events: AgentEvent[];
  /** The page saw it start, so `events` is all of it; otherwise it joined in the middle (a reload). */
  complete: boolean;
  finished: boolean;
}

export type SubStreams = Map<string, SubStream>;

export const SubStreamsContext = createContext<SubStreams>(new Map());

/** Open a sub-agent's run in the editor area, by its task id and headline (the cards in the chat use it). */
export const OpenSubSessionContext = createContext<((id: string, headline: string) => void) | null>(null);

/** Collect the sub-agent events of a batch from the event stream; the same map when there are none. */
export function subStreamsReducer(state: SubStreams, batch: AgentEvent[]): SubStreams {
  let next: SubStreams | null = null;
  const edit = () => (next ??= new Map(state));
  for (const e of batch) {
    if (e.type === "subtask_start" && e.task_id) {
      edit().set(e.task_id, { events: [], complete: true, finished: false });
    } else if (e.type === "subtask_event" && e.subtask_id) {
      const map = edit();
      const stream = map.get(e.subtask_id) ?? { events: [], complete: false, finished: false };
      map.set(e.subtask_id, { ...stream, events: [...stream.events, e.event] });
    } else if (e.type === "subtask_finish" && e.task_id && (next ?? state).has(e.task_id)) {
      const map = edit(); // its start may be in this same batch
      map.set(e.task_id, { ...map.get(e.task_id)!, finished: true });
    }
  }
  return next ?? state;
}

export function SubSessionBody({ chatId, subtaskId, headline, reload }: {
  chatId: string;
  subtaskId: string;
  headline: string;
  reload: number;
}) {
  const stream = useContext(SubStreamsContext).get(subtaskId);
  const t = useText();
  const [stored, setStored] = useState<{ task: TaskRecord; events: AgentEvent[] } | null>(null);
  const [error, setError] = useState("");
  // How much of the stream the stored events already cover (for a run the page joined in the middle).
  const covered = useRef(0);
  const finished = stream?.finished ?? false;

  useEffect(() => {
    let cancelled = false;
    const at = stream?.events.length ?? 0;
    api.subtask(chatId, subtaskId).then((found) => {
      if (cancelled) return;
      covered.current = at;
      setStored(found);
      setError("");
    }).catch((e) => !cancelled && setError(String(e.message ?? e)));
    return () => {
      cancelled = true;
    };
  }, [chatId, subtaskId, reload, finished]); // eslint-disable-line react-hooks/exhaustive-deps

  if (error && !stream) return <div className="editor-message error">{error}</div>;
  if (!stored && !stream?.complete) return <div className="editor-message">{t("Loading…", "正在加载…")}</div>;
  const events = stream?.complete ? stream.events
    : [...(stored?.events ?? []), ...(stream ? stream.events.slice(covered.current) : [])];
  const live = stream ? !stream.finished : false;
  const view: TaskView = {
    id: subtaskId,
    task: stored?.task.task ?? headline,
    events,
    live,
    started: stored?.task.created,
    finished: stored?.task.finished ?? null,
  };
  return (
    <div className="sub-session">
      <Transcript tasks={[view]} empty={null} onOpenAttachment={() => undefined} />
    </div>
  );
}
