// The task a chat is running now, folded from the server's event stream (this device's, or another's).
import type { AgentEvent } from "./api";

export interface Live {
  chatId: string;
  taskId: string | null;
  task: string;
  running: boolean;
  events: AgentEvent[];
  /** Unix seconds, for the timer: the server says when a task started, so a reloaded page agrees. */
  started: number;
  finished: number | null;
}

/** Fold a batch of server events into the live task (the one running, or the one that just ran). */
export function liveReducer(state: Live | null, batch: AgentEvent[]): Live | null {
  let live = state;
  let events = live ? live.events.slice() : [];
  for (const e of batch) {
    if (e.type === "hello") {
      if (e.state?.busy) {
        live = { chatId: e.state.chat_id, taskId: e.state.task_id ?? null, task: e.state.task ?? "", running: true,
                 events: [], started: e.state.started ?? Date.now() / 1000, finished: null };
        events = [...(e.backlog ?? [])];
      }
      continue;
    }
    if (e.type === "task_started") {
      live = { chatId: e.chat_id, taskId: null, task: e.task, running: true, events: [],
               started: e.started ?? Date.now() / 1000, finished: null };
      events = [e];
      continue;
    }
    if (!live || e.chat_id !== live.chatId) continue;
    if (e.type === "task_record") live = { ...live, taskId: e.task_id };
    if (e.type === "task_finished") live = { ...live, running: false, finished: Date.now() / 1000 };
    events.push(e);
  }
  return live ? { ...live, events } : live;
}
