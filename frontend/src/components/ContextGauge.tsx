import type { AgentEvent } from "../api";
import { CONTEXT_PARTS, kilo, partColor, partsOf } from "../contextParts";
import { useLanguage, useText } from "../language";

// What a local model costs you, at a glance: how full the window is, where the
// handoff will happen, and how fast this step ran. A long context is not just a
// limit -- every later step prefills more and answers slower -- so the numbers
// stay visible instead of scrolling away with the step they came from. The bar
// is split by what fills it (system prompt, tool results, ...) when the step says.

/** The newest usage event of a task, or null when it has not run a step yet. */
export function lastUsage(events: AgentEvent[]): AgentEvent | null {
  for (let i = events.length - 1; i >= 0; i--) if (events[i].type === "usage") return events[i];
  return null;
}

export function ContextGauge({ usage, live }: { usage: AgentEvent; live: boolean }) {
  const t = useText();
  const zh = useLanguage() === "zh-Hans";
  const limit = usage.context_limit || 1;
  const used = usage.context_tokens || 0;
  const handoff = usage.handoff_at || 0;
  const share = Math.min(1, used / limit);
  const tone = handoff && used >= handoff ? "hot" : handoff && used >= handoff * 0.85 ? "warm" : "";
  const parts = partsOf(usage);

  return (
    <div className={`gauge ${live ? "live" : ""} ${parts ? "parted" : ""}`}>
      <div className="gauge-bar" title={t(`${used.toLocaleString()} of ${limit.toLocaleString()} tokens`, `${used.toLocaleString()} / ${limit.toLocaleString()} tokens`)}>
        {parts ? (
          <div className="gauge-parts" style={{ width: `${share * 100}%` }}>
            {CONTEXT_PARTS.map((p, i) => parts[p.id] ? (
              <span key={p.id} style={{ flexGrow: parts[p.id], background: partColor(i) }}
                title={`${zh ? p.zh : p.en}: ${parts[p.id]!.toLocaleString()} tokens (${Math.round((parts[p.id]! / limit) * 100)}%)`} />
            ) : null)}
            {(usage.completion_tokens ?? 0) > 0 && (
              <span className="gauge-reply" style={{ flexGrow: usage.completion_tokens }}
                title={t(`This reply: ${usage.completion_tokens.toLocaleString()} tokens`, `本步回复：${usage.completion_tokens.toLocaleString()} tokens`)} />
            )}
          </div>
        ) : <div className={`gauge-fill ${tone}`} style={{ width: `${share * 100}%` }} />}
        {handoff > 0 && handoff < limit && (
          <div className="gauge-mark" style={{ left: `${(handoff / limit) * 100}%` }}
            title={t(`a fresh session takes over at ${handoff.toLocaleString()} tokens`, `到 ${handoff.toLocaleString()} tokens 时由新会话接手`)} />
        )}
      </div>
      <div className="gauge-text small dim">
        <span className={tone === "hot" ? "warn-text" : ""}>
          {t("context", "上下文")} {kilo(used)}/{kilo(limit)}
        </span>
        {handoff > 0 && <span> · {t(`hands off at ${kilo(handoff)}`, `到 ${kilo(handoff)} 时交接`)}</span>}
        <span> · {t(`step ${usage.step}`, `第 ${usage.step} 步`)}</span>
        {usage.chapters && <span> · {t(`chapters ${usage.chapters.written}/${usage.chapters.total}`, `章节 ${usage.chapters.written}/${usage.chapters.total}`)}</span>}
        {usage.ttft != null && <span> · {t(`first token ${usage.ttft.toFixed(1)}s`, `首个 token ${usage.ttft.toFixed(1)} 秒`)}</span>}
        {usage.tokens_per_second ? <span> · {Math.round(usage.tokens_per_second)} tok/s</span> : null}
        {usage.total_tokens ? <span> · {t(`${kilo(usage.total_tokens)} tokens this task`, `本任务 ${kilo(usage.total_tokens)} tokens`)}</span> : null}
        {usage.total_cost ? <span> · ${usage.total_cost.toFixed(3)}</span> : null}
        {usage.model && <span> · {usage.model}</span>}
      </div>
    </div>
  );
}
