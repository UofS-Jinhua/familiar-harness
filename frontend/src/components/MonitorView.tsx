import { useLanguage, useText } from "../language";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { api, type AgentEvent, type ModelMonitor, type MonitorView as MonitorData, type UsageBucket, type UsagePeriod } from "../api";
import { CONTEXT_PARTS, kilo, partColor, partsOf, type Parts } from "../contextParts";
import { pollWhileVisible } from "../poll";
import { ViewSection } from "./ActivityBar";
import { Codicon } from "./Codicon";
import { useDismiss } from "./Menu";
import { basename } from "./ProjectMenu";

const REFRESH_MS = 10_000;
/** Steps the per-step chart shows at most (the latest ones). */
const STEPS_SHOWN = 60;

function rate(n: number | null | undefined, unit = "tok/s"): string {
  return n == null ? "–" : `${n >= 100 ? Math.round(n).toLocaleString() : n.toFixed(1)} ${unit}`;
}

function percent(n: number | null | undefined): string {
  return n == null ? "–" : `${Math.round(n * 100)}%`;
}

function money(n: number): string {
  return n === 0 ? "$0" : n < 0.01 ? `$${n.toFixed(4)}` : `$${n.toFixed(2)}`;
}

/** The running (or last) task's numbers, folded from its usage events the same way the server folds a project's. */
function taskNumbers(usage: AgentEvent[]): ModelMonitor | null {
  if (!usage.length) return null;
  let gen = 0, genSeconds = 0, fresh = 0, prefillSeconds = 0, prompt = 0, cached = 0, drafts = 0, accepted = 0, cost = 0;
  let ttft = 0, ttftSteps = 0;
  let estimated = false;
  for (const e of usage) {
    if (e.tokens_per_second && e.completion_tokens) {
      gen += e.completion_tokens;
      genSeconds += e.completion_tokens / e.tokens_per_second;
    }
    if (e.prefill_tokens_per_second) {
      const n = e.prompt_tokens - Math.min(e.cached_tokens ?? 0, e.prompt_tokens);
      fresh += n;
      prefillSeconds += n / e.prefill_tokens_per_second;
    }
    if (e.cache_known ?? !e.local) {
      prompt += e.prompt_tokens;
      cached += Math.min(e.cached_tokens ?? 0, e.prompt_tokens);
      estimated ||= !!e.cache_estimated;
    }
    if (e.ttft != null) {
      ttft += e.ttft;
      ttftSteps++;
    }
    drafts += e.draft_tokens ?? 0;
    accepted += e.draft_accepted ?? 0;
    cost += e.cost ?? 0;
  }
  const last = usage[usage.length - 1];
  return {
    model: last.model ?? "", local: !!last.local, steps: usage.length,
    prompt_tokens: usage.reduce((n, e) => n + (e.prompt_tokens ?? 0), 0),
    completion_tokens: usage.reduce((n, e) => n + (e.completion_tokens ?? 0), 0),
    tokens_per_second: genSeconds ? gen / genSeconds : null,
    prefill_tokens_per_second: prefillSeconds ? fresh / prefillSeconds : null,
    first_token_seconds: ttftSteps ? ttft / ttftSteps : null, cache_hit: prompt ? cached / prompt : null, cache_estimated: estimated,
    draft_tokens: drafts, draft_acceptance: drafts ? accepted / drafts : null, cost,
  };
}

function Metric({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="metric" title={hint}>
      <span className="metric-value">{value}</span>
      <span className="metric-label">{label}</span>
    </div>
  );
}

/** A tile of the live row: a label, the number, and what it compares with. */
function Tile({ label, value, unit, sub, icon, tone = "", hint }: {
  label: string; value: string; unit?: string; sub?: string; icon: string; tone?: string; hint?: string;
}) {
  return (
    <div className={`mon-tile ${tone}`} title={hint}>
      <div className="mon-tile-head"><span className="mon-badge"><Codicon name={icon} /></span><span>{label}</span></div>
      <div className="mon-tile-value">{value}{unit && value !== "–" && <small>{unit}</small>}</div>
      {sub && <div className="mon-tile-sub">{sub}</div>}
    </div>
  );
}

