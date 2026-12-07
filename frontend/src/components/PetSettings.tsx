import { useText } from "../language";
import { useEffect, useState } from "react";
import { api, desktopPickFolder, TOKEN, type PetList, type PetInfo } from "../api";

// Settings → Desktop pet: on / off, the folder the pets come from, the pet for models of no known family.

const FAMILY_LABEL: Record<string, string> = {
  deepseek: "DeepSeek", qwen: "Qwen", claude: "Claude", gpt: "GPT", gemini: "Gemini",
};

/** The idle frame of a pet, from its sheet (fetched with the token header, like attachments). */
function PetPreview({ pet }: { pet: PetInfo }) {
  const [url, setUrl] = useState("");
  useEffect(() => {
    let made = "";
    fetch(pet.sheet, { headers: { Authorization: `Bearer ${TOKEN}` } })
      .then((r) => (r.ok ? r.blob() : Promise.reject()))
      .then((b) => setUrl((made = URL.createObjectURL(b))))
      .catch(() => setUrl(""));
    return () => { if (made) URL.revokeObjectURL(made); };
  }, [pet.sheet]);
  const [w, h] = pet.cell;
  const scale = 0.4;
  const row = pet.rows.idle?.row ?? 0;
  return (
    <div className="pet-preview" style={{
      width: w * scale, height: h * scale, backgroundImage: url ? `url(${url})` : undefined,
      backgroundSize: `${8 * w * scale}px auto`, backgroundPosition: `0 ${-row * h * scale}px`,
    }} />
  );
}

export function PetSettings() {
  const t = useText();
  const [list, setList] = useState<PetList | null>(null);
  const [error, setError] = useState("");
  const load = () => api.pets().then(setList).catch((e) => setError(String(e.message ?? e)));
  useEffect(() => { load(); }, []);
  const save = async (values: Record<string, unknown>) => {
    try {
      await api.putSettings(values);
      setError("");
      await load();
    } catch (e: any) {
      setError(String(e.message ?? e));
    }
  };
  const pick = async () => {
    const chosen = await desktopPickFolder();
    const folder = chosen === undefined ? window.prompt("Folder with pets", list?.folder ?? "") : chosen;
    if (folder) await save({ pet_dir: folder });
  };
  if (!list) return error ? <div className="info small tone-error">{error}</div> : null;
  return (
    <>
      <div className="section-title">{t("Desktop pet", "桌宠")}</div>
      <p className="small">
        {t("A small pet stays on the desktop, in front of other windows, and shows what the task is doing: thinking, coding, waiting for you, done or failed. It looks like the model the task runs on. Drag it anywhere; double-click it to bring the window back. The Pet switch in the status bar and the tray icon's menu turn it on and off too.", "桌宠显示助手正在思考、运行、等待、完成或失败。可拖动位置，双击返回主窗口。也可通过状态栏或托盘菜单开关。")}
      </p>
      <div className="form-grid">
        <label className="wide check">
          <input type="checkbox" checked={list.enabled} onChange={() => void save({ pet_enabled: !list.enabled })} />
          {t("Show the desktop pet", "显示桌宠")}
        </label>
        <div className="wide small">
          {t("Pets come from ", "桌宠目录 ")}{list.folder ? <code>{list.folder}</code> : <>{t("the default places: ", "默认目录： ")}{list.searched.map((f) => (
            <code key={f} className="pet-folder">{f}</code>))}</>}
          <div className="row-actions">
            <button onClick={() => void pick()}>{t("Choose a folder…", "选择文件夹…")}</button>
            {list.folder && <button onClick={() => void save({ pet_dir: null })}>{t("Use the default places", "使用默认目录")}</button>}
          </div>
        </div>
        <div className="dim small wide">
          A pet is a folder with a <code>spritesheet.png</code> (or <code>.webp</code>) in the layout Codex pets use:
          192×208 cells, eight columns; row 0 idle, 3 waving, 4 jumping (done), 5 failed, 6 waiting, 7 working
          (coding), 8 reviewing (thinking). On Windows a <code>.webp</code> sheet needs Pillow installed
          (Windows' own WebP decoder drops transparency); a <code>.png</code> works as it is.
          An optional <code>pet.json</code> gives its <code>{t("name", "名称")}</code> and <code>family</code> (deepseek, qwen,
          claude, gpt or gemini): the models it stands for. Without any pet, the app's icon stands in.
        </div>
      </div>
      {error && <div className="info small tone-error">{error}</div>}
      {list.pets.length > 0 && (
        <div className="pet-grid">
          {list.pets.map((pet) => (
            <label key={pet.id} className={`pet-card ${list.default === pet.id ? "chosen" : ""}`}
              title={t("The pet for models of no known family", "其他模型使用的桌宠")}>
              <PetPreview pet={pet} />
              <span>{pet.name}</span>
              <span className="dim small">{FAMILY_LABEL[pet.family] ?? "other models"}</span>
              <span className="small">
                <input type="radio" name="pet-default" checked={list.default === pet.id}
                  onChange={() => void save({ pet_default: pet.id })} />{t(" default", " 默认")}
              </span>
            </label>
          ))}
        </div>
      )}
    </>
  );
}
