// Turn a task's event stream (live, or replayed from the database) into renderable items.
import type { AgentEvent, AttachmentInfo, CitationReport, MemoryItem, RememberedMemory } from "./api";

export type MemoryProposalItem = MemoryItem & { legacy: boolean; kept: boolean };

export interface PlanStep {
  /** The step's number: given once, never reused (docs/harness-plan.md H2a). Missing in plans from before it. */
  id?: number;
  step: string;
  status: "pending" | "in_progress" | "completed";
  /** The command that proves the step, as the model will run it. */
  check?: string;
  /** One sentence on when the step counts as done. */
  accept?: string;
  /** Who marked it completed: "check" (the program, on a passing check) or "self" (the model's word). */
  by?: string;
  /** With by "check": "weak" when that check only looks at files or imports (H25), else "strong". */
  strength?: string;
}

export interface PlanState { steps: PlanStep[]; notes: string }

function planOf(e: AgentEvent): PlanState {
  return { steps: Array.isArray(e.steps) ? e.steps : [], notes: e.notes ?? "" };
}

/**
 * The task's plan as it is now: the latest plan event, whoever sent it. The program sends one too when a
 * passing check completes a step, at finish, and when the handoff notes give the statuses (H2a, H2f), with no
 * Plan call to hang it on. null when the task has no plan.
 */
export function latestPlan(events: AgentEvent[]): PlanState | null {
  for (let i = events.length - 1; i >= 0; i--) if (events[i].type === "plan") return planOf(events[i]);
  return null;
}

export interface ToolItem {
  kind: "tool";
  id: string;
  name: string;
  args: Record<string, any>;
  streamed: string;
  output: string;
  done: boolean;
  isError: boolean;
  elapsed?: number;
  previews?: string[]; // images the tool returned (a ViewPage screenshot), as data: URLs
  files?: string[]; // pictures the tool saved for the user (a Chart, a GenerateImage), relative to root
  caption?: string;
  source?: string; // which external service answered the call (e.g. "DuckDuckGo", "Exa", "direct")
  root?: string; // the folder the task worked in
  chat?: boolean; // a call of a Chat task: what it wrote is a piece to read, an SVG it wrote is a picture
  plan?: PlanState; // a Plan call, as the agent recorded it
  /** The call the task was in when the user stopped it (the stop's halted stage): its effect is unknown. */
  interrupted?: boolean;
}

export interface StepItem {
  kind: "step";
  step: number;
  reasoning: string;
  text: string;
  tools: ToolItem[];
  usage?: AgentEvent;
}

/** How Auto chose the task's mode (task_start's auto_mode): by the model's answer, or by the folder without one. */
export type AutoMode = { by: string; model: string; elapsed: number; detail: string };

export type Item =
  | StepItem
  | { kind: "instructions"; at: "task_start" | "load"; files: { path: string; tokens: number; truncated: boolean; scope: string }[] }
  | { kind: "tainted" }
  | { kind: "info"; tone: "muted" | "warn" | "branch" | "commit"; text: string }
  | { kind: "run"; model: string; provider: string; local: boolean; window: number; scale: number; maxOutput: number;
      maxThinking: number; thinking: boolean; effort?: string; vision: boolean; mode: string; auto?: AutoMode }
  | { kind: "handoff"; source: string; notes: string; done: boolean; truncated?: boolean; retried?: boolean;
      /** How many steps' statuses the notes' PLAN: line changed (H2f). */
      planSteps?: number;
      /** The program's own record that goes to the next session with the notes (handoff.facts). */
      facts?: HandoffFacts }
  | { kind: "continuation"; session: number }
  | { kind: "chapter-session"; chapter: number; total: number; session: number }
  | { kind: "chapter-review"; chapter: number; facts: number; prose: number }
  | { kind: "citation-review"; model: string; checked: number; skipped: number; unsupported: number; unclear: number; cost: number }
  | { kind: "steer"; text: string; attachments: AttachmentInfo[] }
  | { kind: "switch"; model: string; previous: string; by: string; reason: string; local: boolean; vision: boolean; effort?: string }
  | { kind: "approval"; id: string; command: string; reason: string; allowed?: boolean }
  | { kind: "question"; id: string; question: string; answer?: string }
  | { kind: "review"; model: string; clean: boolean; findings: string; round: number; skipped?: string; fixAgain?: boolean }
  | { kind: "subtask"; id: string; headline: string; instructions: string; done: boolean; success: boolean; steps: number; tokens: number; summary: string }
  | { kind: "remembered"; items: RememberedMemory[] }
  | { kind: "finish"; success: boolean; summary: string; reason: string; steps: number; sessions: number; tokens: number; elapsed: number; cost: number; remember: MemoryProposalItem[]; failedChecks: string[];
      /** The program's own judgement, beside the model's success: verified, unverified, failing, n/a or "". */
      verdict: string; staleChecks: string[]; unrepeatableChecks: string[];
      citations?: CitationReport;
      /** The steps of the plan not completed when it finished (H2e). */
      planOpen: string[];
      /** Lines the task added that silence a check, as "path:line: label: line" (H23). */
      escapeHatches: string[];
      /** The user's hooks whose command failed in this task: they checked nothing (H22). */
      hookFailures: string[];
      /** The user stopped the task and its record was written after this (the stop's saved stage, H17b). */
      saved?: boolean }
  | { kind: "checks"; count: number; failed: number; output: string; at: string }
  | { kind: "error"; text: string };

