import type { AgentEvent } from "./api";

// What a step's prompt is made of (agent/context_parts.py): estimated per part, scaled to the server's count.
// The order is the stacking order and fixes each part's color (--series-1…8), whichever parts a step has.

export type ContextPart = "system" | "rules" | "skills" | "tools" | "task" | "user" | "assistant" | "tool";

export const CONTEXT_PARTS: { id: ContextPart; en: string; zh: string; hint: string; hintZh: string }[] = [
  { id: "system", en: "System prompt", zh: "系统提示词", hint: "Familiar's own instructions for this mode", hintZh: "Familiar 为当前模式写的系统指令" },
  { id: "rules", en: "Project rules", zh: "项目规则", hint: "AGENTS.md / CLAUDE.md and the like, read into the system prompt", hintZh: "AGENTS.md、CLAUDE.md 等，放在系统提示词里" },
  { id: "skills", en: "Skills", zh: "技能目录", hint: "One line per skill; their bodies load only when used", hintZh: "每个技能一行，正文用到时才读" },
  { id: "tools", en: "Tool definitions", zh: "工具定义", hint: "The tools' names, descriptions and parameters", hintZh: "工具名称、说明和参数" },
  { id: "task", en: "Task and notes", zh: "任务与交接", hint: "The session's opening message: the task, memory, the plan and notes from the session before", hintZh: "会话开头的消息：任务、记忆、计划和上一会话的交接笔记" },
  { id: "user", en: "Your messages", zh: "用户消息", hint: "What was said during the task: your interjections and the program's reminders", hintZh: "任务中途的插话和程序提醒" },
  { id: "assistant", en: "Model replies", zh: "模型回复", hint: "What the model wrote and the tool calls it made", hintZh: "模型写的内容和它发出的工具调用" },
  { id: "tool", en: "Tool results", zh: "工具结果", hint: "What the tools returned: files read, command output, search results", hintZh: "工具返回的内容：读到的文件、命令输出、搜索结果" },
];

export const partColor = (index: number) => `var(--series-${index + 1})`;

export type Parts = Partial<Record<ContextPart, number>>;

/** A usage event's parts, or null when it has none (written before parts were recorded, or a stopped reply). */
export function partsOf(usage: AgentEvent | null | undefined): Parts | null {
  const parts = usage?.context_parts;
  return parts && typeof parts === "object" && Object.keys(parts).length ? parts as Parts : null;
}

export function kilo(n: number): string {
  return n >= 1_000_000 ? `${(n / 1_000_000).toFixed(n >= 10_000_000 ? 0 : 1)}M`
    : n >= 1000 ? `${(n / 1000).toFixed(n >= 100_000 ? 0 : 1)}K` : String(Math.round(n));
}
