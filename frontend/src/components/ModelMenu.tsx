import { useEffect, useRef, useState } from "react";
import type { ModelInfo } from "../api";
import { Codicon } from "./Codicon";
import { Icon } from "./Icon";
import { MODEL_GROUP_NAMES, MODEL_GROUPS, ModelDot, modelDetails, modelGroup } from "./ModelPicker";
import { useText } from "../language";

/** "high" -> "High", "xhigh" -> "XHigh": how a thinking effort level reads in the menu and the status bar. */
export function effortLabel(level: string): string {
  return level === "xhigh" ? "XHigh" : level.charAt(0).toUpperCase() + level.slice(1);
}

interface Props {
  models: ModelInfo[];
  mainModel: string;
  /** The chosen model's name; "" follows the main role. */
  selected: string;
  mainLabel: string;
  /** Moving the running task rather than picking the model for new tasks. */
  switching: boolean;
  effort: string;
  effortLevels: string[];
  onPick: (name: string) => void;
  onEffort: (level: string) => void;
  onConfigure: () => void;
  onClose: () => void;
}

/**
 * The model menu that opens from the status bar, like Claude's and Codex's: the models with the chosen one
 * ticked (1-9 pick one), and below them the thinking effort for the next task, in a submenu.
 */
export function ModelMenu(props: Props) {
  const t = useText();
  const box = useRef<HTMLDivElement>(null);
  // Where the effort submenu sits (fixed, so the menu's own scrolling does not clip it); null while it is shut.
  const [effortAt, setEffortAt] = useState<{ right: number; bottom: number } | null>(null);
  const effortRow = useRef<HTMLDivElement>(null);
  const openEffort = () => {
    const row = effortRow.current?.getBoundingClientRect();
    const menu = box.current?.getBoundingClientRect();
    if (row && menu) setEffortAt({ right: window.innerWidth - menu.left - 2, bottom: window.innerHeight - row.bottom - 6 });
  };
  useEffect(() => {
    // Close on a click elsewhere or Escape; a click on the status bar's model button toggles it there instead.
    const away = (e: MouseEvent) => {
      const target = e.target as Element;
      if (!box.current?.contains(target) && !target.closest?.(".statusbar .model")) props.onClose();
    };
    const escape = (e: KeyboardEvent) => { if (e.key === "Escape") props.onClose(); };
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", escape);
    return () => { document.removeEventListener("mousedown", away); document.removeEventListener("keydown", escape); };
  }, [props]);

  const main = props.models.find((m) => m.name === props.mainModel);
  const others = props.models.filter((m) => m.name !== props.mainModel)
    .sort((a, b) => MODEL_GROUPS.indexOf(modelGroup(a)) - MODEL_GROUPS.indexOf(modelGroup(b)));
  const rows: { name: string; label: string; model?: ModelInfo; group: string }[] = [
    { name: "", label: props.mainLabel, model: main, group: "" },
    ...others.map((m) => ({ name: m.name, label: m.name, model: m, group: modelGroup(m) })),
  ];
  const pick = (name: string) => { props.onPick(name); props.onClose(); };

  return (
    <div className="model-menu" ref={box} role="menu" aria-label={props.switching ? t("Move the running task to a model", "把运行中的任务换到某个模型") : t("Model", "模型")}
      onKeyDown={(e) => {
        const number = Number(e.key);
        if (number >= 1 && number <= Math.min(9, rows.length)) { e.preventDefault(); pick(rows[number - 1].name); return; }
        if (!["ArrowDown", "ArrowUp"].includes(e.key)) return;
        e.preventDefault();
        const items = Array.from(box.current!.querySelectorAll<HTMLButtonElement>(".model-menu-item"));
        const at = items.indexOf(document.activeElement as HTMLButtonElement);
        items[(at + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length]?.focus();
      }}>
      {props.switching && <div className="model-menu-heading">{t("Move the running task to", "把运行中的任务换到")}</div>}
      {rows.map((row, index) => (
        <div key={row.name || "main"}>
          {index > 0 && row.group !== rows[index - 1].group && <div className="model-menu-group">{t(row.group, MODEL_GROUP_NAMES[row.group] ?? row.group)}</div>}
          <button role="menuitemradio" aria-checked={row.name === props.selected} className="model-menu-item"
            autoFocus={row.name === props.selected} title={row.model?.notes || undefined} onClick={() => pick(row.name)}>
            <ModelDot model={row.model} />
            <span className="model-menu-name">
              {row.label}
              <span className="model-menu-detail">
                {row.name === "" && <span className="model-menu-badge">{t("Default", "默认")}</span>}{modelDetails(row.model)}
              </span>
            </span>
            {row.name === props.selected ? <Icon name="check" size={14} />
              : index < 9 ? <span className="model-menu-key">{index + 1}</span> : null}
          </button>
        </div>
      ))}
      {props.effortLevels.length > 0 && (
        <>
          <div className="model-menu-separator" />
          <div className="model-menu-sub" ref={effortRow} onMouseEnter={openEffort} onMouseLeave={() => setEffortAt(null)}>
            <button className="model-menu-item" aria-haspopup="menu" aria-expanded={effortAt !== null}
              title={t("Thinking effort for the next task", "下一个任务的思考强度")} onClick={openEffort}
              onKeyDown={(e) => { if (e.key === "ArrowLeft" || e.key === "Enter") { e.preventDefault(); openEffort(); } }}>
              <Codicon name="lightbulb" />
              <span className="model-menu-name">{t("Effort", "思考强度")}</span>
              <span className="model-menu-value">{effortLabel(props.effort)}</span>
              <Codicon name="chevron-right" />
            </button>
            {effortAt && (
              <div className="model-menu model-menu-flyout" role="menu" aria-label={t("Thinking effort", "思考强度")} style={effortAt}
                onKeyDown={(e) => { if (e.key === "ArrowRight") { e.stopPropagation(); setEffortAt(null); } }}>
                <div className="model-menu-heading">{t("Thinking effort", "思考强度")}</div>
                {props.effortLevels.map((level) => (
                  <button key={level} role="menuitemradio" aria-checked={level === props.effort} className="model-menu-item"
                    autoFocus={level === props.effort} onClick={() => { props.onEffort(level); props.onClose(); }}>
                    <span className="model-menu-name">{effortLabel(level)}</span>
                    {level === props.effort && <Icon name="check" size={14} />}
                  </button>
                ))}
              </div>
            )}
          </div>
        </>
      )}
      <div className="model-menu-separator" />
      <button className="model-menu-item" onClick={() => { props.onConfigure(); props.onClose(); }}>
        <Codicon name="settings-gear" />
        <span className="model-menu-name">{t("Configure models…", "配置模型…")}</span>
      </button>
    </div>
  );
}