export interface HandoffFacts {
  files: { path: string; created: boolean; step: number }[];
  checks: { command: string; exit_code: number | null; passed: boolean | null; stale: boolean }[];
}

function handoffFacts(value: unknown): HandoffFacts | undefined {
  const found = value as Partial<HandoffFacts> | null | undefined;
  if (!found || typeof found !== "object") return undefined;
  const files = Array.isArray(found.files) ? found.files : [];
  const checks = Array.isArray(found.checks) ? found.checks : [];
  return files.length || checks.length ? { files, checks } : undefined;
}

export function buildTimeline(events: AgentEvent[]): Item[] {
  const items: Item[] = [];
  const tools = new Map<string, ToolItem>();
  let step: StepItem | null = null;
  let handoff: Extract<Item, { kind: "handoff" }> | null = null;
  let finish: Extract<Item, { kind: "finish" }> | null = null;
  let chat = false;
  let root = "";

  const currentStep = (): StepItem => {
    if (!step) {
      step = { kind: "step", step: 0, reasoning: "", text: "", tools: [] };
      items.push(step);
    }
    return step;
  };

  for (const e of events) {
    switch (e.type) {
      case "task_start":
        chat = e.mode === "chat";
        root = e.work_dir ?? "";
        items.push({ kind: "run", model: e.model, provider: e.provider ?? "", local: e.local ?? true,
          window: e.context_limit ?? 0, scale: e.window_scale ?? 1, maxOutput: e.max_output ?? 0,
          maxThinking: e.max_thinking ?? 0, thinking: !!e.thinking, effort: e.effort, vision: !!e.vision, mode: e.mode ?? "code",
          auto: e.auto_mode ?? undefined });
        break;
      case "worktree": {
        const state = e.created ? "new branch" : e.restored ? "restored worktree" : "continuing on";
        const extra = e.created && e.carries_user_changes ? " · includes your uncommitted changes" : "";
        items.push({ kind: "info", tone: "branch", text: `${state} ${e.branch} (from ${e.base})${extra}` });
        break;
      }
      case "step_start":
        step = { kind: "step", step: e.step, reasoning: "", text: "", tools: [] };
        items.push(step);
        break;
      case "reasoning_delta":
        if (!handoff) currentStep().reasoning += e.text;
        break;
      case "content_delta":
        if (handoff) handoff.notes += e.text;
        else currentStep().text += e.text;
        break;
      case "assistant": {
        const s = currentStep();
        s.text = e.text ?? s.text;
        s.reasoning = e.reasoning || s.reasoning;
        break;
      }
      case "usage":
        if (!e.handoff) currentStep().usage = e; // the handoff request's usage counts in the totals, not on a step
        break;
      case "tool_call": {
        const tool: ToolItem = { kind: "tool", id: e.id, name: e.name, args: e.args ?? {}, streamed: "", output: "", done: false,
          isError: false, chat, root };
        tools.set(e.id, tool);
        currentStep().tools.push(tool);
        break;
      }
      case "tool_output": {
        const tool = tools.get(e.id);
        if (tool) tool.streamed += e.text;
        break;
      }
      case "plan": {
        // The card of the Plan call keeps the plan as it recorded it; a step the program ticked later (its
        // event names the check's call, or no call) shows in the pinned plan (latestPlan).
        const tool = tools.get(e.id);
        if (tool && tool.name === "Plan") tool.plan = planOf(e);
        break;
      }
      case "tool_result": {
        let tool = tools.get(e.id);
        if (!tool) {
          tool = { kind: "tool", id: e.id, name: e.name, args: {}, streamed: "", output: "", done: false, isError: false };
          currentStep().tools.push(tool);
        }
        tool.output = e.output;
        tool.isError = e.is_error;
        tool.done = true;
        tool.elapsed = e.elapsed;
        tool.previews = Array.isArray(e.previews) ? e.previews : undefined;
        tool.source = typeof e.source === "string" ? e.source : undefined;
        if (Array.isArray(e.files)) {
          tool.files = e.files;
          tool.caption = typeof e.caption === "string" ? e.caption : undefined;
          tool.root = e.root ?? root;
        }
        break;
      }
      case "handoff_start":
        handoff = { kind: "handoff", source: "model", notes: "", done: false };
        items.push(handoff);
        break;
      case "handoff":
        if (handoff) {
          handoff.notes = e.notes;
          handoff.source = e.source;
          handoff.done = true;
          handoff.truncated = !!e.truncated;
          handoff.retried = !!e.retried;
          handoff.facts = handoffFacts(e.facts);
          handoff.planSteps = e.plan_steps ?? 0;
        } else {
          items.push({ kind: "handoff", source: e.source, notes: e.notes, done: true, truncated: !!e.truncated,
                       retried: !!e.retried, facts: handoffFacts(e.facts), planSteps: e.plan_steps ?? 0 });
        }
        handoff = null;
        step = null;
        break;
      case "continuation":
        items.push({ kind: "continuation", session: e.session });
        step = null;
        break;
      case "chapter_session":
        items.push({ kind: "chapter-session", chapter: e.chapter, total: e.total, session: e.session });
        step = null;
        break;
      case "steer":
        items.push({ kind: "steer", text: e.text, attachments: e.attachments ?? [] });
        break;
      case "model_switch":
        items.push({ kind: "switch", model: e.model, previous: e.previous, by: e.by, reason: e.reason ?? "",
            local: e.local, vision: e.vision, effort: e.effort });
        break;
      case "approval_request":
        items.push({ kind: "approval", id: e.id, command: e.command, reason: e.reason });
        break;
      case "review":
        items.push({ kind: "review", model: e.model, clean: e.clean, findings: e.findings, round: e.round ?? 1,
          skipped: e.skipped, fixAgain: !!e.fix_again });
        break;
      case "subtask_start":
        items.push({ kind: "subtask", id: e.task_id, headline: e.headline, instructions: e.instructions ?? "",
          done: false, success: false, steps: 0, tokens: 0, summary: "" });
        break;
      case "subtask_finish": {
        const started = items.find((i) => i.kind === "subtask" && i.id === e.task_id);
        const finished = { done: true, success: e.success, steps: e.steps, tokens: e.total_tokens, summary: e.summary };
        if (started && started.kind === "subtask") Object.assign(started, finished);
        else items.push({ kind: "subtask", id: e.task_id, headline: e.headline, instructions: "", ...finished });
        break;
      }
      case "question_request":
        items.push({ kind: "question", id: e.id, question: e.question });
        break;
      case "question_resolved": {
        const asked = items.find((i) => i.kind === "question" && i.id === e.id);
        if (asked && asked.kind === "question") asked.answer = e.answer;
        break;
      }
      case "approval_resolved": {
        const item = items.find((i) => i.kind === "approval" && i.id === e.id);
        if (item && item.kind === "approval") item.allowed = e.allowed;
        break;
      }
      case "task_committed":
        items.push({ kind: "info", tone: "commit", text: `committed ${String(e.commit).slice(0, 8)} ${e.subject}` });
        break;
      case "tainted":
        items.push({ kind: "tainted" });
        break;
      case "instructions":
        items.push({ kind: "instructions", at: e.at, files: e.files });
        break;
      case "notice":
        items.push({ kind: "info", tone: "warn", text: e.text });
        break;
      case "chapter_review":
        items.push({ kind: "chapter-review", chapter: e.chapter, facts: e.facts.count, prose: e.prose.count });
        break;
      case "citation_review":
        items.push({ kind: "citation-review", model: e.model, checked: e.checked, skipped: e.skipped,
          unsupported: e.unsupported, unclear: e.unclear, cost: e.cost });
        break;
      case "prose": {
        const counts = Object.entries(e.counts as Record<string, number>).filter(([, count]) => count > 0);
        if (counts.length) items.push({ kind: "info", tone: "warn",
          text: `prose ch${e.chapter}${e.round === "revision" ? " after revision" : ""}: ${counts.map(([kind, count]) => `${count} ${kind}`).join(", ")}` });
        break;
      }
      case "rule": // a harness rule refused or reminded (agent/rules.py)
        items.push({ kind: "info", tone: "warn", text: e.detail || `${e.rule}: ${e.action}` });
        break;
      case "retry":
        items.push({ kind: "info", tone: "warn", text: `retry ${e.attempt} in ${e.delay}s: ${e.error}` });
        break;
      case "finish":
        // A reply that was the answer itself (Chat, or a model that answered without finish) is shown once,
        // as the answer.
        if (e.reason === "implicit_finish" && step && (step as StepItem).text.trim() === String(e.summary ?? "").trim()) {
          (step as StepItem).text = "";
        }
        finish = {
          kind: "finish", success: e.success, summary: e.summary, reason: e.reason, steps: e.steps,
          sessions: e.sessions ?? 1, tokens: e.total_tokens, elapsed: e.elapsed, cost: e.cost ?? 0,
          remember: (e.remember || []).map((item: MemoryItem | string) => typeof item === "string"
            ? { type: "fact", text: item, scope: "project", legacy: true, kept: false }
            : { ...item, legacy: false, kept: false }),
          failedChecks: Array.isArray(e.failed_checks) ? e.failed_checks : [],
          verdict: typeof e.verdict === "string" ? e.verdict : "",
          staleChecks: Array.isArray(e.stale_checks) ? e.stale_checks : [],
          unrepeatableChecks: Array.isArray(e.unrepeatable_checks) ? e.unrepeatable_checks : [],
          citations: e.citations,
          planOpen: Array.isArray(e.plan_open) ? e.plan_open : [],
          escapeHatches: Array.isArray(e.escape_hatches) ? e.escape_hatches : [],
          hookFailures: Array.isArray(e.hook_failures) ? e.hook_failures : [],
        };
        items.push(finish);
        break;
      case "remembered":
        {
          const offset = items.reduce((n, item) => n + (item.kind === "remembered" ? item.items.length : 0), 0);
          items.push({ kind: "remembered", items: e.items.map((item: MemoryItem, index: number) =>
            ({ ...item, action: item.action || "add", index: offset + index, undone: false })) });
        }
        break;
      case "memory_undone":
        for (const entry of items) {
          if (entry.kind === "remembered") {
            for (const item of entry.items) if (item.index === e.index) item.undone = true;
          }
        }
        break;
      case "memory_kept":
        if (finish) {
          for (const item of finish.remember) {
            if (e.items.some((kept: MemoryItem) => kept.type === item.type && kept.text === item.text
              && kept.scope === item.scope && kept.replaces === item.replaces)) item.kept = true;
          }
        }
        break;
      case "memory_edited":
        for (const entry of items) {
          if (entry.kind === "remembered") {
            for (const item of entry.items) {
              if (item.text === e.item.text && item.type === e.item.type && item.scope === e.item.scope) {
                item.text = e.text;
                if ("scope" in e) item.scope = e.scope;
                if ("local_only" in e) item.local_only = e.local_only;
              }
            }
          }
        }
        break;
      case "stop": // a stop's stages (H17b); "requested" shows on the Stop button, not here
        if (e.stage === "halted" && e.interrupted) {
          const tool = tools.get(e.interrupted.id);
          if (tool) tool.interrupted = true;
        }
        if (e.stage === "saved" && finish) finish.saved = true;
        break;
      case "checks_rerun":
        items.push({ kind: "checks", count: e.count ?? 0, failed: e.failed ?? 0, output: e.output ?? "",
                     at: e.at === "finish" ? "finish" : "review" });
        break;
      case "error":
        items.push({ kind: "error", text: e.message });
        break;
    }
  }
  return items;
}