/** One model's numbers: speed, prefill, cache, drafts (only where the server reports them), cost (cloud only). */
function ModelCard({ m }: { m: ModelMonitor }) {
  const t = useText();
  return (
    <div className="monitor-model">
      <div className="monitor-model-head">
        <Codicon name={m.local ? "vm" : "cloud"} />
        <span className="monitor-model-name" title={m.model}>{m.model}</span>
        <span className="dim small">{t(`${m.steps} steps`, `${m.steps} 步`)}</span>
      </div>
      <div className="metrics">
        <Metric label={t("generation", "生成速度")} value={rate(m.tokens_per_second)}
          hint={t("Output tokens per second after the first token, weighted by tokens over all steps", "首个 token 之后每秒输出的 token 数，按 token 数加权")} />
        {m.prefill_tokens_per_second != null && <Metric label={t("prefill", "预填充")} value={rate(m.prefill_tokens_per_second)}
          hint={t("Uncached prompt tokens processed per second", "每秒处理的未命中缓存的提示 token")} />}
        {m.cache_hit != null && <Metric label={m.cache_estimated ? t("cache hit ≈", "缓存命中 ≈") : t("cache hit", "缓存命中")} value={percent(m.cache_hit)}
          hint={m.cache_estimated
            ? t("LM Studio does not report it: this assumes it kept the previous request of each session, so it is an upper bound", "LM Studio 不报告缓存：这里假设它保留了每个会话的上一次请求，是上限估计")
            : t("Share of prompt tokens the server took from its cache, as it reported", "服务器报告的、从缓存读取的提示 token 占比")} />}
        {m.draft_tokens > 0 && (
          <Metric label={t("draft accepted", "草稿接受率")} value={percent(m.draft_acceptance)}
            hint={`Speculative decoding: ${m.draft_tokens.toLocaleString()} tokens drafted`} />
        )}
        {m.first_token_seconds != null && <Metric label={t("first token", "首 token")} value={`${m.first_token_seconds.toFixed(1)} s`} />}
        <Metric label={t("in / out", "输入／输出")} value={`${kilo(m.prompt_tokens)} / ${kilo(m.completion_tokens)}`} />
        {!m.local && <Metric label={t("cost", "费用")} value={money(m.cost)} hint={t("DeepSeek is charged at half outside its peak hours", "DeepSeek 非高峰时段半价")} />}
      </div>
    </div>
  );
}

/** A chart's hover note: shown beside the hovered column, inside the chart's box. */
function HoverNote({ at, children }: { at: number; children: ReactNode }) {
  return <div className={`mon-hover ${at > 0.6 ? "left" : ""}`} style={{ left: `${at * 100}%` }}>{children}</div>;
}

/** How full the window is now, split by what fills it, with the parts listed under the bar. */
function ContextWindow({ usage }: { usage: AgentEvent }) {
  const t = useText();
  const zh = useLanguage() === "zh-Hans";
  const limit = usage.context_limit || 0;
  const used = usage.context_tokens || 0;
  const handoff = usage.handoff_at || 0;
  const parts = partsOf(usage);
  const reply = parts ? usage.completion_tokens ?? 0 : 0;
  const tone = contextTone(usage);
  const share = limit ? used / limit : 0;
  const present = CONTEXT_PARTS.map((p, i) => ({ ...p, color: partColor(i), n: parts?.[p.id] ?? 0 })).filter((p) => p.n > 0);
  const whole = Math.max(used, 1);
  return (
    <div className="mon-card">
      <div className="mon-card-head">
        <span><Codicon name="layers" /> {t("Context window", "上下文窗口")}</span>
        <Codicon name="info" className="mon-info" title={t("Each part is estimated from its text and scaled so the parts add up to what the server counted.",
          "各部分按文本估算，再按服务器统计的总数缩放，加起来等于服务器的数。")} />
      </div>
      <div className="mon-big">
        <strong>{kilo(used)}</strong><span className="dim">/ {limit ? kilo(limit) : "?"}</span>
        {limit > 0 && <span className={`mon-pct ${tone}`}>{share < 0.01 && used ? "<1" : Math.round(share * 100)}%</span>}
        {handoff > 0 && <span className="mon-big-note dim">{t(`hands off at ${kilo(handoff)}`, `${kilo(handoff)} 时交接`)}</span>}
      </div>
      {limit > 0 && (
        <div className="mon-fill" title={t(`${used.toLocaleString()} of ${limit.toLocaleString()} tokens`, `${used.toLocaleString()} / ${limit.toLocaleString()} tokens`)}>
          <span className={tone} style={{ width: `${Math.min(1, share) * 100}%` }} />
          {handoff > 0 && handoff < limit && <i style={{ left: `${(handoff / limit) * 100}%` }}
            title={t(`A fresh session takes over at ${handoff.toLocaleString()}`, `到 ${handoff.toLocaleString()} 时交接给新会话`)} />}
        </div>
      )}
      {parts ? (
        <>
          <div className="mon-stack" role="img" aria-label={t("What the context holds", "上下文构成")}>
            {present.map((p) => (
              <span key={p.id} style={{ flexGrow: p.n, background: p.color }}
                title={`${zh ? p.zh : p.en}: ${p.n.toLocaleString()} (${Math.round((p.n / whole) * 100)}%)`} />
            ))}
            {reply > 0 && <span className="mon-stack-reply" style={{ flexGrow: reply }}
              title={t(`This reply: ${reply.toLocaleString()}`, `本步回复：${reply.toLocaleString()}`)} />}
          </div>
          <dl className="mon-legend">
            {present.map((p) => (
              <div key={p.id} title={zh ? p.hintZh : p.hint}>
                <dt><i style={{ background: p.color }} />{zh ? p.zh : p.en}</dt>
                <dd>{kilo(p.n)}<span className="dim">{Math.round((p.n / whole) * 100)}%</span></dd>
              </div>
            ))}
            {reply > 0 && (
              <div title={t("What the model wrote in this step; the next request reads it back", "模型这一步写出的内容，下一次请求会读回去")}>
                <dt><i className="reply" />{t("This reply", "本步回复")}</dt>
                <dd>{kilo(reply)}<span className="dim">{Math.round((reply / whole) * 100)}%</span></dd>
              </div>
            )}
          </dl>
        </>
      ) : (
        <div className="mon-foot dim small">{t("This step did not record what its prompt held (steps from before this version).", "这一步没有记录提示词构成（旧版本的步骤）。")}</div>
      )}
    </div>
  );
}

