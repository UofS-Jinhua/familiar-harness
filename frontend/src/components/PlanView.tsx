import { useState } from "react";
import type { PlanState, PlanStep } from "../timeline";
import { Icon } from "./Icon";
import { useText } from "../language";

// The task's plan (tools/plan.py): the card of each Plan call, and the plan as it is now pinned above the
// transcript. A step's tick is the program's when a check proved it ("verified") and the model's own word
// otherwise ("self-reported"), shown apart (docs/harness-plan.md H2a, H2g).

const PLAN_MARKS = { completed: "✓", in_progress: "▸", pending: "○" };

const MARKED_BY: Record<string, [label: [string, string], title: [string, string]]> = {
  check: [["verified", "已验证"], ["Marked done by the program: the command that proves this step passed after the files changed.",
    "由程序标记完成：证明这一步的命令在文件改动之后通过了。"]],
  self: [["self-reported", "自报完成"], ["Marked done by the model itself. No passing run of this step's check confirms it.",
    "由模型自己标记完成，没有这一步的检查通过记录可以证实。"]],
  // H25: the step's check passed, but it only looks at files or imports, which a broken step passes as well.
  weak: [["weak check", "弱检查"], ["Marked done by the program, but its check only looks at files or imports the code: it ran, it does not prove the step works.",
    "由程序标记完成，但这一步的检查只看文件在不在或能不能 import：跑过了，不证明这一步真的能用。"]],
};

export function planDone(plan: PlanState): number {
  return plan.steps.filter((s) => s.status === "completed").length;
}

/** The step being worked on: the one in progress, else the first not completed; null when all are done. */
function currentStep(steps: PlanStep[]): PlanStep | null {
  return steps.find((s) => s.status === "in_progress") ?? steps.find((s) => s.status !== "completed") ?? null;
}

function number(step: PlanStep, index: number): number {
  return step.id ?? index + 1;
}

export function PlanSteps({ steps }: { steps: PlanStep[] }) {
  const t = useText();
  return (
    <ol className="plan-steps">
      {steps.map((s, i) => {
        const marked = s.by === "check" && s.strength === "weak" ? "weak" : s.by ?? "";
        const by = s.status === "completed" ? MARKED_BY[marked] : undefined;
        return (
          <li key={s.id ?? i} className={`plan-step ${s.status}`}>
            <span className="plan-mark">{PLAN_MARKS[s.status] ?? PLAN_MARKS.pending}</span>
            <span className="plan-number">{number(s, i)}.</span>
            <span className="plan-text" title={s.accept ? t(`Done when: ${s.accept}`, `完成标准：${s.accept}`) : undefined}>
              {s.step}
              {s.check && <code className="plan-check" title={t("The command that proves this step", "证明这一步的命令")}>{s.check}</code>}
            </span>
            {by && <span className={`plan-by ${marked}`} title={t(...by[1])}>{t(...by[0])}</span>}
          </li>
        );
      })}
    </ol>
  );
}

/** A Plan call: the checklist as the model recorded it at this point, with its progress; the notes on request. */
export function PlanCard({ plan }: { plan: PlanState }) {
  const [notesOpen, setNotesOpen] = useState(false);
  const t = useText();
  return (
    <div className="tool-card plan-card">
      <button className="tool-head" onClick={() => setNotesOpen(!notesOpen)} disabled={!plan.notes} aria-expanded={notesOpen}>
        {plan.notes && <span className={`chev ${notesOpen ? "open" : ""}`}><Icon name="chevron" size={12} /></span>}
        <span className="tool-name">{t("Plan", "计划")}</span>
        <span className="tool-args">{t(`${planDone(plan)}/${plan.steps.length} done`, `完成 ${planDone(plan)}/${plan.steps.length}`)}{plan.notes ? t(" · notes", " · 有备注") : ""}</span>
      </button>
      <PlanSteps steps={plan.steps} />
      {notesOpen && plan.notes && <pre className="plan-notes">{plan.notes}</pre>}
    </div>
  );
}

/**
 * The latest plan of the task shown, pinned above the transcript and updated as the task runs: one line
 * (progress and the current step) until opened.
 */
export function PinnedPlan({ plan }: { plan: PlanState }) {
  const [open, setOpen] = useState(false);
  const done = planDone(plan);
  const total = plan.steps.length;
  const current = currentStep(plan.steps);
  const at = current ? plan.steps.indexOf(current) : -1;
  const t = useText();
  return (
    <div className={`pinned-plan ${open ? "open" : ""}`}>
      <button className="pinned-plan-head" onClick={() => setOpen(!open)} aria-expanded={open}
        title={open ? t("Hide the plan", "收起计划") : t("Show every step of the plan", "显示计划的每一步")}>
        <span className={`chev ${open ? "open" : ""}`}><Icon name="chevron" size={12} /></span>
        <span className="pinned-plan-title">{t("Plan", "计划")}</span>
        <span className="plan-meter" aria-hidden="true"><span style={{ width: `${total ? (done / total) * 100 : 0}%` }} /></span>
        <span className="pinned-plan-count">{t(`${done}/${total} done`, `完成 ${done}/${total}`)}</span>
        <span className="pinned-plan-current">
          {current ? `${number(current, at)}. ${current.step}` : t("every step completed", "所有步骤已完成")}
        </span>
      </button>
      {open && (
        <div className="pinned-plan-body">
          <PlanSteps steps={plan.steps} />
          {plan.notes && <pre className="plan-notes">{plan.notes}</pre>}
        </div>
      )}
    </div>
  );
}