/** How far the task's stop has got: "requested", "halted", "saved", or "" when nobody stopped it (H17b). */
export function stopStage(events: AgentEvent[]): string {
  for (let i = events.length - 1; i >= 0; i--) if (events[i].type === "stop") return events[i].stage;
  return "";
}

/** The files attached to a task (from its task_start event). */
export function taskAttachments(events: AgentEvent[]): AttachmentInfo[] {
  const start = events.find((e) => e.type === "task_start") ?? events.find((e) => e.type === "task_started");
  return start?.attachments ?? [];
}

/** A one-line description of a tool call. */
export function describeCall(name: string, args: Record<string, any>): string {
  switch (name) {
    case "Bash":
      return `$ ${args.command ?? ""}`;
    case "RunTests":
      return args.command || args.target || "detected test command";
    case "Read":
    case "Write":
    case "Edit":
      return String(args.file_path ?? "");
    case "Grep":
    case "Glob":
      return `${args.pattern ?? ""}${args.path ? ` in ${args.path}` : ""}`;
    case "WebSearch":
      return String(args.query ?? "");
    case "ViewPage":
      return `${args.url ?? ""}${args.width ? ` · ${args.width}px` : ""}${args.full_page ? " · full page" : ""}`;
    case "WebFetch":
      return `${args.url ?? ""}${args.start ? ` from ${args.start}` : ""}`;
    case "set_model":
      return `${args.model ?? ""}${args.reason ? ` — ${args.reason}` : ""}`;
    case "Plan":
      return Array.isArray(args.steps) ? `${args.steps.length} steps` : "";
    case "ReadPaper":
      return `${args.file_path ?? ""}${args.question ? ` — ${args.question}` : ""}`;
    case "Task":
      return `${args.read_only === false ? "may edit · " : ""}${String(args.instructions ?? "").split("\n")[0]}`;
    case "Skill":
      return String(args.name ?? "");
    case "Chart": {
      const spec = typeof args.spec === "string" ? (() => { try { return JSON.parse(args.spec); } catch { return {}; } })() : args.spec;
      return spec ? [spec.type ?? "bar", spec.title].filter(Boolean).join(" · ") : `code${args.name ? ` · ${args.name}` : ""}`;
    }
    case "GenerateImage":
      return String(args.prompt ?? "");
    case "AskUser":
      return String(args.question ?? "");
    default:
      return JSON.stringify(args).slice(0, 160);
  }
}

/** Requests in *events* that are still waiting for the user (a reloaded page must show them again). */
export function pendingRequests(events: AgentEvent[]): {
  approval: { id: string; command: string; reason: string; kind?: string; expires_at?: number } | null;
  question: { id: string; question: string; options: string[] } | null;
} {
  let approval: { id: string; command: string; reason: string; kind?: string; expires_at?: number } | null = null;
  let question: { id: string; question: string; options: string[] } | null = null;
  for (const e of events) {
    if (e.type === "approval_request") approval = { id: e.id, command: e.command, reason: e.reason, kind: e.kind, expires_at: e.expires_at };
    if (e.type === "approval_resolved" && approval?.id === e.id) approval = null;
    if (e.type === "question_request") question = { id: e.id, question: e.question, options: e.options ?? [] };
    if (e.type === "question_resolved" && question?.id === e.id) question = null;
  }
  return { approval, question };
}
