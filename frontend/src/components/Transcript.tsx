import { useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { api, type AgentEvent, type AttachmentInfo, type CitationReport, type MemoryItem, type RememberedMemory, type TaskWorkPlace } from "../api";
import { useLanguage, useText, type UiLanguage } from "../language";
import { Markdown } from "../Markdown";
import { buildTimeline, latestPlan, taskAttachments, type AutoMode, type Item, type MemoryProposalItem, type StepItem } from "../timeline";
import { AttachmentList } from "./Attachments";
import { lastUsage, TaskMeta } from "./TaskMeta";
import { Codicon } from "./Codicon";
import { CopyButton } from "./CopyButton";
import { Icon } from "./Icon";
import { Switch } from "./GeneralSettings";
import { PinnedPlan } from "./PlanView";
import { OpenSubSessionContext } from "./SubSession";
import { hasProducts, ToolCard, ToolProducts } from "./ToolCard";

type OpenAttachment = (a: AttachmentInfo) => void;
/** useText()'s result: the English or the Chinese wording, by the interface language. */
type Words = (english: string, chinese: string) => string;

function CitationDetails({ report, t }: { report: CitationReport; t: Words }) {
  const groups = [
    [t("Citation problems", "引用问题"), report.problems],
    [t("Cited pages nobody read", "未读过的引用页"), report.unread_pages],
    [t("Cited web pages this task did not read", "本次任务未读过的引用网页"), report.web_unread],
    [t("Numbers not found on the cited page (a number in a figure cannot be found; check it)",
      "未在所引页找到的数字（图表里的数字找不到，请自己核对）"), report.numbers_unmatched ?? []],
    [t("Sentences the cited page does not support (checked by a reviewer)",
      "所引页不支持的句子（审查者核对）"), report.review?.unsupported ?? []],
  ] as const;
  return <>
    {(report.web_read > 0 || report.web_unread.length > 0) && (
      <div className="dim small finish-checks">
        {t(`Web pages read: ${report.web_read}; cited in the answer: ${report.web_cited}`,
          `读过的网页 ${report.web_read} 个，答案引用其中 ${report.web_cited} 个`)}
      </div>
    )}
    {groups.map(([label, entries]) => entries.length > 0 && (
      <div key={label} className="info tone-warn finish-checks citation-findings">
        <div>{label}</div>
        <ul>{entries.slice(0, 10).map((entry, i) => <li key={i}>{entry}</li>)}</ul>
      </div>
    ))}
  </>;
}

export interface TaskView {
  id: string;
  task: string;
  events: AgentEvent[];
  live: boolean;
  /** Unix seconds; the clock the user sees, not the agent's own elapsed time. */
  started?: number;
  finished?: number | null;
  continues?: string;
  cost?: number;
}

function workPlaceText(place: TaskWorkPlace, t: Words): string {
  const { kind, where, commits } = place;
  if (kind === "branch") return t(`Working on branch ${where} · changes are committed to it`, `在分支 ${where} 上工作 · 有改动时提交到这个分支`);
  if (commits === "none") return t("Working directly in the folder · nothing is committed this time", "在文件夹里直接工作 · 本次不自动提交");
  // On a detached HEAD, where holds the absolute folder path, which cannot be a branch name.
  if (/^(?:[\\/]|[a-z]:)/i.test(where)) return t(`Working directly in the folder ${where} · changes are committed here`, `在文件夹 ${where} 中直接工作 · 有改动时在此提交`);
  return t(`Working directly on the current branch ${where} · changes are committed to it`, `在当前分支 ${where} 上直接工作 · 有改动时提交到这个分支`);
}

function dollars(cost: number): string {
  return `$${cost.toFixed(cost < 0.01 ? 4 : 2)}`;
}

function clock(seconds: number, language: UiLanguage): string {
  return new Date(seconds * 1000).toLocaleTimeString(language, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

export function duration(seconds: number): string {
  const whole = Math.max(0, Math.round(seconds));
  const [h, m, s] = [Math.floor(whole / 3600), Math.floor(whole / 60) % 60, whole % 60];
  return h ? `${h}h ${String(m).padStart(2, "0")}m ${String(s).padStart(2, "0")}s` : m ? `${m}m ${String(s).padStart(2, "0")}s` : `${s}s`;
}

/** When the task started, when it ended, and how long it took — ticking while it runs. */
function TaskTimer({ started, finished, live }: { started?: number; finished?: number | null; live: boolean }) {
  const t = useText();
  const language = useLanguage();
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!live) return;
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, [live]);
  if (!started) return null;
  const end = finished ?? (live ? now : null);
  return (
    <div className="task-time dim small" title={t(`Started ${new Date(started * 1000).toLocaleString(language)}`, `开始于 ${new Date(started * 1000).toLocaleString(language)}`)}>
      <Icon name="clock" size={12} />
      {clock(started, language)}
      {end !== null && <> → {live ? t("running", "运行中") : clock(end, language)} · <strong>{duration(end - started)}</strong></>}
    </div>
  );
}

function kilo(n: number): string {
  return n >= 1000 ? `${(n / 1000).toFixed(1)}K` : String(n);
}

/** The end of a stream of thinking, from a line start: what the model is on now, while it thinks. */
function tail(text: string, chars = 320): string {
  const trimmed = text.trimEnd();
  if (trimmed.length <= chars) return trimmed;
  const cut = trimmed.slice(-chars);
  const line = cut.indexOf("\n");
  return line >= 0 && line < chars / 2 ? cut.slice(line + 1) : `…${cut.slice(cut.indexOf(" ") + 1)}`;
}

/**
 * The model's thinking: one line saying how much, opened on request. While it thinks, the last few lines
 * show under it, so a long think is visibly going somewhere instead of a static "thinking…".
 */
/** The tooltip of the Auto chip: who chose the mode, how long it took, and what the folder held. */
function autoTitle(auto: AutoMode, mode: string, t: Words): string {
  const how = auto.by === "model"
    ? t(`${auto.model} chose ${mode} in ${auto.elapsed.toFixed(1)} s, before the task started`, `任务开始前，${auto.model} 用 ${auto.elapsed.toFixed(1)} 秒选了 ${mode}`)
    : t(`No answer from the model, so the folder decided: ${mode}`, `模型没有回答，按文件夹的内容定为 ${mode}`);
  return t(`Auto mode: ${how}. ${auto.detail}`, `自动模式：${how}。${auto.detail}`);
}

/** A mode's name as the interface shows it. */
function modeName(mode: string, t: Words): string {
  return mode === "research" ? t("Research", "研究") : mode === "write" ? t("Write", "写作") : mode === "chat" ? t("Chat", "聊天")
    : mode === "ask" ? t("Ask", "提问") : t("Code", "代码");
}

function Thinking({ text, live, tokens }: { text: string; live: boolean; tokens?: number }) {
  const [open, setOpen] = useState(false);
  const t = useText();
  if (!text) return null;
  const size = tokens ? `${tokens.toLocaleString()} tokens` : t(`${text.length.toLocaleString()} characters`, `${text.length.toLocaleString()} 字符`);
  return (
    <div className={`thinking ${live ? "live" : ""}`}>
      <button className="thinking-head" onClick={() => setOpen(!open)} aria-expanded={open}>
        <span className={`chev ${open ? "open" : ""}`}><Icon name="chevron" size={11} /></span>
        <Codicon name="lightbulb" />
        {live ? <span>{t("Thinking…", "思考中…")} <span className="dim">{t(`${text.length.toLocaleString()} characters so far`, `已有 ${text.length.toLocaleString()} 字符`)}</span></span>
          : <span>{t("Thought", "思考")} <span className="dim">· {size}</span></span>}
      </button>
      {live && !open && <div className="thinking-tail">{tail(text)}</div>}
      {open && (
        <div className="copyable">
          <pre className="thinking-body">{text}</pre>
          <CopyButton text={text} className="floating" />
        </div>
      )}
    </div>
  );
}

/** A step's numbers in one line: how full the context is, and how fast this step was read and written. */
function stepMeta(usage: AgentEvent, t: Words): { line: string; detail: string } {
  const parts = [t(`${kilo(usage.context_tokens)}/${kilo(usage.context_limit)} context`, `上下文 ${kilo(usage.context_tokens)}/${kilo(usage.context_limit)}`)];
  if (usage.chapters) parts.push(t(`chapters ${usage.chapters.written}/${usage.chapters.total}`, `章节 ${usage.chapters.written}/${usage.chapters.total}`));
  if (usage.ttft != null) parts.push(t(`first token ${usage.ttft.toFixed(1)}s`, `首个 token ${usage.ttft.toFixed(1)} 秒`));
  if (usage.tokens_per_second) parts.push(`${Math.round(usage.tokens_per_second)} tok/s`);
  if (usage.cost > 0) parts.push(`$${usage.cost.toFixed(4)}`);
  const cached = usage.cached_tokens
    ? t(`${usage.cached_tokens.toLocaleString()} cached${usage.cache_estimated ? " (estimated)" : ""}`, `缓存 ${usage.cached_tokens.toLocaleString()}${usage.cache_estimated ? "（估算）" : ""}`)
    : usage.cache_known === false ? t("cache not reported", "未报告缓存") : t("none cached", "无缓存");
  const detail = [
    t(`prompt ${usage.prompt_tokens?.toLocaleString() ?? "?"} tokens, ${cached}`, `输入 ${usage.prompt_tokens?.toLocaleString() ?? "?"} tokens，${cached}`),
    t(`output ${usage.completion_tokens?.toLocaleString() ?? "?"} tokens${usage.reasoning_tokens ? ` (${usage.reasoning_tokens.toLocaleString()} thinking)` : ""}`,
      `输出 ${usage.completion_tokens?.toLocaleString() ?? "?"} tokens${usage.reasoning_tokens ? `（其中思考 ${usage.reasoning_tokens.toLocaleString()}）` : ""}`),
    usage.prefill_tokens_per_second ? t(`prefill ${Math.round(usage.prefill_tokens_per_second)} tok/s`, `读入 ${Math.round(usage.prefill_tokens_per_second)} tok/s`) : "",
    usage.draft_tokens ? t(`drafts accepted ${usage.draft_accepted}/${usage.draft_tokens}`, `草稿采纳 ${usage.draft_accepted}/${usage.draft_tokens}`) : "",
    usage.model ? t(`model ${usage.model}`, `模型 ${usage.model}`) : "",
  ].filter(Boolean).join("\n");
  return { line: parts.join(" · "), detail };
}

function Step({ item, live }: { item: StepItem; live: boolean }) {
  const t = useText();
  const usage = item.usage;
  const meta = usage ? stepMeta(usage, t) : null;
  const thinking = live && !item.text && item.tools.length === 0;
  return (
    <div className={`step ${live ? "live" : ""}`}>
      <div className="step-head">
        <span className="step-dot" aria-hidden="true" />
        <span className="step-label">{item.step ? t(`Step ${item.step}`, `第 ${item.step} 步`) : t("Step", "步骤")}</span>
        {meta ? <span className="step-meta" title={meta.detail}>{meta.line}</span>
          : live ? <span className="step-meta">{t("working…", "进行中…")}</span> : null}
      </div>
      <div className="step-body">
        <Thinking text={item.reasoning} live={thinking} tokens={usage?.reasoning_tokens} />
        {item.text.trim() && (
          <div className="copyable">
            <Markdown text={item.text} className="assistant-text" />
            <CopyButton text={item.text} className="floating bottom" title={t("Copy this reply (Markdown)", "复制这段回复（Markdown）")} />
          </div>
        )}
        {item.tools.length > 0 && (
          <div className="step-tools">{item.tools.map((tool) => <ToolCard key={tool.id} tool={tool} />)}</div>
        )}
      </div>
    </div>
  );
}

function Entry({ item, live, onOpen, chatId, taskId, conversational, chainSummary }: {
  item: Item; live: boolean; onOpen: OpenAttachment; chatId?: string; taskId?: string; conversational?: boolean;
  chainSummary?: ReactNode;
}) {
  const t = useText();
  switch (item.kind) {
    case "step":
      return <Step item={item} live={live} />;
    case "tainted":
      return <div className="info tone-warn"><Codicon name="warning" /><span>{t(
        "Web content read: commands that send data or read credentials now need your approval.",
        "读过网页内容：之后向外发数据或读凭据的命令要你批准。",
      )}</span></div>;
    case "instructions": {
      const files = item.files.map((file) => {
        const tokens = file.tokens.toLocaleString();
        return t(`${file.path} (${tokens} tokens${file.truncated ? ", truncated" : ""})`,
          `${file.path}（${tokens} token${file.truncated ? "，已截断" : ""}）`);
      }).join(t(", ", "、"));
      return <div className="info tone-muted"><span>{item.at === "task_start"
        ? t(`Project rules: ${files}`, `项目规则：${files}`)
        : t(`Loaded project rules: ${files}`, `已加载规则：${files}`)}</span></div>;
    }
    case "info":
      return (
        <div className={`info tone-${item.tone}`}>
          {item.tone === "warn" && <Codicon name="warning" />}
          {item.tone === "branch" && <Codicon name="git-branch" />}
          {item.tone === "commit" && <Codicon name="git-commit" />}
          <span>{item.text}</span>
        </div>
      );
    case "run":
      return (
        <div className="run-head">
          <span className="run-chip strong" title={item.provider}><Codicon name={item.local ? "vm" : "cloud"} /> {item.model}</span>
          {item.window > 0 && (
            <span className="run-chip" title={item.scale > 1
              ? t(`This window is ${item.scale}x the 100K the model's settings assume, so the budgets grow with it`, `这个窗口是模型设置所假定的 100K 的 ${item.scale} 倍，各项预算随之放大`)
              : t("The context window the agent works with", "助手工作时可用的上下文窗口")}>
              {t(`${kilo(item.window)} window`, `窗口 ${kilo(item.window)}`)}{item.scale > 1 ? ` · ×${item.scale}` : ""}
            </span>
          )}
          {item.maxOutput > 0 && <span className="run-chip" title={t("Output cap per step", "每一步的输出上限")}>{t("output", "输出")} ≤ {kilo(item.maxOutput)}</span>}
          <span className="run-chip" title={item.maxThinking ? t("Thinking bound per step", "每一步的思考上限") : undefined}>
            {t("effort", "思考强度")} {item.effort ?? (item.thinking ? t("on", "开") : t("off", "关"))}
            {item.thinking && item.maxThinking ? t(` · ≤ ${kilo(item.maxThinking)} thinking tokens`, ` · 思考 ≤ ${kilo(item.maxThinking)} tokens`) : ""}
          </span>
          {item.vision && <span className="run-chip">{t("sees images", "能看图片")}</span>}
          {item.auto ? (
            <span className="run-chip strong" title={autoTitle(item.auto, modeName(item.mode, t), t)}>
              <Codicon name={item.mode === "research" ? "book" : item.mode === "write" ? "edit" : "code"} /> {t("Auto", "自动")} · {modeName(item.mode, t)}
            </span>
          ) : item.mode && item.mode !== "code" && <span className="run-chip">{modeName(item.mode, t)}</span>}
        </div>
      );
    case "handoff":
      return (
        <details className="handoff" open={!item.done}>
          <summary>
            {t("Handoff notes", "交接笔记")} {item.source === "digest" ? t("(automatic record)", "（程序自动记录）") : ""}
            {item.truncated ? t(" (cut off by the output limit)", "（被输出上限截断）") : ""}{item.retried ? t(" (asked twice)", "（问了两次）") : ""}
            {item.planSteps ? t(` · the notes updated ${item.planSteps} step${item.planSteps === 1 ? "" : "s"} of the plan`, ` · 笔记更新了计划的 ${item.planSteps} 个步骤`) : ""}
            {item.done ? "" : t(" — writing…", " — 正在写…")}
          </summary>
          <div className="copyable">
            <Markdown text={item.notes} />
            <CopyButton text={item.notes} className="floating bottom" />
          </div>
          {item.facts && (
            <div className="handoff-facts">
              <div className="dim small">{t("Recorded by the program, and given to the next session with the notes:", "以下由程序记录，随笔记一起交给下一个会话：")}</div>
              {item.facts.files.length > 0 && (
                <ul>
                  {item.facts.files.map((f) => (
                    <li key={f.path}><code>{f.path}</code> {f.created ? t("created", "新建") : t("modified", "修改")}
                      {f.step ? t(`, step ${f.step}`, `，第 ${f.step} 步`) : t(", in the earlier run", "，在之前的运行中")}</li>
                  ))}
                </ul>
              )}
              {item.facts.checks.length > 0 && (
                <ul>
                  {item.facts.checks.map((c) => (
                    <li key={c.command}><code>{c.command}</code>{" "}
                      {c.passed === null ? t("outcome unknown", "结果未知") : c.passed
                        ? (c.stale ? t("passed, but files changed since", "通过，但之后文件又改过") : t("passed after the last change", "最后一次改动之后通过"))
                        : t(`failed (exit code ${c.exit_code})`, `失败（退出码 ${c.exit_code}）`)}</li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </details>
      );
    case "continuation":
      return <div className="continuation">{t(`session ${item.session} · fresh context, continuing from the notes`, `第 ${item.session} 个会话 · 全新上下文，按笔记继续`)}</div>;
    case "chapter-session":
      return <div className="continuation">{t(`chapter ${item.chapter}/${item.total} complete · session ${item.session} · fresh chapter package`, `第 ${item.chapter}/${item.total} 章完成 · 第 ${item.session} 个会话 · 新的续写包`)}</div>;
    case "chapter-review":
      return <div className="info tone-warn">{t(`review ch${item.chapter}: ${item.facts} fact${item.facts === 1 ? "" : "s"}, ${item.prose} prose`, `第 ${item.chapter} 章审查：${item.facts} 处事实，${item.prose} 处文风`)}</div>;
    case "citation-review":
      return <div className={`info tone-${item.unsupported ? "warn" : "branch"}`}>
        {t(`Citation review · ${item.model} · ${item.checked} checked, ${item.unsupported} unsupported, ${item.unclear} unclear, ${item.skipped} skipped`,
          `引用抽查 · ${item.model} · 核对 ${item.checked} 句，${item.unsupported} 句不支持，${item.unclear} 句不确定，跳过 ${item.skipped} 句`)}
        {item.cost > 0 && ` · $${item.cost.toFixed(4)}`}
      </div>;
    case "steer":
      return (
        <div className="user-message">
          {item.text && <UserBubble text={item.text} kind="steer" />}
          <AttachmentList attachments={item.attachments} onOpen={onOpen} />
        </div>
      );
    case "switch":
      return (
        <div className="info tone-switch">
          <Icon name="swap" size={13} />{" "}
          {item.by === "user" ? t("you moved the task", "你把任务") : item.by === "fallback" ? t("fell back", "已回退，") : t("the agent switched", "助手把任务")}
          {t(` from ${item.previous} to `, `从 ${item.previous} 换到 `)}
            <strong>{item.model}</strong> ({item.local ? t("local", "本地") : t("cloud", "云端")}{item.vision ? t(", sees images", "，能看图片") : ""}{item.effort ? t(`, effort ${item.effort}`, `，思考强度 ${item.effort}`) : ""})
          {item.reason && <span> — {item.reason}</span>}
        </div>
      );
    case "approval":
      return (
        <div className="info tone-warn">
          {item.allowed === undefined ? t("approval requested", "请求批准") : item.allowed ? t("approval granted", "已批准") : t("approval denied", "已拒绝")}: <code>{item.command}</code>
        </div>
      );
    case "question":
      return (
        <div className="asked">
          <div className="asked-q"><Icon name="chat" size={14} /> {item.question}</div>
          {item.answer !== undefined && (
            <div className="asked-a">{item.answer || t("(no answer; the agent carried on)", "（没有回答，助手继续做了）")}</div>
          )}
        </div>
      );
    case "subtask":
      return <SubtaskCard item={item} />;
    case "review":
      if (item.skipped) return <div className="info tone-warn">⚖ {t("Not reviewed", "未审查")}: {item.skipped}</div>;
      return item.clean ? (
        <div className="info tone-ok">
          ⚖ {item.model} {item.round > 1 ? t("checked the fix and found no problems left", "检查了修复，没有发现遗留问题") : t("reviewed the change and found no problems", "审查了这次更改，没有发现问题")}
        </div>
      ) : (
        <details className="handoff review" open>
          <summary>⚖ {item.model} {item.fixAgain ? t("found something the fix broke — fixing it once more (not reviewed again)", "发现修复引入了新问题，再修一次（不再审查）")
            : item.round > 1 ? t("still found problems after the fix", "修复之后仍发现问题") : t("found problems — fixing them", "发现了问题，正在修复")}</summary>
          <div className="copyable">
            <Markdown text={item.findings} />
            <CopyButton text={item.findings} className="floating bottom" />
          </div>
        </details>
      );
    case "finish": {
      // The model's word (success) and the program's (verdict) are shown apart: "done" with failing or
      // missing checks is not drawn as plain done.
      const warning = item.verdict === "failing" || item.verdict === "citation problems";
      const question = item.verdict === "unverified" || item.verdict === "uncited";
      const doubt = item.success && (warning || question);
      const citations = item.citations && <CitationDetails report={item.citations} t={t} />;
      const memory = item.remember.length > 0 && chatId && taskId
        ? <MemoryProposal chatId={chatId} taskId={taskId} facts={item.remember} /> : null;
      if (conversational && item.success && !doubt) {
        return <>
          {item.summary?.trim() && <AssistantBubble text={item.summary} />}
          {citations}
          {chainSummary}
          {memory}
        </>;
      }
      const title = !item.success ? t(`Not completed (${item.reason})`, `未完成（${item.reason}）`)
        // Says what the program proved, no more: a requirement no check covered is not in it. Found in review:
        // a cloud restaurant run was "verified" while logging out and in again did not work.
        : item.verdict === "verified" ? t("Answer · recorded checks pass", "回答 · 已记录的检查均通过")
        : item.verdict === "failing" ? t("Answer · checks failing", "回答 · 检查未通过")
        : item.verdict === "cited" ? t("Answer · citations checked", "回答 · 引用已核对")
        : item.verdict === "citation problems" ? t("Answer · citation problems", "回答 · 引用有问题")
        : item.verdict === "uncited" ? t("Answer · no citations", "回答 · 没有引用")
        : item.verdict === "unverified" ? t("Answer · not verified", "回答 · 未验证") : t("Answer", "回答");
      return (
        <div className={`finish ${!item.success ? "failed" : doubt ? "doubt" : "ok"}`}>
          <div className="finish-head">
            <strong className="finish-title"
              title={item.verdict === "verified" ? t("Every check run passed after the last change to a file. What no check covered is not proven", "最后一次改动文件之后，跑过的每项检查都通过了；没有检查覆盖的要求不在其中")
                : item.verdict === "failing" ? t("The model reported success, but a check failed the last time it ran", "模型报告成功，但有检查在最后一次运行时失败")
                : item.verdict === "unverified" ? t("The model reported success; no check confirms the files as they are now", "模型报告成功，但没有检查能证实文件现在的状态")
                : undefined}>
              <Codicon name={!item.success ? "error" : warning ? "warning" : question ? "question" : "pass-filled"} />
              {title}
            </strong>
            <span className="dim small">
              {t(`${item.steps} steps`, `${item.steps} 步`)}{item.sessions > 1 ? t(` · ${item.sessions} sessions`, ` · ${item.sessions} 个会话`) : ""} · {kilo(item.tokens)} tokens
              {item.cost > 0 ? ` · $${item.cost.toFixed(2)}` : ""} · {Math.round(item.elapsed)}s
              {item.summary && <CopyButton text={item.summary} title={t("Copy the answer (Markdown)", "复制回答（Markdown）")} />}
            </span>
          </div>
          <Markdown text={item.summary} />
          {citations}
          {chainSummary}
          {item.failedChecks.length > 0 && (
            <div className="info tone-warn finish-checks">
              {t("Still failing when it finished:", "结束时仍未通过：")} {item.failedChecks.map((c, i) => <code key={i}>{c}</code>)}
            </div>
          )}
          {item.unrepeatableChecks.length > 0 && (
            <div className="info tone-warn finish-checks">
              {t("Page checks that failed but could not be repeated on the files as they are (the page was gone, or a replay met the data its first run left):", "失败过、但没法在现在的文件上重复的页面检查（页面已经打不开，或重放时撞上了上次运行留下的数据）：")} {item.unrepeatableChecks.map((c, i) => <code key={i}>{c}</code>)}
            </div>
          )}
          {item.staleChecks.length > 0 && (
            <div className="info tone-warn finish-checks">
              {t("Not confirmed after the last change:", "最后一次改动后没有再确认：")} {item.staleChecks.map((c, i) => <code key={i}>{c}</code>)}
            </div>
          )}
          {item.planOpen.length > 0 && (
            <div className="info tone-warn finish-checks">
              {t("Plan steps not completed:", "计划中未完成的步骤：")} {item.planOpen.map((s, i) => <span key={i} className="finish-plan-step">{s}</span>)}
            </div>
          )}
          {item.hookFailures.length > 0 && (
            <div className="info tone-warn finish-checks">
              {t("Hooks that failed and checked nothing (fix them in hooks.yaml):", "运行出错、什么都没检查的 hook（请在 hooks.yaml 里修正）：")} {item.hookFailures.map((s, i) => <code key={i}>{s}</code>)}
            </div>
          )}
          {item.escapeHatches.length > 0 && (
            <div className="info tone-warn finish-checks">
              {t("Lines added that silence a check:", "新增的、让检查闭嘴的行：")} {item.escapeHatches.map((s, i) => <code key={i}>{s}</code>)}
            </div>
          )}
          {item.success && item.verdict === "unverified" && item.staleChecks.length === 0 && item.unrepeatableChecks.length === 0 && (
            <div className="info tone-warn finish-checks">{t("No check was run on this change.", "这次更改没有运行任何检查。")}</div>
          )}
          {item.saved && (
            <div className="dim small finish-checks"
              title={t("You stopped the task; its state and checkpoints were written", "你停止了任务；它的状态和检查点已经写好")}>
              <Codicon name="save" /> {t("Stopped and saved", "已停止并保存")}
            </div>
          )}
          {memory}
        </div>
      );
    }
    case "remembered":
      return chatId && taskId ? <Remembered chatId={chatId} taskId={taskId} items={item.items} /> : null;
    case "checks":
      return (
        <details className="handoff checks-rerun">
          <summary>
            ↻ {item.at === "finish"
              ? t(`Ran the author's ${item.count} check${item.count === 1 ? "" : "s"} again before finishing, on the files as they are now`, `结束前，按文件现在的样子重跑了作者的 ${item.count} 项检查`)
              : t(`Ran the author's ${item.count} check${item.count === 1 ? "" : "s"} again for the reviewer`, `为审查重跑了作者的 ${item.count} 项检查`)}:{" "}
            {item.failed ? t(`${item.failed} failed`, `${item.failed} 项失败`) : t("all passed", "全部通过")}
          </summary>
          <pre className="command">{item.output}</pre>
        </details>
      );
    case "error":
      return <div className="info tone-error">{item.text}</div>;
  }
}

/**
 * What the agent proposed to remember for this project. Nothing is kept until the user says so: each fact
 * has a box, and Keep adds the ticked ones to the folder's .familiar/memory.md (later tasks start with it).
 */
function memoryType(kind: MemoryItem["type"], t: Words): string {
  return { preference: t("Preference", "偏好"), user: t("About you", "用户画像"),
    fact: t("Fact", "事实"), pointer: t("Pointer", "位置"), check: t("Check", "检查"),
    verifier: t("Verifier", "验证脚本") }[kind];
}

const memoryKey = (text: string) => text.trim().toLowerCase().split(/\s+/).join(" ");

function memoryAction(item: MemoryItem, t: Words, saved: boolean): string {
  switch (item.action) {
    case "replace": return `${saved ? t("Replaced", "已替换") : t("Replace", "替换")}：${item.replaces} → ${item.text}`;
    case "remove": return `${saved ? t("Removed", "已删除") : t("Remove", "删除")}：${item.replaces}`;
    case "confirm": return `${saved ? t("Confirmed", "已核对") : t("Confirm", "核对")}：${item.text}`;
    default: return item.text;
  }
}

function Remembered({ chatId, taskId, items }: { chatId: string; taskId: string; items: RememberedMemory[] }) {
  const t = useText();
  return <div className="memory-remembered">
    <strong className="small"><Icon name="pen" size={13} /> {t("Saved", "已保存")}</strong>
    {items.map((item, index) => <RememberedItem key={`${index}:${item.text}`} chatId={chatId} taskId={taskId} item={item} />)}
  </div>;
}

function RememberedItem({ chatId, taskId, item }: { chatId: string; taskId: string; item: RememberedMemory }) {
  const [current, setCurrent] = useState<MemoryItem>(item);
  const [present, setPresent] = useState<boolean | null>(null);
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(item.text);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [controls, setControls] = useState({ enabled: false, chat: false });
  const t = useText();
  useEffect(() => {
    api.memory(chatId).then((memory) => {
      const saved = item.scope === "all" ? memory.user_items : memory.items;
      const entry = saved.find((entry) => entry.type === item.type && memoryKey(entry.text) === memoryKey(item.text));
      setPresent(!item.undone && (item.action === "remove" || entry !== undefined));
      if (entry) setCurrent(entry);
      setControls({ enabled: memory.user_memory_enabled, chat: memory.chat });
    }).catch((error: Error) => setError(error.message));
  }, [chatId, item]);
  const change = async (undo: boolean, changes: { scope?: MemoryItem["scope"]; local_only?: boolean } = {}) => {
    setBusy(true);
    setError("");
    try {
      if (undo) {
        await api.undoMemory(chatId, taskId, item.index, current);
        setPresent(false);
      } else {
        const result = await api.editMemory(chatId, taskId, current, text, changes);
        setCurrent(result.item);
        setText(result.item.text);
        setPresent(result.changed);
        setEditing(false);
      }
    } catch (error) {
      setError((error as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return <div className="remembered-item small">
    <div className="dim">{memoryType(current.type, t)} · {current.scope === "all" ? t("All projects", "所有项目") : t("This project", "这个项目")}</div>
    {editing ? <div className="memory-edit">
      <input aria-label={t("Memory text", "记忆内容")} maxLength={300} value={text} onChange={(event) => setText(event.target.value)} />
      <div className="row-actions">
        <button className="primary" disabled={busy || !text.trim()} onClick={() => change(false)}>{t("Save", "保存")}</button>
        <button disabled={busy} onClick={() => { setText(current.text); setEditing(false); }}>{t("Cancel", "取消")}</button>
      </div>
    </div> : <div className="memory-line"><span>{memoryAction({ ...current, action: item.action, replaces: item.replaces }, t, true)}</span>
      {present === true && <div className="row-actions">
        <button disabled={busy} onClick={() => change(true)}>{t("Undo", "撤销")}</button>
        {item.action !== "remove" && <button disabled={busy} onClick={() => setEditing(true)}>{t("Edit", "编辑")}</button>}
      </div>}
      {present === false && <span className="dim">{t("Undone / not in the file", "已撤销 / 不在文件里")}</span>}
    </div>}
    {present === true && item.action !== "remove" && !editing && controls.enabled && <div className="memory-controls">
      <span className="memory-local">{t("Local only", "仅本地")}
        <Switch on={current.local_only === true} onChange={(on) => void change(false, { local_only: on })}
          label={t("Local only", "仅本地")} disabled={busy} />
      </span>
      {current.type === "preference" && !controls.chat && <select value={current.scope} disabled={busy}
        aria-label={t("Memory scope", "记忆范围")} onChange={(event) => void change(false, { scope: event.target.value as MemoryItem["scope"] })}>
        <option value="project">{t("This project", "这个项目")}</option>
        <option value="all">{t("All projects", "所有项目")}</option>
      </select>}
    </div>}
    {error && <div className="info tone-error">{error}</div>}
  </div>;
}

function MemoryProposal({ chatId, taskId, facts }: { chatId: string; taskId: string; facts: MemoryProposalItem[] }) {
  const [saved, setSaved] = useState<string[] | null>(null);
  const [entries, setEntries] = useState<MemoryItem[]>([]);
  const [kept, setKept] = useState<MemoryProposalItem[]>([]);
  const [ticked, setTicked] = useState<boolean[]>(() => facts.map(() => true));
  const [path, setPath] = useState("");
  const [error, setError] = useState("");
  const [hidden, setHidden] = useState(false);
  const t = useText();
  useEffect(() => {
    api.memory(chatId).then((m) => {
      setSaved(m.facts); setPath(m.path);
      if ("items" in m) setEntries([...m.items, ...m.user_items]);
    }).catch((error: Error) => setError(error.message));
  }, [chatId]);
  const isSaved = (fact: MemoryProposalItem) => fact.kept || kept.includes(fact) || (!fact.replaces && saved !== null && saved.some((s) => memoryKey(s) === memoryKey(fact.text)));
  const missing = (fact: MemoryProposalItem) => {
    const original = fact.original;
    return original !== undefined && !entries.some((entry) => entry.scope === original.scope
      && entry.type === original.type && memoryKey(entry.text) === memoryKey(original.text));
  };
  const open = facts.filter((f) => !isSaved(f) && !missing(f));
  if (saved === null || hidden) return null;
  const keep = async () => {
    try {
      const selected = facts.filter((f, i) => ticked[i] && !isSaved(f) && !missing(f));
      const m = await api.keepMemory(chatId, taskId, selected.map(({ legacy, kept, ...item }) => legacy ? item.text : item));
      setKept([...kept, ...selected]);
      setSaved(m.facts);
      if ("items" in m) setEntries([...m.items, ...m.user_items]);
      setPath(m.path);
    } catch (e: any) {
      setError(String(e.message ?? e));
    }
  };
  return (
    <div className="memory-proposal">
      <div className="small"><Icon name="pen" size={13} /> {facts.every(isSaved) ? t("Kept for this project", "已为这个项目记住") : t("Waiting for you to keep", "待你确认")}</div>
      {facts.map((fact, i) => (
        <label key={i} className="small">
          {isSaved(fact)
            ? <span className="dim">✓ </span>
            : missing(fact) ? <span className="dim">{t("Original entry is no longer in the file", "原条目已不在")} · </span>
            : <input type="checkbox" checked={ticked[i]} onChange={(e) => setTicked(ticked.map((t, j) => (j === i ? e.target.checked : t)))} />}
          {" "}{!fact.legacy && <span className="dim">{memoryType(fact.type, t)} · </span>}{memoryAction(fact, t, false)}
          {fact.type === "check" && <div className="memory-check">
            <div className="dim">{t(`Added to .familiar/hooks.yaml; runs on this computer at ${fact.event}`, `加进 .familiar/hooks.yaml，之后在本机的 ${fact.event} 时运行`)}{fact.matcher ? t(` for tools matching ${fact.matcher}`, `（工具名匹配 ${fact.matcher}）`) : ""}</div>
            <pre>{fact.script}</pre>
          </div>}
          {fact.type === "verifier" && <div className="memory-check">
            <div className="dim">{t(`Kept as the skill .familiar/skills/${fact.name}; it passed as `, `存成 skill .familiar/skills/${fact.name}；通过时的命令是 `)}<code>{fact.command}</code></div>
            <details><summary className="dim">{fact.file}</summary><pre>{fact.script}</pre></details>
          </div>}
        </label>
      ))}
      {open.length > 0 && (
        <div className="row-actions">
          <button className="primary" onClick={keep} disabled={!facts.some((f, i) => ticked[i] && !isSaved(f) && !missing(f))}>{t("Keep", "记住")}</button>
          <button onClick={() => setHidden(true)}>{t("Not now", "暂不")}</button>
        </div>
      )}
      {path && facts.some((f) => f.type !== "check" && f.type !== "verifier") && <div className="dim small">{t(`later tasks in this folder start with ${path}; edit it freely`, `此文件夹之后的任务会先读 ${path}，可以随意修改`)}</div>}
      {error && <div className="info small tone-error">{error}</div>}
    </div>
  );
}

/** The user's message, with a copy button beside it on hover. */
function UserBubble({ text, kind }: { text: string; kind: "user" | "steer" }) {
  return (
    <div className="bubble-row">
      <CopyButton text={text} />
      <div className={`bubble ${kind}`}>{text}</div>
    </div>
  );
}

function AssistantBubble({ text, live }: { text: string; live?: boolean }) {
  const t = useText();
  return (
    <div className="bubble-row assistant-row">
      <Markdown text={text} className="bubble assistant" />
      {!live && <CopyButton text={text} title={t("Copy reply (Markdown)", "复制回复（Markdown）")} />}
    </div>
  );
}

function SubtaskCard({ item }: { item: Extract<Item, { kind: "subtask" }> }) {
  const open = useContext(OpenSubSessionContext);
  const t = useText();
  return (
    <details className="subtask">
      <summary>
        <Icon name="branch" size={13} /> {t("sub-agent", "子 agent")}: {item.headline}
        {item.done
          ? <span className="dim small"> · {t(`${item.steps} steps · ${kilo(item.tokens)} tokens of its own context`, `${item.steps} 步 · 自己的上下文用了 ${kilo(item.tokens)} tokens`)}</span>
          : <span className="dim small"> · {t("working…", "进行中…")}</span>}
        {open && (
          <button className="link-button subtask-open" title={t("Its steps, thinking and tool calls, as a session of its own", "把它的步骤、思考和工具调用作为一个单独的会话打开")}
            onClick={(e) => { e.preventDefault(); e.stopPropagation(); open(item.id, item.headline); }}>
            {item.done ? t("Open session", "打开会话") : t("Watch live", "实时查看")}
          </button>
        )}
      </summary>
      {item.instructions && (
        // What it was asked is the other half of the story: the report only makes sense next to it.
        <div className="subtask-brief small dim">{item.instructions}</div>
      )}
      {item.done ? (
        <div className="copyable">
          <Markdown text={item.summary} />
          <CopyButton text={item.summary} className="floating bottom" />
        </div>
      ) : null}
    </details>
  );
}

/** The seconds a running task has taken so far, ticking. */
function useElapsed(started: number | undefined, live: boolean): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!live) return;
    setNow(Date.now() / 1000);
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, [live]);
  return started ? Math.max(0, now - started) : 0;
}

/** What a running task is doing now, in a few words: the folded task's one line while it runs. */
function activity(items: Item[], t: Words): string {
  const last = items[items.length - 1];
  if (last?.kind === "step") {
    const tool = last.tools.find((call) => !call.done);
    if (tool) return t(`Using ${tool.name}…`, `正在调用 ${tool.name}…`);
    if (last.text.trim()) return t("Writing…", "正在回答…");
    if (last.reasoning) return t("Thinking…", "思考中…");
  }
  if (last?.kind === "subtask" && !last.done) return t("A sub-agent is working…", "子 agent 工作中…");
  if (last?.kind === "handoff" && !last.done) return t("Writing handoff notes…", "正在写交接笔记…");
  return t("Working…", "进行中…");
}

/**
 * A task and what came of it. On the Chat page (*compact*) a task is folded to the user's message, what its tools
 * made for the user (pictures, charts, written pieces) and the answer; one line (how many steps, how long) opens
 * the steps, thinking, tool calls and numbers, exactly as a project session shows them. It opens by itself when
 * the task needs looking at: it failed, a rule or a notice spoke, or it waits for an approval or an answer. The
 * choice is kept while the conversation stays open, no longer.
 */
function TaskBlock({ task, onOpen, readOnly, compact, chainSummary }: {
  task: TaskView; onOpen: OpenAttachment; readOnly?: boolean; compact?: boolean; chainSummary?: ReactNode;
}) {
  const items = useMemo(() => buildTimeline(task.events), [task.events]);
  const attachments = useMemo(() => taskAttachments(task.events), [task.events]);
  // No chat id, no actions on it: another device's chat (readOnly) is not this device's to keep memories for.
  const record = task.events.find((e) => e.type === "task_record");
  const chatId = readOnly ? undefined : record?.chat_id as string | undefined;
  const place = record?.work_place as TaskWorkPlace | undefined;
  const lastStepIndex = items.map((i) => i.kind).lastIndexOf("step");
  const t = useText();
  const [chosen, setChosen] = useState<boolean | null>(null); // the user's own choice, once made
  const elapsed = useElapsed(task.started, !!compact && task.live);
  const needsLooking = compact && (taskFailed(task) || task.events.some((e) => e.type === "rule" || e.type === "notice" || e.type === "tainted")
    || items.some((i) => (i.kind === "approval" && i.allowed === undefined) || (i.kind === "question" && i.answer === undefined)));
  const open = !compact || (chosen ?? needsLooking);
  const finish = items.find((i) => i.kind === "finish");
  // A review's fix pass ends with a finish of its own: the chain's total, fix included, goes on the last one.
  const lastFinish = items.filter((i) => i.kind === "finish").at(-1);
  const steps = items.filter((i) => i.kind === "step") as StepItem[];
  const took = task.started && task.finished ? task.finished - task.started : finish?.kind === "finish" ? finish.elapsed : 0;
  const toggle = compact && (
    <button className={`task-steps-toggle ${task.live ? "live" : ""}`} aria-expanded={!!open} onClick={() => setChosen(!open)}
      title={open ? t("Hide the steps", "收起步骤") : t("Show the steps, thinking, tool calls and numbers", "显示步骤、思考、工具调用和用量")}>
      {task.live ? <Codicon name="loading" spin /> : <span className={`chev ${open ? "open" : ""}`}><Icon name="chevron" size={11} /></span>}
      {task.live
        ? <span>{activity(items, t)} <span className="dim">· {duration(elapsed)}</span></span>
        : <span>{t(`${steps.length} step${steps.length === 1 ? "" : "s"}`, `${steps.length} 步`)} · {duration(took)}</span>}
    </button>
  );
  if (!open) {
    const liveText = task.live && !finish ? steps[steps.length - 1]?.text.trim() : "";
    return (
      <section className="task compact">
        <div className="user-message">
          <UserBubble text={task.task} kind="user" />
          <AttachmentList attachments={attachments} onOpen={onOpen} />
        </div>
        {steps.flatMap((step) => step.tools).filter(hasProducts).map((tool) => <ToolProducts key={tool.id} tool={tool} />)}
        {toggle}
        {liveText && <AssistantBubble text={liveText} live />}
        {finish && <Entry item={finish} live={false} onOpen={onOpen} chatId={chatId} taskId={task.id} conversational chainSummary={chainSummary} />}
        {items.filter((item) => item.kind === "remembered").map((item, index) =>
          <Entry key={index} item={item} live={false} onOpen={onOpen} chatId={chatId} taskId={task.id} />)}
      </section>
    );
  }
  return (
    <section className="task">
      <div className="user-message">
        <UserBubble text={task.task} kind="user" />
        <AttachmentList attachments={attachments} onOpen={onOpen} />
        <TaskTimer started={task.started} finished={task.finished} live={task.live} />
      </div>
      {place && <div className="dim small task-work-place">{workPlaceText(place, t)}</div>}
      {toggle}
      {items.map((item, index) => <Entry key={index} item={item} live={task.live && index === lastStepIndex}
        onOpen={onOpen} chatId={chatId} taskId={task.id} conversational={compact} chainSummary={item === lastFinish ? chainSummary : undefined} />)}
      {/* The step in progress says "working…" itself; this is for the moments between steps. */}
      {task.live && !items.some((i) => i.kind === "finish")
        && !(items[items.length - 1]?.kind === "step" && !(items[items.length - 1] as StepItem).usage)
        && <div className="working">{t("working…", "进行中…")}</div>}
    </section>
  );
}

/** How close to the end counts as "at the bottom" (a pixel or two is lost to rounding and zoom). */
const BOTTOM_SLACK = 24;
const SCROLL_UP_KEYS = new Set(["ArrowUp", "PageUp", "Home"]);

/**
 * The chat. While a task runs it follows the new output, but only while the view is at the bottom:
 * scrolling up (wheel, keys, scrollbar) stops following and leaves the view where it was; scrolling back
 * to the bottom, or the "latest" button, follows again.
 */
/** The task ended without "Done": a crash, a model that stopped answering, a stop, the step limit. */
export function taskFailed(task: TaskView): boolean {
  return !task.live && !task.events.some((e) => e.type === "finish" && e.success);
}

/**
 * The task was cut short (the step limit, the session limit, a stop, an error, a crash) rather than ended by
 * the model itself: it can be run again from the notes it left (docs/harness-plan.md H18a).
 */
export function taskContinuable(task: TaskView): boolean {
  if (task.live) return false;
  const finishes = task.events.filter((e) => e.type === "finish");
  const last = finishes[finishes.length - 1];
  return !last || (!last.success && last.reason !== "finished" && last.reason !== "implicit_finish");
}

export function Transcript({ tasks, empty, backdrop, onOpenAttachment, onRetry, onContinue, readOnly, compact, maxCost }: {
  /** The Chat page: each task folded to its message, what it made and its answer (see TaskBlock); no usage line. */
  compact?: boolean;
  /** Run the last task again from what it left; offered when it was cut short. */
  onContinue?: (task: TaskView) => void;
  maxCost?: number;
  /** Another device's chat: shown, but nothing in it acts on this device (no memory cards, no retry). */
  readOnly?: boolean;
  tasks: TaskView[];
  empty: ReactNode;
  /** Shown behind the empty page (the home page's scene), gone with the first task. */
  backdrop?: ReactNode;
  onOpenAttachment: OpenAttachment;
  /** Send the last task's message again; only offered when nothing runs. */
  onRetry?: (task: TaskView) => void;
}) {
  const t = useText();
  const scroller = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const lastTop = useRef(0);
  const [atBottom, setAtBottom] = useState(true);
  const [scrollable, setScrollable] = useState(false);
  const current = tasks[tasks.length - 1];
  const chains = useMemo(() => {
    const totals = new Map<string, { runs: number; cost: number }>();
    for (const task of tasks) {
      const previous = task.continues ? totals.get(task.continues) : undefined;
      totals.set(task.id, { runs: 1 + (previous?.runs ?? 0), cost: (task.cost ?? 0) + (previous?.cost ?? 0) });
    }
    return totals;
  }, [tasks]);
  const spent = current ? chains.get(current.id)?.cost ?? 0 : 0;
  const limit = maxCost ? `$${Number(maxCost.toFixed(2)) === maxCost ? maxCost.toFixed(2) : maxCost}` : t("no limit", "不设额度");
  const usage = current ? lastUsage(current.events) : null;
  const plan = useMemo(() => (current ? latestPlan(current.events) : null), [current?.events]);
  const live = current?.live ?? false;

  const measure = () => {
    const el = scroller.current;
    if (!el) return;
    setScrollable(el.scrollHeight > el.clientHeight + 4);
    setAtBottom(el.scrollHeight - el.scrollTop - el.clientHeight <= BOTTOM_SLACK);
  };
  const toBottom = () => {
    const el = scroller.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
    lastTop.current = el.scrollTop;
  };

  // After every render (new output) and whenever the content changes size (an image loads, a card opens).
  useLayoutEffect(() => {
    if (follow.current) toBottom();
    measure();
  });
  useEffect(() => {
    const el = content.current;
    if (!el) return;
    const observer = new ResizeObserver(() => {
      if (follow.current) toBottom();
      measure();
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  const onScroll = () => {
    const el = scroller.current;
    if (!el) return;
    const bottom = el.scrollHeight - el.scrollTop - el.clientHeight <= BOTTOM_SLACK;
    // Moving up is always the user (following only ever moves down); reaching the end going down follows again.
    if (el.scrollTop < lastTop.current - 1) follow.current = false;
    else if (bottom) follow.current = true;
    lastTop.current = el.scrollTop;
    setAtBottom(bottom);
  };
  // Smooth scrolling reports its first small step after the next render, which would pull the view back down:
  // stop following as soon as the wheel or a key asks to go up.
  const stopFollowing = () => {
    follow.current = false;
  };

  const jump = (top: number) => {
    follow.current = false;
    scroller.current?.scrollTo({ top, behavior: "smooth" });
  };
  const toTurnStart = () => {
    const sections = scroller.current?.querySelectorAll<HTMLElement>("section.task");
    const last = sections?.[sections.length - 1];
    if (last) jump(last.offsetTop - 12);
  };
  const toLatest = () => {
    follow.current = true;
    toBottom();
    measure();
  };

  return (
    <>
      {usage && !compact && <TaskMeta usage={usage} live={current.live} />}
      {plan && plan.steps.length > 0 && <PinnedPlan plan={plan} />}
      <div className={tasks.length === 0 && backdrop && empty ? "transcript-frame with-backdrop" : "transcript-frame"}>
        {tasks.length === 0 && empty && backdrop}
        <div
          className="transcript"
          ref={scroller}
          onScroll={onScroll}
          tabIndex={-1}
          onWheel={(e) => e.deltaY < 0 && stopFollowing()}
          onKeyDown={(e: KeyboardEvent) => SCROLL_UP_KEYS.has(e.key) && stopFollowing()}
          onPointerDown={(e) => {
            // A press on the scrollbar itself: dragging it must not be pulled back down by new output.
            const el = e.currentTarget;
            if (e.clientX >= el.getBoundingClientRect().left + el.clientWidth) stopFollowing();
          }}
        >
          <div ref={content}>
            {tasks.length === 0 ? empty : tasks.map((task) => {
              const chain = chains.get(task.id)!;
              const summary = task.cost !== undefined && chain.runs > 1 && chain.cost > 0 && (
                <div className="dim small finish-checks chain-total">
                  {t(`${chain.runs} runs in this chain, ${dollars(chain.cost)} in all`, `这条任务链共 ${chain.runs} 次，合计 ${dollars(chain.cost)}`)}
                </div>
              );
              return <TaskBlock key={task.id} task={task} onOpen={onOpenAttachment} readOnly={readOnly} compact={compact} chainSummary={summary} />;
            })}
            {onRetry && current && taskFailed(current) && (
              <div className="retry-row">
                {onContinue && taskContinuable(current) && (
                  <>
                    <button className="primary" onClick={() => onContinue(current)}
                      title={t("Run the same task again from where it stopped: it starts with the notes, the plan and your messages from this run", "从停下的地方接着做同一个任务：带着这次运行的笔记、计划和你的留言开始")}>
                      <Icon name="play" size={14} /> {t("Continue", "继续")}
                    </button>
                    {/* The sum waits for the stored final cost; the button does not (found in review). */}
                    {current.cost !== undefined && spent > 0 && <span className="dim small continue-cost">
                      {t(`This chain has spent ${dollars(spent)} · this Continue may spend ${limit}`,
                        `本链已花 ${dollars(spent)} · 本次续跑额度 ${limit}`)}
                    </span>}
                  </>
                )}
                <button onClick={() => onRetry(current)} title={t("Send the same message (and its attachments) to this conversation again", "把同一条消息（连同附件）重新发到这个对话")}>
                  <Icon name="refresh" size={14} /> {t("Send Again", "重新发送")}
                </button>
                <span className="dim small">{t("The last task did not finish.", "上一个任务没有完成。")}</span>
              </div>
            )}
          </div>
        </div>
        {scrollable && tasks.length > 0 && (
          <div className="scroll-nav" role="toolbar" aria-label={t("Scroll the chat", "滚动对话")}>
            <button onClick={() => jump(0)} title={t("Top of the chat", "对话顶部")}><Icon name="toTop" size={15} /></button>
            <button onClick={toTurnStart} title={t("Start of the latest turn (your last message)", "最近一轮的开头（你的上一条消息）")}><Icon name="up" size={15} /></button>
            <button onClick={toLatest} className={!atBottom && live ? "attention" : ""}
              title={live ? t("Latest output, and keep following it", "最新输出，并持续跟随") : t("Bottom of the chat", "对话底部")}>
              <Icon name="toBottom" size={15} />
              {!atBottom && live && <span className="new-output" />}
            </button>
          </div>
        )}
      </div>
    </>
  );
}