/** The context of each step of the task, stacked by part: where the window went, step by step. */
function StepChart({ usage }: { usage: AgentEvent[] }) {
  const t = useText();
  const zh = useLanguage() === "zh-Hans";
  const [hover, setHover] = useState<number | null>(null);
  const steps = usage.slice(-STEPS_SHOWN);
  if (steps.length < 2) return null;
  // Scaled to the steps, not to the handoff threshold: a 1M window's threshold would flatten every column.
  const most = Math.max(...steps.map((e) => e.context_tokens || 0), 1);
  const last = steps[steps.length - 1].handoff_at || 0;
  const top = last && last <= most * 1.3 ? Math.max(most, last) * 1.05 : most * 1.05;
  const handoff = last && last <= top ? last : 0;
  const shown = hover == null ? null : steps[hover];
  const shownParts: Parts | null = shown ? partsOf(shown) : null;
  return (
    <div className="mon-card">
      <div className="mon-card-head">
        <span><Codicon name="graph" /> {t("Context per step", "每步上下文")}</span>
        <span className="dim small">{usage.length > STEPS_SHOWN ? t(`last ${STEPS_SHOWN} of ${usage.length}`, `最近 ${STEPS_SHOWN} / ${usage.length} 步`) : t(`${usage.length} steps`, `${usage.length} 步`)}</span>
      </div>
      <div className="mon-chart" onMouseLeave={() => setHover(null)}>
        <span className="mon-axis-top">{kilo(most)}</span>
        {handoff > 0 && <i className="mon-threshold" style={{ bottom: `${(handoff / top) * 100}%` }} title={t("handoff threshold", "交接阈值")} />}
        <div className="mon-columns">
          {steps.map((e, i) => {
            const parts = partsOf(e);
            const total = e.context_tokens || 0;
            return (
              <div key={i} className={`mon-col ${hover === i ? "on" : ""}`} onMouseEnter={() => setHover(i)}>
                <div className="mon-col-bar" style={{ height: `${(total / top) * 100}%` }}>
                  {parts ? CONTEXT_PARTS.map((p, j) => parts[p.id] ? (
                    <span key={p.id} style={{ flexGrow: parts[p.id], background: partColor(j) }} />
                  ) : null) : <span style={{ flexGrow: 1, background: "var(--series-1)" }} />}
                  {parts && (e.completion_tokens ?? 0) > 0 && <span className="reply" style={{ flexGrow: e.completion_tokens }} />}
                </div>
              </div>
            );
          })}
        </div>
        {shown && (
          <HoverNote at={(hover! + 0.5) / steps.length}>
            <strong>{t(`Step ${shown.step}`, `第 ${shown.step} 步`)}{shown.role && shown.role !== "main" ? ` · ${shown.role}` : ""} · {kilo(shown.context_tokens || 0)}</strong>
            {shownParts && CONTEXT_PARTS.map((p, j) => shownParts[p.id] ? (
              <div key={p.id}><i style={{ background: partColor(j) }} />{zh ? p.zh : p.en}<b>{kilo(shownParts[p.id]!)}</b></div>
            ) : null)}
            <div><i className="reply" />{t("reply", "回复")}<b>{kilo(shown.completion_tokens || 0)}</b></div>
            {shown.ttft != null && <div className="dim">{t("first token", "首 token")} {shown.ttft.toFixed(1)}s{shown.tokens_per_second ? ` · ${Math.round(shown.tokens_per_second)} tok/s` : ""}</div>}
          </HoverNote>
        )}
      </div>
      <div className="mon-axis-x dim small">
        <span>{t(`call ${usage.length - steps.length + 1}`, `第 ${usage.length - steps.length + 1} 次`)}</span><span>{t(`call ${usage.length}`, `第 ${usage.length} 次`)}</span>
      </div>
    </div>
  );
}

