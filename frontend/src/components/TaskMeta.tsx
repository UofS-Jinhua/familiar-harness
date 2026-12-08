import type { AgentEvent } from "../api";
import { useText } from "../language";

// The session's running (or last) task in one quiet line under its header: which model, how many steps, and,
// when it writes chapters, how far it is. Speed, first token, context and cost are in the title bar's monitor
// capsule (MonitorView.tsx), which reads the same usage events.

/** The newest usage event of a task, or null when it has not run a step yet. */
export function lastUsage(events: AgentEvent[]): AgentEvent | null {
  for (let i = events.length - 1; i >= 0; i--) if (events[i].type === "usage") return events[i];
  return null;
}

export function TaskMeta({ usage, live }: { usage: AgentEvent; live: boolean }) {
  const t = useText();
  return (
    <div className={`task-meta small dim ${live ? "live" : ""}`}>
      {usage.model && <span className="task-meta-model" title={usage.model}>{usage.model}</span>}
      <span>{t(`step ${usage.step}`, `第 ${usage.step} 步`)}</span>
      {usage.chapters && <span>{t(`chapters ${usage.chapters.written}/${usage.chapters.total}`, `章节 ${usage.chapters.written}/${usage.chapters.total}`)}</span>}
    </div>
  );
}
