import { useEffect, useRef } from "react";
import type { ModelInfo } from "../api";
import { Codicon } from "./Codicon";
import { Icon } from "./Icon";
import { MODEL_GROUP_NAMES, MODEL_GROUPS, ModelDot, modelDetails, modelGroup } from "./ModelPicker";
import { useText } from "../language";

/** The reviewer role's values that are not a model name (models/registry.py). */
export const FOLLOW_TASK = "task";
const AUTO = "auto";

/**
 * Which model reviews a task on *taskModel* under the reviewer role *role*: the rule of Registry.helper, read
 * here so the status bar can name it. "" when nothing can be said (no models, or auto with none loaded).
 */
export function reviewerFor(role: string, taskModel: ModelInfo | null, mainModel: string, autoModel: string): string {
  if (role === FOLLOW_TASK) return taskModel?.name ?? "";
  if (role && !role.startsWith(AUTO)) return role;
  if (taskModel?.local) return taskModel.name; // unset or auto: a local task's helpers stay on its model
  return role ? autoModel : mainModel; // a cloud task: auto is what a local server has loaded; unset is main's
}

/**
 * Whether the menu suggests a cloud reviewer: the role leaves a local task reviewing itself (unset, auto or
 * task, as in reviewerFor) while the registry has a cloud model to pick instead.
 */
export function suggestsCloudReviewer(role: string, taskModel: ModelInfo | null, models: ModelInfo[]): boolean {
  return ["", AUTO, FOLLOW_TASK].includes(role) && !!taskModel?.local && models.some((m) => !m.local);
}

interface Props {
  on: boolean;
  onToggle: (on: boolean) => void;
  models: ModelInfo[];
  /** The reviewer role's model as stored: a model name, "task", "auto", or "" when the role is not set. */
  role: string;
  autoModel: string;
  /** Show the cloud-reviewer hint (suggestsCloudReviewer, until it is dismissed). */
  hint: boolean;
  /** The hint is done with: dismissed, or a cloud model picked as the reviewer. */
  onHintDone: () => void;
  /** Where the menu's right edge goes (pixels from the window's right), under the Review item. */
  right: number;
  onPick: (role: string) => void;
  onConfigure: () => void;
  onClose: () => void;
}

/**
 * The status bar's Review menu, like the model menu beside it: review on or off, and which model reviews.
 * The choice is the reviewer role (Settings → Models → Roles), so it holds for every task until changed.
 */
export function ReviewMenu(props: Props) {
  const t = useText();
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const away = (e: MouseEvent) => {
      const target = e.target as Element;
      if (!box.current?.contains(target) && !target.closest?.(".statusbar .review")) props.onClose();
    };
    const escape = (e: KeyboardEvent) => { if (e.key === "Escape") props.onClose(); };
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", escape);
    return () => { document.removeEventListener("mousedown", away); document.removeEventListener("keydown", escape); };
  }, [props]);

  const models = [...props.models].sort((a, b) => MODEL_GROUPS.indexOf(modelGroup(a)) - MODEL_GROUPS.indexOf(modelGroup(b)));
  const rows: { value: string; label: string; detail: string; model?: ModelInfo; group: string }[] = [
    { value: FOLLOW_TASK, label: "The task's own model", detail: "local or cloud: each task reviewed by its model", group: "" },
    { value: "", label: "Not set", detail: "the task's model if it is local, else the main role's", group: "" },
    { value: AUTO, label: "Whatever the server has loaded", detail: props.autoModel ? `now ${props.autoModel}` : "nothing loaded", group: "" },
    ...models.map((m) => ({ value: m.name, label: m.name, detail: modelDetails(m), model: m, group: modelGroup(m) })),
  ];
  const selected = props.role.startsWith(AUTO) ? AUTO : props.role; // auto:<provider> is shown as auto
  const pick = (value: string, model?: ModelInfo) => {
    props.onPick(value);
    if (model && !model.local) props.onHintDone();
    props.onClose();
  };

  return (
    <div className="model-menu review-menu" ref={box} role="menu" aria-label={t("Review", "审查")} style={{ right: props.right }}
      onKeyDown={(e) => {
        if (!["ArrowDown", "ArrowUp"].includes(e.key)) return;
        e.preventDefault();
        const items = Array.from(box.current!.querySelectorAll<HTMLButtonElement>(".model-menu-item"));
        const at = items.indexOf(document.activeElement as HTMLButtonElement);
        items[(at + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length]?.focus();
      }}>
      <button role="menuitemcheckbox" aria-checked={props.on} className="model-menu-item" autoFocus
        onClick={() => props.onToggle(!props.on)}
        title={t("After a code task, a second pass reads the diff and the author fixes what it finds; Write and Chat skip it", "代码任务结束后再读一遍 diff，发现的问题由作者修复；写作和聊天不审查")}>
        <Codicon name="checklist" />
        <span className="model-menu-name">{t("Review after each code task", "每个代码任务结束后审查")}</span>
        {props.on ? <Icon name="check" size={14} /> : <span className="model-menu-value">{t("off", "关")}</span>}
      </button>
      <div className="model-menu-separator" />
      <div className="model-menu-heading">{t("Reviewed by", "审查者")}</div>
      {props.hint && (
        <div className="review-hint" role="note">
          <span>{t("Reviewed by the task's own local model. A cloud model from another maker usually catches more, for a few cents a task: pick one below.",
            "现在由任务自己的本地模型审查。换一个别家的云端模型通常能发现更多问题，一个任务几美分：在下面选一个。")}</span>
          <button className="review-hint-dismiss" onClick={props.onHintDone}>{t("Don't show again", "不再提示")}</button>
        </div>
      )}
      {rows.map((row, index) => (
        <div key={row.value || "unset"}>
          {index > 0 && row.group !== rows[index - 1].group && <div className="model-menu-group">{t(row.group, MODEL_GROUP_NAMES[row.group] ?? row.group)}</div>}
          <button role="menuitemradio" aria-checked={row.value === selected} className="model-menu-item"
            title={row.model?.notes || undefined} onClick={() => pick(row.value, row.model)}>
            {row.model ? <ModelDot model={row.model} /> : <Codicon name={row.value === FOLLOW_TASK ? "link" : row.value ? "server" : "circle-slash"} />}
            <span className="model-menu-name">
              {row.label}
              <span className="model-menu-detail">{row.detail}</span>
            </span>
            {row.value === selected && <Icon name="check" size={14} />}
          </button>
        </div>
      ))}
      <div className="model-menu-separator" />
      <button className="model-menu-item" onClick={() => { props.onConfigure(); props.onClose(); }}>
        <Codicon name="settings-gear" />
        <span className="model-menu-name">{t("Configure roles…", "配置角色…")}</span>
      </button>
    </div>
  );
}