function LiveTab({ usage, running }: { usage: AgentEvent[]; running: boolean }) {
  const t = useText();
  const numbers = useMemo(() => taskNumbers(usage), [usage]);
  const last = usage[usage.length - 1];
  if (!numbers || !last) {
    return <div className="view-empty small">{t("The open session has no steps yet. Run a task and its numbers show up here, step by step.", "当前会话还没有步骤。运行任务后，这里会逐步显示它的数据。")}</div>;
  }
  const cost = usage.reduce((n, e) => n + (e.cost ?? 0), 0);
  const tokens = last.total_tokens || usage.reduce((n, e) => n + (e.prompt_tokens ?? 0) + (e.completion_tokens ?? 0), 0);
  return (
    <>
      <div className="mon-status small">
        <span className={`mon-dot ${running ? "on" : ""}`} />{running ? t("Running task", "运行中的任务") : t("Last task", "上一个任务")}
        <span className="dim"> · {last.model}</span>
      </div>
      <div className="mon-tiles">
        <Tile label={t("Output speed", "输出速度")} icon="dashboard" tone="good"
          value={last.tokens_per_second ? String(Math.round(last.tokens_per_second)) : "–"} unit="tok/s" sub={t(`average ${rate(numbers.tokens_per_second)}`, `平均 ${rate(numbers.tokens_per_second)}`)} />
        <Tile label={t("First token", "首字延迟")} icon="watch"
          value={last.ttft != null ? `${last.ttft.toFixed(1)}s` : "–"} sub={numbers.first_token_seconds != null ? t(`average ${numbers.first_token_seconds.toFixed(1)}s`, `平均 ${numbers.first_token_seconds.toFixed(1)}s`) : undefined} />
        <Tile label={t("Cache hit", "缓存命中")} icon="database" value={percent(numbers.cache_hit)}
          sub={numbers.cache_estimated ? t("estimated", "估计值") : numbers.prefill_tokens_per_second != null ? t(`prefill ${rate(numbers.prefill_tokens_per_second)}`, `预填充 ${rate(numbers.prefill_tokens_per_second)}`) : undefined} />
        <Tile label={numbers.local ? t("Tokens", "Tokens") : t("Cost", "本次费用")} icon={numbers.local ? "symbol-numeric" : "credit-card"}
          value={numbers.local ? kilo(tokens) : money(cost)} sub={t(`${usage.length} steps`, `${usage.length} 步`)} />
      </div>
      <ContextWindow usage={last} />
      <StepChart usage={usage} />
    </>
  );
}

const PERIODS: [UsagePeriod, string, string][] = [["today", "Today", "今天"], ["7d", "7 days", "7天"], ["30d", "30 days", "30天"], ["all", "All", "全部"]];
const FLOWS = [
  { id: "fresh", en: "New input", zh: "新输入", color: "var(--series-2)", hint: "Prompt tokens the server read fresh", hintZh: "服务器重新读取（未命中缓存）的提示 token" },
  { id: "cached", en: "Cache read", zh: "缓存读取", color: "var(--series-1)", hint: "Prompt tokens served from the server's cache, as it reported (a local server that does not report it counts all its input as new)",
    hintZh: "服务器报告的、从缓存读取的提示 token（不报告缓存的本地服务器，输入全部计为新输入）" },
  { id: "output", en: "Output", zh: "输出", color: "var(--series-3)", hint: "Tokens the model wrote, thinking included", hintZh: "模型写出的 token，含思考" },
] as const;

function bucketLabel(start: number, hourly: boolean, language: string): string {
  const d = new Date(start * 1000);
  return hourly ? d.toLocaleTimeString(language, { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString(language, { month: "numeric", day: "numeric" });
}

/** Tokens per hour (today) or per day, stacked: new input, cache read, output. */
function TrendChart({ series, hourly }: { series: UsageBucket[]; hourly: boolean }) {
  const t = useText();
  const language = useLanguage();
  const zh = language === "zh-Hans";
  const [hover, setHover] = useState<number | null>(null);
  if (!series.length) return null;
  const sum = (b: UsageBucket) => b.fresh + b.cached + b.output;
  const top = Math.max(...series.map(sum), 1);
  const peak = series.reduce((best, b) => (sum(b) > sum(best) ? b : best), series[0]);
  const shown = hover == null ? null : series[hover];
  const middle = series[Math.floor((series.length - 1) / 2)];
  return (
    <div className="mon-card">
      <div className="mon-card-head">
        <span><Codicon name="graph-line" /> {t("Usage trend", "用量趋势")}</span>
        <span className="dim small">{hourly ? t("per hour", "按小时") : t("per day", "按天")}{sum(peak) ? ` · ${t("peak", "峰值")} ${kilo(sum(peak))}` : ""}</span>
      </div>
      <div className="mon-chart" onMouseLeave={() => setHover(null)}>
        <span className="mon-axis-top">{kilo(top)}</span>
        <div className="mon-columns">
          {series.map((b, i) => (
            <div key={b.start} className={`mon-col ${hover === i ? "on" : ""}`} onMouseEnter={() => setHover(i)}>
              <div className="mon-col-bar" style={{ height: `${(sum(b) / top) * 100}%` }}>
                {FLOWS.map((f) => b[f.id] ? <span key={f.id} style={{ flexGrow: b[f.id], background: f.color }} /> : null)}
              </div>
            </div>
          ))}
        </div>
        {shown && (
          <HoverNote at={(hover! + 0.5) / series.length}>
            <strong>{bucketLabel(shown.start, hourly, language)} · {kilo(sum(shown))}</strong>
            {FLOWS.map((f) => <div key={f.id}><i style={{ background: f.color }} />{zh ? f.zh : f.en}<b>{kilo(shown[f.id])}</b></div>)}
            <div className="dim">{t(`${shown.steps} steps`, `${shown.steps} 步`)}{shown.cost ? ` · ${money(shown.cost)}` : ""}</div>
          </HoverNote>
        )}
      </div>
      <div className="mon-axis-x dim small">
        <span>{bucketLabel(series[0].start, hourly, language)}</span>
        {series.length > 4 && <span>{bucketLabel(middle.start, hourly, language)}</span>}
        <span>{bucketLabel(series[series.length - 1].start, hourly, language)}</span>
      </div>
      <div className="mon-key small">
        {FLOWS.map((f) => <span key={f.id}><i style={{ background: f.color }} />{zh ? f.zh : f.en}</span>)}
      </div>
    </div>
  );
}

/** Each model's share of the tokens in the range, with its speed and cache numbers. */
function ModelRanking({ models }: { models: ModelMonitor[] }) {
  const t = useText();
  const total = models.reduce((n, m) => n + m.prompt_tokens + m.completion_tokens, 0) || 1;
  const ranked = [...models].sort((a, b) => (b.prompt_tokens + b.completion_tokens) - (a.prompt_tokens + a.completion_tokens));
  return (
    <div className="mon-card">
      <div className="mon-card-head"><span><Codicon name="list-ordered" /> {t("Models", "模型排行")}</span><span className="dim small">{models.length}</span></div>
      {ranked.map((m) => {
        const tokens = m.prompt_tokens + m.completion_tokens;
        return (
          <div key={m.model} className="mon-rank">
            <div className="mon-rank-head">
              <Codicon name={m.local ? "vm" : "cloud"} />
              <span className="mon-rank-name" title={m.model}>{m.model}</span>
              <span className="mon-pill">{Math.round((tokens / total) * 100)}%</span>
            </div>
            <div className="mon-share"><span style={{ width: `${(tokens / total) * 100}%` }} /></div>
            <div className="mon-rank-sub small">
              <strong className="mon-num">{kilo(tokens)}</strong>{!m.local && <strong className="mon-num"> · {money(m.cost)}</strong>}
            </div>
            <div className="mon-rank-sub dim small">
              {t("in", "输入")} {kilo(m.prompt_tokens)} · {t("out", "输出")} {kilo(m.completion_tokens)} · {t(`${m.steps} steps`, `${m.steps} 步`)}
              {m.tokens_per_second != null && <> · {rate(m.tokens_per_second)}</>}
              {m.first_token_seconds != null && <> · {t("first token", "首 token")} {m.first_token_seconds.toFixed(1)}s</>}
              {m.cache_hit != null && <> · {t("cache", "缓存")} {percent(m.cache_hit)}{m.cache_estimated ? "≈" : ""}</>}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function StatsTab({ data, period, onPeriod, everything, onEverything, workDir }: {
  data: MonitorData | null; period: UsagePeriod; onPeriod: (p: UsagePeriod) => void;
  everything: boolean; onEverything: (on: boolean) => void; workDir: string;
}) {
  const t = useText();
  const zh = useLanguage() === "zh-Hans";
  const usage = data?.usage;
  const totals = usage?.totals;
  const input = totals ? totals.fresh + totals.cached : 0;
  const flows = totals ? { fresh: totals.fresh, cached: totals.cached, output: totals.output } : null;
  return (
    <>
      <div className="mon-filters">
        <div className="mon-seg" role="radiogroup" aria-label={t("Range", "时间范围")}>
          {PERIODS.map(([id, en, zhName]) => (
            <button key={id} role="radio" aria-checked={period === id} className={period === id ? "on" : ""} onClick={() => onPeriod(id)}>{zh ? zhName : en}</button>
          ))}
        </div>
        <button className="mon-scope" onClick={() => onEverything(!everything)}
          title={everything ? t("Show this project only", "只看当前项目") : t("Show every project", "查看全部项目")}>
          <Codicon name={everything ? "globe" : "folder"} /> {everything ? t("All projects", "全部项目") : workDir ? basename(workDir) : t("No project", "无项目")}
        </button>
      </div>
      {!totals ? <div className="view-empty small">{t("Loading…", "正在加载…")}</div> : totals.steps === 0 ? (
        <div className="view-empty small">{t("No steps in this range.", "这段时间没有步骤记录。")}</div>
      ) : (
        <>
          <div className="mon-card">
            <div className="mon-totals">
              <div><span className="mon-label">{t("Total tokens", "总 Token")}</span><strong>{kilo(totals.tokens)}</strong><span className="dim small">{t(`${totals.steps} steps`, `${totals.steps} 次调用`)}</span></div>
              <div><span className="mon-label">{t("Cloud cost", "云端费用")}</span><strong className="accent">{money(totals.cost)}</strong></div>
              <div><span className="mon-label">{t("Cache hit", "缓存命中率")}</span><strong className="good">{input ? percent(totals.cached / input) : "–"}</strong>
                <span className="dim small">{t(`${kilo(totals.cached)} read`, `命中 ${kilo(totals.cached)}`)}</span></div>
            </div>
            <div className="mon-flows">
              {FLOWS.map((f) => (
                <div key={f.id} title={zh ? f.hintZh : f.hint}>
                  <span className="mon-label"><i style={{ background: f.color }} />{zh ? f.zh : f.en}</span>
                  <strong>{kilo(flows![f.id])}</strong>
                  <span className="dim small">{Math.round((flows![f.id] / Math.max(totals.tokens, 1)) * 100)}%
                    {f.id === "output" && totals.reasoning ? t(` · thinking ${kilo(totals.reasoning)}`, ` · 思考 ${kilo(totals.reasoning)}`) : ""}</span>
                </div>
              ))}
            </div>
            <div className="mon-stack thin">
              {FLOWS.map((f) => flows![f.id] ? <span key={f.id} style={{ width: `${(flows![f.id] / Math.max(totals.tokens, 1)) * 100}%`, background: f.color }} /> : null)}
            </div>
          </div>
          <TrendChart series={usage!.series} hourly={usage!.bucket === "hour"} />
          {usage!.models.length > 0 && <ModelRanking models={usage!.models} />}
        </>
      )}
      {data && (
        <div className="mon-card">
          <div className="mon-card-head"><span><Codicon name="credit-card" /> {t("Cloud spending", "云端支出")}</span></div>
          <div className="metrics">
            <Metric label={t("this project", "当前项目")} value={money(data.spend.project)} />
            <Metric label={t("today", "今天")} value={money(data.spend.today)} hint={t("Every project, since midnight", "所有项目，从零点起")} />
            <Metric label={t("30 days", "最近 30 天")} value={money(data.spend.last_30_days)} />
            <Metric label={t("all time", "全部")} value={money(data.spend.all)} />
          </div>
          <div className="mon-foot dim small">{t("From the models' prices in Settings → Models; DeepSeek's off-peak half price is applied per request.", "按「设置 → 模型」中的价格计算。DeepSeek 的非高峰价格按每次请求计算。")}</div>
        </div>
      )}
    </>
  );
}

/** How close the window is to its handoff: "hot" past it, "warm" at 85%, else "". */
function contextTone(usage: AgentEvent): string {
  const used = usage.context_tokens || 0;
  const handoff = usage.handoff_at || 0;
  return handoff && used >= handoff ? "hot" : handoff && used >= handoff * 0.85 ? "warm" : "";
}

/** A small ring filled to *share* (0–1), for the capsule's context slot. */
function Ring({ share, tone }: { share: number; tone: string }) {
  const r = 5.5;
  const around = 2 * Math.PI * r;
  return (
    <svg className={`mon-ring ${tone}`} width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
      <circle cx="7" cy="7" r={r} className="mon-ring-track" />
      <circle cx="7" cy="7" r={r} className="mon-ring-fill" strokeDasharray={`${Math.min(1, share) * around} ${around}`} transform="rotate(-90 7 7)" />
    </svg>
  );
}

/**
 * The monitor's capsule at the right of the title bar: the open session's running (or last) task at a glance —
 * output speed, first token, how full the context window is, and its cost (cloud) or tokens (local). Hovering
 * says it in words; clicking opens the panel under it (Live and Usage). Nothing is polled while it is closed.
 */
export function MonitorCapsule({ workDir, events, running, refreshKey, open, onOpen }: {
  workDir: string;
  /** The events of the open session's running or last task. */
  events: AgentEvent[] | null;
  running: boolean;
  refreshKey: number;
  open: boolean;
  onOpen: (open: boolean) => void;
}) {
  const t = useText();
  const box = useRef<HTMLDivElement>(null);
  const close = useCallback(() => onOpen(false), [onOpen]);
  useDismiss(box, open, close);
  const usage = useMemo(() => (events ?? []).filter((e) => e.type === "usage"), [events]);
  const last = usage[usage.length - 1];
  const numbers = useMemo(() => taskNumbers(usage), [usage]);
  const share = last?.context_limit ? (last.context_tokens || 0) / last.context_limit : null;
  const cost = numbers && !numbers.local ? numbers.cost : null;
  const tokens = last ? last.total_tokens || usage.reduce((n, e) => n + (e.prompt_tokens ?? 0) + (e.completion_tokens ?? 0), 0) : 0;
  const summary = !last ? t("Monitor: speed, first token, context and cost of the open session's tasks, and usage over time", "监控：当前会话任务的速度、首字延迟、上下文和费用，以及一段时间的用量")
    : [
      `${running ? t("Running task", "运行中的任务") : t("Last task", "上一个任务")} · ${last.model}`,
      `${t("Output speed", "输出速度")}: ${rate(last.tokens_per_second)}${numbers?.tokens_per_second != null ? t(` (average ${rate(numbers.tokens_per_second)})`, `（平均 ${rate(numbers.tokens_per_second)}）`) : ""}`,
      last.ttft != null ? `${t("First token", "首字延迟")}: ${last.ttft.toFixed(1)}s` : "",
      share != null ? `${t("Context", "上下文")}: ${kilo(last.context_tokens || 0)} / ${kilo(last.context_limit!)} (${Math.round(share * 100)}%)` : "",
      numbers?.cache_hit != null ? `${t("Cache hit", "缓存命中")}: ${percent(numbers.cache_hit)}${numbers.cache_estimated ? "≈" : ""}` : "",
      cost != null ? `${t("Cost", "费用")}: ${money(cost)}` : `Tokens: ${kilo(tokens)}`,
      t(`${usage.length} steps · click for details`, `${usage.length} 步 · 点击查看详情`),
    ].filter(Boolean).join("\n");
  return (
    <div className="mon-capsule-box" ref={box}>
      <button className={`mon-capsule ${open ? "open" : ""}`} title={open ? undefined : summary} aria-expanded={open}
        aria-label={t("Monitor", "监控")} onClick={() => onOpen(!open)}>
        {running ? <span className="mon-dot on" /> : <Codicon name="pulse" />}
        {last ? (
          <>
            <span className="mon-slot speed"><strong>{last.tokens_per_second ? Math.round(last.tokens_per_second) : "–"}</strong><small>tok/s</small></span>
            {last.ttft != null && <span className="mon-slot ttft"><Codicon name="watch" /><strong>{last.ttft.toFixed(1)}</strong><small>s</small></span>}
            {share != null && <span className="mon-slot context"><Ring share={share} tone={contextTone(last)} /><strong>{share < 0.01 && last.context_tokens ? "<1" : Math.round(share * 100)}</strong><small>%</small></span>}
            <span className="mon-slot cost">{cost != null ? <strong>{money(cost)}</strong> : <><strong>{kilo(tokens)}</strong><small>tok</small></>}</span>
          </>
        ) : <span className="mon-slot label">{t("Monitor", "监控")}</span>}
      </button>
      {open && (
        <div className="mon-popover" role="dialog" aria-label={t("Monitor", "监控")}>
          <MonitorPanel workDir={workDir} events={events} running={running} refreshKey={refreshKey} onClose={close} />
        </div>
      )}
    </div>
  );
}

/**
 * The monitor's panel, in two tabs. Live: the running (or last) task of this window: speed, first token,
 * cache, cost, what fills its context window, and the context of each step. Usage: tokens and cost over a
 * range (today, 7 or 30 days, all), for this project or every one: totals, a trend, and the models ranked.
 * Refreshed when shown, every 10 seconds, and when a task ends.
 */
export function MonitorPanel({ workDir, events, running, refreshKey, onClose }: {
  workDir: string;
  /** The events of the open session's running or last task. */
  events: AgentEvent[] | null;
  running: boolean;
  refreshKey: number;
  onClose: () => void;
}) {
  const t = useText();
  const [tab, setTab] = useState<"live" | "usage">("live");
  const [data, setData] = useState<MonitorData | null>(null);
  const [error, setError] = useState("");
  const [everything, setEverything] = useState(false);
  const [period, setPeriod] = useState<UsagePeriod>("7d");
  const usage = useMemo(() => (events ?? []).filter((e) => e.type === "usage"), [events]);
  // The Live tab shows the session's own steps when it has any, and then nothing /api/monitor returns: no need
  // to ask (it reads every usage event in the database). Switching to Usage asks at once.
  const unseen = tab === "live" && usage.length > 0;
  useEffect(() => {
    if (unseen) return;
    const load = () => api.monitor(workDir, period, everything ? "all" : "project").then((d) => { setData(d); setError(""); })
      .catch((e) => setError(String(e.message ?? e)));
    load();
    return pollWhileVisible(load, REFRESH_MS);
  }, [workDir, refreshKey, period, everything, unseen]);
  return (
    <div className="mon-panel">
      <div className="mon-panel-head">
        <div className="mon-tabs" role="tablist">
          <button role="tab" aria-selected={tab === "live"} className={tab === "live" ? "on" : ""} onClick={() => setTab("live")}>
            <Codicon name="pulse" /> {t("Live", "实时监控")}
          </button>
          <button role="tab" aria-selected={tab === "usage"} className={tab === "usage" ? "on" : ""} onClick={() => setTab("usage")}>
            <Codicon name="graph" /> {t("Usage", "用量统计")}
          </button>
        </div>
        <button className="action" title={t("Close", "关闭")} aria-label={t("Close", "关闭")} onClick={onClose}><Codicon name="close" /></button>
      </div>
      {error && <div className="view-empty error"><Codicon name="error" /> {error}</div>}
      <div className="mon-body">
        {tab === "live" ? <LiveTab usage={usage} running={running} />
          : <StatsTab data={data} period={period} onPeriod={setPeriod} everything={everything} onEverything={setEverything} workDir={workDir} />}
      </div>
      {tab === "live" && usage.length === 0 && data && data.models.length > 0 && (
        <ViewSection title={workDir ? basename(workDir) : t("No project", "无项目")}>
          {data.models.map((m) => <ModelCard key={m.model} m={m} />)}
        </ViewSection>
      )}
    </div>
  );
}
