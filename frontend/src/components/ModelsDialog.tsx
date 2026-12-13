import { useText } from "../language";
import { useEffect, useState } from "react";
import { api, type ImageServiceView, type ModelSpec, type Preset, type ProbeResult, type ProviderView, type RegistryView, type SkillList, type WebView, type ShareState } from "../api";
import { pollWhileVisible } from "../poll";
import { ask, confirmAction } from "./ConfirmDialog";
import { ROUND, scaledBudget, windowScale } from "../budgets";
import { Codicon } from "./Codicon";
import { Icon } from "./Icon";
import { GeneralSettings, type GeneralSettingsProps } from "./GeneralSettings";
import { ImageSettings } from "./ImageSettings";
import { PetSettings } from "./PetSettings";
import { MemorySettings } from "./MemorySettings";
import { WorktreesPanel } from "./WorktreesPanel";
import { useDialogKeys } from "./dialogFocus";

// Manage the model registry: providers (with their API keys), models, roles, quick tests.
// Keys typed here go to ~/.familiar/secrets.env; the server never sends them back.

/** The pages of the Settings dialog. */
export type SettingsTab = "general" | "models" | "web" | "images" | "devices" | "skills" | "pet" | "memory" | "workspaces";

const TABS: { id: SettingsTab; label: string; chinese: string; icon: string }[] = [
  { id: "general", label: "General", chinese: "常规", icon: "settings" },
  { id: "memory", label: "Memory", chinese: "记忆", icon: "note" },
  { id: "workspaces", label: "Workspaces and snapshots", chinese: "工作区与快照", icon: "repo" },
  { id: "models", label: "Models", chinese: "模型", icon: "hubot" },
  { id: "web", label: "Web", chinese: "网页", icon: "globe" },
  { id: "images", label: "Images", chinese: "图像", icon: "file-media" },
  { id: "devices", label: "Other devices", chinese: "其他设备", icon: "broadcast" },
  { id: "skills", label: "Skills", chinese: "技能", icon: "book" },
  { id: "pet", label: "Desktop pet", chinese: "桌宠", icon: "squirrel" },
];

interface Props {
  onClose: () => void;
  onChanged: () => void;
  onImageSaved: (view: ImageServiceView) => void;
  workDir: string;
  memoryFolder: string;
  /** The page to open on. */
  tab?: SettingsTab;
  /** The General page's settings and how to change them. */
  general: GeneralSettingsProps;
}

const ROLE_HELP: Record<string, string> = {
  main: "does the tasks",
  reviewer: "reads the change when Review is on",
  subagent: "runs sub-tasks (Task)",
  commit_message: "writes commit messages",
  summarizer: "reserved for summaries",
};

function kilo(n: number): string {
  return n >= 1_000_000 ? `${(n / 1_000_000).toFixed(1)}M` : n >= 1000 ? `${Math.round(n / 1000)}K` : String(n);
}

export function ModelsDialog({ onClose, onChanged, onImageSaved, workDir, memoryFolder, tab: initialTab = "general", general }: Props) {
  const t = useText();
  const [tab, setTab] = useState<SettingsTab>(initialTab);
  useEffect(() => setTab(initialTab), [initialTab]);
  const [view, setView] = useState<RegistryView | null>(null);
  const [error, setError] = useState("");
  const [adding, setAdding] = useState(false);

  useEffect(() => {
    api.registry().then(setView).catch((e) => setError(String(e.message ?? e)));
  }, []);

  const apply = async (action: () => Promise<RegistryView>): Promise<boolean> => {
    setError("");
    try {
      setView(await action());
      onChanged();
      return true;
    } catch (e: any) {
      setError(String(e.message ?? e));
      return false;
    }
  };

  const keys = useDialogKeys<HTMLDivElement>(onClose);
  return (
    <div className="modal-backdrop">
      <div className="modal models-dialog settings-dialog" role="dialog" aria-modal="true" aria-labelledby="models-title" {...keys}>
        <div className="modal-head">
          <strong id="models-title">{t("Settings", "设置")}</strong>
          {tab === "models" && <span className="dim small">{view?.path}</span>}
          <div className="spacer" />
          <button className="icon-button" onClick={onClose} aria-label={t("Close", "关闭")}><Icon name="x" /></button>
        </div>
        <div className="settings-layout">
        <div className="settings-tabs settings-nav" role="tablist" aria-orientation="vertical">
          {TABS.map(({ id, icon, label, chinese }) => (
            <button key={id} role="tab" aria-selected={tab === id} className={`settings-tab ${tab === id ? "active" : ""}`}
              onClick={() => setTab(id)}>
              <Codicon name={icon} /> <span>{t(label, chinese)}</span>
            </button>
          ))}
        </div>
        <div className="settings-page">
        {error && <div className="info tone-error">{error}</div>}
        {tab === "general" ? <div className="models-body"><GeneralSettings {...general} /></div>
          : tab === "memory" ? <div className="models-body"><MemorySettings folder={memoryFolder} /></div>
          : tab === "workspaces" ? <div className="models-body"><WorktreesPanel /></div>
          : tab === "web" ? <div className="models-body"><Web /></div>
          : tab === "images" ? <div className="models-body"><ImageSettings onSaved={onImageSaved} /></div>
          : tab === "devices" ? <div className="models-body"><Sharing /></div>
          : tab === "skills" ? <div className="models-body"><Skills workDir={workDir} /></div>
          : tab === "pet" ? <div className="models-body"><PetSettings /></div>
          : !view ? <div className="dim">{t("loading…", "正在加载…")}</div> : (
          <div className="models-body">
            <Roles view={view} apply={apply} />
            <div className="section-title">{t("Providers", "服务商")}</div>
            {view.providers.map((p) => (
              <ProviderCard key={p.name} provider={p} view={view} apply={apply} setError={setError} />
            ))}
            {adding ? (
              <ProviderForm presets={view.presets} onCancel={() => setAdding(false)}
                onSave={async (name, body) => (await apply(() => api.putProvider(name, body))) && setAdding(false)} />
            ) : (
              <button onClick={() => setAdding(true)}><Icon name="plus" size={14} />{t(" Add a provider", " 添加服务商")}</button>
            )}
          </div>
        )}
        </div>
        </div>
      </div>
    </div>
  );
}

// What the model can open for this folder. Read-only on purpose: a skill is a folder of files the
// user (or a repository) owns, and only its one-line description is ever in the prompt.
// Showing this device to the owner's other Tailscale devices: off unless turned on here (docs/devices.md).
function Sharing() {
  const t = useText();
  const [state, setState] = useState<ShareState | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const load = () => api.share().then(setState).catch((e) => setError(String(e.message ?? e)));
    load();
    return pollWhileVisible(load, 3000);
  }, []);
  if (!state) return error ? <div className="info small tone-error">{error}</div> : null;
  const toggle = async () => {
    setBusy(true);
    try {
      setState(await api.setShare(!state.enabled));
      setError("");
    } catch (e: any) {
      setError(String(e.message ?? e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <div className="section-title">{t("Other devices", "其他设备")}</div>
      <p className="small">
        See and follow this device's projects and running tasks from your other computers. The others show up in the
        Projects under <strong>{t("Devices", "设备")}</strong> once they share too.
      </p>
      <ul className="small dim settings-steps">
        <li>Every device needs <strong>Tailscale</strong>, signed in to the same account.</li>
        <li>Turn this on here, on each device you want to see from elsewhere.</li>
        <li>The first time, Windows may ask whether Python may use the network: allow it on private networks,
          or the other devices cannot reach this one.</li>
      </ul>
      <div className="form-grid">
        <label className="wide check">
          <input type="checkbox" checked={state.enabled} disabled={busy} onChange={toggle} />
          Let my other Tailscale devices see this one's projects and sessions
        </label>
        <div className="dim small wide">
          Off by default. When on, Familiar also listens on this device's Tailscale address (port {state.port}), and
          only devices of your own Tailscale account, without tags, get in, and only their Familiar, never a web page.
          They can list projects and sessions and follow a running task; nothing else (no settings, keys or files).
        </div>
        {state.enabled && (
          <div className={`info small wide ${state.listening ? "tone-ok" : "tone-error"}`}>
            {state.listening ? `Listening on ${state.address}:${state.port}` : `Not listening: ${state.error || "starting…"}`}
            {state.watchers.length > 0 && ` · looking now: ${state.watchers.map((w) => w.device + (w.live ? " (live)" : "")).join(", ")}`}
          </div>
        )}
        {error && <div className="info small tone-error wide">{error}</div>}
      </div>
    </>
  );
}

function Skills({ workDir }: { workDir: string }) {
  const t = useText();
  const [list, setList] = useState<SkillList | null>(null);

  useEffect(() => {
    if (!workDir) return;
    api.skills(workDir).then(setList).catch(() => setList(null));
  }, [workDir]);

  if (!list) return null;
  return (
    <>
      <div className="section-title">{t("Skills", "技能")}</div>
      {list.skills.length === 0 ? (
        <div className="dim small">
          None yet. A skill is a folder with a SKILL.md in <span className="mono">{list.user_dir}</span> (every
          project) or <span className="mono">{list.project_dir}</span> (this one). Claude Code's format works.
        </div>
      ) : (
        <table className="model-table">
          <thead><tr><th>{t("name", "名称")}</th><th>{t("from", "来源")}</th><th>{t("what it is for", "用途")}</th></tr></thead>
          <tbody>
            {list.skills.map((s) => (
              <tr key={s.name}>
                <td className="mono" title={s.folder}>{s.name}</td>
                <td className="dim small">{s.source}</td>
                <td className="dim small">{s.description || "-"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <div className="dim small">
        The model sees only these lines; it reads one with the Skill tool when the task needs it. Skills in{" "}
        <span className="mono">{list.user_dir}</span> are copied to the machines you connect to (Machines), so
        tasks there have them too.
      </div>
    </>
  );
}

const SEARCH_LABELS: Record<string, string> = {
  duckduckgo: "DuckDuckGo",
  searxng: "SearXNG",
  brave: "Brave",
  tavily: "Tavily",
  exa: "Exa",
  deepseek: "DeepSeek",
};

const SEARCH_HELP: Record<string, string> = {
  duckduckgo: "no key needed; DuckDuckGo may block a machine it takes for a bot",
  searxng: "your own SearXNG instance (enable format json in its settings.yml)",
  brave: "Brave Search API key",
  tavily: "Tavily API key (also supports WebFetch fallback via Extract)",
  exa: "Exa API key (also supports WebFetch fallback via Contents)",
  deepseek: "DeepSeek Search & Fetch API on the DeepSeek key, US$0.75 per 1,000 calls",
};

const KEY_ENVS: Record<string, string> = {
  brave: "BRAVE_API_KEY",
  tavily: "TAVILY_API_KEY",
  exa: "EXA_API_KEY",
  deepseek: "DEEPSEEK_API_KEY",
};

interface WebProviderDraft {
  backend: string;
  ask: boolean;
  url: string;
  api_key_env: string;
  api_key: string;
  has_key: boolean;
}

// WebSearch and WebFetch: whether the agent has them and the ordered list of search/fetch fallback services.
function Web() {
  const t = useText();
  const [view, setView] = useState<WebView | null>(null);
  const [enabled, setEnabled] = useState(true);
  const [providers, setProviders] = useState<WebProviderDraft[]>([]);
  const [defaultResults, setDefaultResults] = useState(8);
  const [fallbackMin, setFallbackMin] = useState(3);
  const [addChoice, setAddChoice] = useState("");
  const [status, setStatus] = useState<{ tone: string; text: string } | null>(null);

  const load = (v: WebView) => {
    setView(v);
    setEnabled(v.enabled);
    const list = (v.providers ?? []).map((p) => ({
      backend: p.backend,
      ask: p.ask,
      url: p.url,
      api_key_env: p.api_key_env,
      api_key: "",
      has_key: p.has_key,
    }));
    setProviders(list);
    setDefaultResults(v.default_results ?? 8);
    setFallbackMin(v.fallback_min_results ?? 3);
    const used = new Set(list.map((p) => p.backend));
    const next = (v.engines ?? []).find((e) => !used.has(e)) ?? "";
    setAddChoice(next);
  };
  useEffect(() => { api.web().then(load).catch(() => setView(null)); }, []);
  if (!view) return null;

  const maxResults = view.max_results || 10;
  const fetchSet = new Set(view.fetch_backends ?? ["exa", "tavily", "deepseek"]);
  const usedBackends = new Set(providers.map((p) => p.backend));
  const available = (view.engines ?? []).filter((e) => !usedBackends.has(e));
  const chosenAdd = available.includes(addChoice) ? addChoice : (available[0] ?? "");

  const updateProvider = (index: number, patch: Partial<WebProviderDraft>) => {
    setProviders((prev) => prev.map((p, i) => (i === index ? { ...p, ...patch } : p)));
  };
  const moveProvider = (index: number, delta: number) => {
    setProviders((prev) => {
      const target = index + delta;
      if (target < 0 || target >= prev.length) return prev;
      const copy = [...prev];
      [copy[index], copy[target]] = [copy[target], copy[index]];
      return copy;
    });
  };
  const removeProvider = (index: number) => {
    setProviders((prev) => prev.filter((_, i) => i !== index));
  };
  const addProvider = () => {
    if (!chosenAdd) return;
    setProviders((prev) => [
      ...prev,
      {
        backend: chosenAdd,
        ask: chosenAdd === "deepseek" && prev.length > 0,
        url: "",
        api_key_env: "",
        api_key: "",
        has_key: Boolean(view.stored_keys?.[chosenAdd]),
      },
    ]);
  };

  const save = async () => {
    setStatus(null);
    try {
      load(await api.putWeb({
        enabled,
        default_results: defaultResults,
        fallback_min_results: fallbackMin,
        providers: providers.map((p) => ({
          backend: p.backend,
          ask: p.ask,
          url: p.url.trim(),
          api_key_env: p.api_key_env.trim(),
          api_key: p.api_key.trim() || undefined,
        })),
      }));
      setStatus({ tone: "tone-ok", text: t("saved; applies from the next task", "已保存；从下一个任务生效") });
    } catch (e: any) {
      setStatus({ tone: "tone-error", text: String(e.message ?? e) });
    }
  };
  const test = async () => {
    setStatus({ tone: "", text: t("searching…", "正在搜索…") });
    try {
      const { results, note, source } = await api.tryWebSearch("speculative decoding");
      const via = source ? ` via ${source}` : "";
      const tail = note ? ` · ${note}` : "";
      setStatus({
        tone: "tone-ok",
        text: results.length
          ? `works (${results.length}${via}): ${results[0].title} — ${results[0].url}${tail}`
          : `works${via}, but found nothing${tail}`,
      });
    } catch (e: any) {
      setStatus({ tone: "tone-error", text: String(e.message ?? e) });
    }
  };

  return (
    <>
      <div className="section-title">{t("Web", "网页")}</div>
      <div className="form-grid">
        <label>{t("web tools", "网页工具")}
          <select value={enabled ? "on" : "off"} onChange={(e) => setEnabled(e.target.value === "on")}>
            <option value="on">{t("WebSearch and WebFetch", "网页搜索和抓取")}</option>
            <option value="off">{t("none (no internet here)", "关闭（无互联网访问）")}</option>
          </select>
        </label>
        <label title={t("Default number of results WebSearch returns when the model does not specify max_results.", "模型未指定 max_results 时，WebSearch 默认返回的搜索条数。")}>{t("default results", "默认返回条数")}
          <select disabled={!enabled} value={defaultResults} onChange={(e) => setDefaultResults(Number(e.target.value))}>
            {Array.from({ length: maxResults }, (_, i) => i + 1).map((n) => (
              <option key={n} value={n}>{n}</option>
            ))}
          </select>
        </label>
        <label title={t("Continue down the fallback list when merged unique results are fewer than this number (0 = fall back only on error; 1 = error or no results).", "累计去重结果少于该条数时继续尝试下一个兜底服务（0 = 仅报错时兜底；1 = 报错或 0 条时兜底）。")}>{t("fall back below", "结果少于此数时兜底")}
          <select disabled={!enabled} value={fallbackMin} onChange={(e) => setFallbackMin(Number(e.target.value))}>
            <option value={0}>{t("0 (errors only)", "0（仅报错时）")}</option>
            <option value={1}>{t("1 (error or 0 results)", "1（报错或无结果）")}</option>
            {Array.from({ length: Math.max(0, maxResults - 1) }, (_, i) => i + 2).map((n) => (
              <option key={n} value={n}>{n}</option>
            ))}
          </select>
        </label>
        {enabled && (
          <div className="wide web-chain">
            <div className="dim small">
              {t(
                "Priority order: #1 is the primary search service; later ones run in order on failure or too few results. Exa, Tavily and DeepSeek also fall back for failed or JS-only WebFetch pages.",
                "搜索与兜底顺序：第 1 个为默认搜索，失败或结果不足时按顺序尝试后续服务。Exa、Tavily 和 DeepSeek 也会在网页直抓失败或纯 JS 页面时依次兜底。"
              )}
            </div>
            {providers.length === 0 ? (
              <div className="dim small">{t("WebSearch is off (WebFetch still reads URLs). Add a service below to enable search.", "WebSearch 已关闭（WebFetch 仍可抓取网页）。在下方添加服务以启用搜索。")}</div>
            ) : providers.map((item, idx) => {
              const keyEnv = item.api_key_env || KEY_ENVS[item.backend] || "";
              const supportsFetch = fetchSet.has(item.backend);
              return (
                <div className="web-chain-row" key={item.backend}>
                  <div className="web-chain-head">
                    <span className={`chip ${idx === 0 ? "cloud" : ""}`}>
                      {idx === 0 ? t("#1 Primary", "#1 默认") : t(`#${idx + 1} Fallback`, `#${idx + 1} 兜底`)}
                    </span>
                    <strong className="mono">{SEARCH_LABELS[item.backend] ?? item.backend}</strong>
                    {supportsFetch && <span className="chip" title={t("Also falls back for WebFetch on failed or JS-only pages", "网页直抓失败或纯 JS 页时也可用它兜底")}>fetch</span>}
                    {keyEnv && (
                      <span className={`chip ${item.has_key || item.api_key.trim() ? "ok" : "warn"}`}>
                        {item.has_key || item.api_key.trim() ? t("key set", "已有密钥") : t("no key", "缺少密钥")}
                      </span>
                    )}
                    <span className="spacer" />
                    <label className="web-ask" title={t("Ask you once per task before using this service (skipped in unattended runs and --yes).", "每个任务首次使用前弹窗确认（无人值守和 --yes 下自动跳过）。")}>
                      <input type="checkbox" checked={item.ask} onChange={(e) => updateProvider(idx, { ask: e.target.checked })} />
                      <span>{t("ask first", "先问我")}</span>
                    </label>
                    <button type="button" disabled={idx === 0} title={t("Move up", "上移")} onClick={() => moveProvider(idx, -1)}>↑</button>
                    <button type="button" disabled={idx === providers.length - 1} title={t("Move down", "下移")} onClick={() => moveProvider(idx, 1)}>↓</button>
                    <button type="button" title={t("Remove", "移除")} onClick={() => removeProvider(idx)}>×</button>
                  </div>
                  <div className="web-chain-body">
                    {item.backend === "searxng" && (
                      <input value={item.url} placeholder="http://127.0.0.1:8888"
                        onChange={(e) => updateProvider(idx, { url: e.target.value })} />
                    )}
                    {keyEnv && (
                      <input type="password" autoComplete="off" value={item.api_key}
                        placeholder={item.has_key ? t("stored — leave empty to keep", "已保存 — 留空保持不变") : `stored as ${keyEnv}`}
                        onChange={(e) => updateProvider(idx, { api_key: e.target.value })} />
                    )}
                    <span className="dim small">{SEARCH_HELP[item.backend]}</span>
                  </div>
                </div>
              );
            })}
            {available.length > 0 && (
              <div className="web-chain-add">
                <select value={chosenAdd} onChange={(e) => setAddChoice(e.target.value)}>
                  {available.map((b) => (
                    <option key={b} value={b}>{SEARCH_LABELS[b] ?? b}</option>
                  ))}
                </select>
                <button type="button" onClick={addProvider}>{t("+ Add service", "+ 添加服务")}</button>
              </div>
            )}
          </div>
        )}
        <div className="wide row-actions">
          <button onClick={save}>{t("Save", "保存")}</button>
          {view.enabled && view.providers.length > 0 && <button onClick={test}>{t("Try a search", "试搜")}</button>}
        </div>
      </div>
      {status && <div className={`info small ${status.tone}`}>{status.text}</div>}
    </>
  );
}

function Roles({ view, apply }: { view: RegistryView; apply: (a: () => Promise<RegistryView>) => Promise<boolean> }) {
  const t = useText();
  const names = Array.from(new Set([...view.role_names, ...Object.keys(view.roles)]));
  const set = (role: string, model: string, thinking: boolean | null) =>
    apply(() => api.putRoles({ [role]: model ? { model, thinking } : null }));
  return (
    <div className="roles">
      <div className="section-title">{t("Roles", "角色")}</div>
      {names.map((role) => {
        const current = view.roles[role];
        const helper = (view.helper_roles ?? []).includes(role);
        return (
          <div key={role} className="role-row">
            <span className="role-name">{role}<span className="dim small"> {ROLE_HELP[role] ?? ""}</span></span>
            <select value={current?.model ?? ""} onChange={(e) => set(role, e.target.value, current?.thinking ?? null)}>
              {role !== "main" && (
                <option value="">{helper ? "(not set: the task's model if it is local, else main)" : "(not set: uses main)"}</option>
              )}
              {helper && view.task_label && <option value={view.task_label}>{t("the task's own model (local or cloud)", "使用任务自身的模型（本地或云端）")}</option>}
              <option value={view.auto_label}>
                {t("whatever the server has loaded", "使用服务器已加载的模型")}{view.auto_model ? ` → ${view.auto_model}` : " (nothing loaded)"}
              </option>
              {view.models.map((m) => <option key={m.name} value={m.name}>{m.name}{m.local ? "" : " · cloud"}</option>)}
            </select>
            <select value={current?.thinking == null ? "" : current.thinking ? "on" : "off"} disabled={!current}
              onChange={(e) => set(role, current!.model, e.target.value === "" ? null : e.target.value === "on")}>
              <option value="">{t("thinking: default", "思考：默认")}</option>
              <option value="on">{t("thinking: on", "思考：开启")}</option>
              <option value="off">{t("thinking: off", "思考：关闭")}</option>
            </select>
          </div>
        );
      })}
    </div>
  );
}

function ProviderCard({ provider, view, apply, setError }: {
  provider: ProviderView;
  view: RegistryView;
  apply: (a: () => Promise<RegistryView>) => Promise<boolean>;
  setError: (e: string) => void;
}) {
  const t = useText();
  const [editing, setEditing] = useState(false);
  const [found, setFound] = useState<ModelSpec[] | null>(null);
  const [finding, setFinding] = useState(false);
  const [editingModel, setEditingModel] = useState<ModelSpec | null>(null);
  /** The models not added yet stay folded under one line until asked for: a cloud provider lists dozens. */
  const [unfolded, setUnfolded] = useState(false);
  const [filter, setFilter] = useState("");
  const models = view.models.filter((m) => m.provider === provider.name);

  const discover = async (quiet = false) => {
    setFinding(true);
    if (!quiet) setError("");
    try {
      setFound((await api.discover(provider.name)).models);
    } catch (e: any) {
      if (!quiet) setError(String(e.message ?? e)); // a local server that is off should not shout
    } finally {
      setFinding(false);
    }
  };

  // Listing models is a plain GET on every provider we support (Gemini's native
  // list does not touch the generation quota either), so the list is refreshed as
  // soon as the dialog opens: a newly downloaded local model, or the catalogue of
  // a cloud service you just pasted a key for, is there without clicking anything.
  // A cloud provider with no key yet is not asked -- it could only fail.
  useEffect(() => {
    if (provider.local || provider.has_key) discover(true);
  }, [provider.name, provider.has_key]); // eslint-disable-line react-hooks/exhaustive-deps

  const remove = async () => {
    const answer = await ask({
      title: `Remove the provider ${provider.name}?`,
      message: `Its ${models.length} model${models.length === 1 ? "" : "s"} go with it.`,
      option: provider.has_key ? { label: `Also delete the stored API key ${provider.api_key_env}` } : undefined,
      confirmLabel: "Remove", danger: true,
    });
    if (answer.ok) await apply(() => api.deleteProvider(provider.name, answer.option));
  };

  return (
    <div className="provider-card">
      <div className="provider-head">
        <strong>{provider.name}</strong>
        <span className={`chip ${provider.local ? "muted" : "cloud"}`}>{provider.local ? "local" : "cloud"}</span>
        <span className="dim small provider-url" title={provider.base_url}>{provider.base_url}</span>
        {provider.api_key_env && (
          <span className={`chip ${provider.has_key ? "ok" : "warn"}`} title={`key variable ${provider.api_key_env}`}>
            {provider.has_key ? "key set" : "no key"}
          </span>
        )}
        <div className="spacer" />
        <button onClick={() => discover()} disabled={finding}><Icon name="refresh" size={14} /> {finding ? "Looking…" : "Find models"}</button>
        <button onClick={() => setEditing(!editing)}>{t("Edit", "编辑")}</button>
        <button className="danger" onClick={remove}><Icon name="trash" size={14} /></button>
      </div>
      {editing && (
        <ProviderForm presets={view.presets} provider={provider} onCancel={() => setEditing(false)}
          onSave={async (name, body) => (await apply(() => api.putProvider(name, body))) && setEditing(false)} />
      )}
      {models.length > 0 && (
        <table className="model-table">
          <thead>
            <tr><th>{t("model", "模型")}</th><th>{t("context", "上下文")}</th><th>{t("sees images", "支持图像")}</th><th title={t("the agent may move a task to this model with set_model", "允许助手通过 set_model 切换到此模型")}>{t("agent may switch", "允许切换")}</th><th>{t("thinking", "思考")}</th><th /></tr>
          </thead>
          <tbody>
            {models.map((m) => (
              <ModelRow key={m.name} model={m} apply={apply} onEdit={() => setEditingModel(editingModel?.name === m.name ? null : m)}
                editing={editingModel?.name === m.name} onCancelEdit={() => setEditingModel(null)} view={view}
                loaded={found?.some((f) => f.model_id === m.model_id && f.loaded) ?? false} />
            ))}
          </tbody>
        </table>
      )}
      {found && (() => {
        const known = (m: ModelSpec) => models.find((x) => x.model_id === m.model_id);
        // What the endpoint knows better than the registry: vision, and the context it is loaded with.
        const stale = found.filter((m) => {
          const k = known(m);
          return k && ((m.vision && !k.vision) || (m.context_length && m.context_length !== k.context_length));
        });
        const fresh = found.filter((m) => !known(m));
        const wanted = filter.trim().toLowerCase();
        const shown = wanted ? fresh.filter((m) => m.model_id.toLowerCase().includes(wanted)) : fresh;
        const row = (m: ModelSpec) => {
          const k = known(m);
          const save = { ...m, registered: undefined, loaded: undefined, local: undefined };
          return (
            <div key={m.model_id} className={`discovered-row ${k ? "stale" : "new"}`}>
              <span>{m.model_id}</span>
              <span className="dim small">{kilo(m.context_length)}{t(" context", " 上下文")}{m.vision ? t(" · sees images", " · 支持图像") : ""}{m.loaded ? t(" · loaded", " · 已加载") : ""}</span>
              <div className="spacer" />
              {k ? (
                <button onClick={() => apply(() => api.putModel(k.name, { context_length: m.context_length, vision: m.vision || k.vision }))}>
                  <Icon name="refresh" size={14} />{t(" Update ", " 更新 ")}{k.context_length !== m.context_length ? `context to ${kilo(m.context_length)}` : "to sees images"}
                </button>
              ) : (
                <button onClick={() => apply(() => api.putModel(m.name, save))}><Icon name="plus" size={14} />{t(" Add", " 添加")}</button>
              )}
            </div>
          );
        };
        const count = <>{found.length}{t(" chat model(s) at this provider", " 个聊天模型")}{provider.local ? "" : t(" (listing costs no quota)", "（列出不消耗额度）")}</>;
        return (
          <div className="discovered">
            {fresh.length ? (
              <button className="discovered-toggle" aria-expanded={unfolded} onClick={() => setUnfolded(!unfolded)}>
                <Codicon name={unfolded ? "chevron-down" : "chevron-right"} />
                <span className="dim small">{count}{t(` · ${fresh.length} not added`, ` · ${fresh.length} 个未添加`)}</span>
              </button>
            ) : (
              <div className="dim small">{count} · {t("all of them are registered", "已全部添加")}</div>
            )}
            {stale.map(row)}
            {unfolded && fresh.length > 0 && (
              <>
                {fresh.length > 8 && (
                  <input className="discovered-filter" value={filter} onChange={(e) => setFilter(e.target.value)} autoFocus
                    placeholder={t("Filter models…", "筛选模型…")} aria-label={t("Filter models", "筛选模型")} />
                )}
                {shown.map(row)}
                {wanted && !shown.length && <div className="dim small">{t("No model matches.", "没有匹配的模型。")}</div>}
              </>
            )}
          </div>
        );
      })()}
    </div>
  );
}

function ModelRow({ model, apply, onEdit, editing, onCancelEdit, view, loaded }: {
  model: ModelSpec;
  apply: (a: () => Promise<RegistryView>) => Promise<boolean>;
  onEdit: () => void;
  editing: boolean;
  onCancelEdit: () => void;
  view: RegistryView;
  /** The server has it in memory right now (asked when the dialog opened). */
  loaded: boolean;
}) {
  const t = useText();
  const [results, setResults] = useState<ProbeResult[] | null>(null);
  const [testing, setTesting] = useState(false);
  const [testError, setTestError] = useState("");
  const usedBy = Object.entries(view.roles).filter(([, r]) => r.model === model.name).map(([name]) => name);

  const test = async () => {
    const cost = model.vision ? "2 requests" : "1 request";
    if (!model.local && !await confirmAction({
      title: `Test ${model.name}?`, message: `This sends ${cost} to a cloud service, which counts against its quota.`,
      confirmLabel: "Test",
    })) return;
    setTesting(true);
    setTestError("");
    setResults(null);
    try {
      setResults((await api.testModel(model.name)).results);
    } catch (e: any) {
      setTestError(String(e.message ?? e));
    } finally {
      setTesting(false);
    }
  };

  const toggle = (field: "vision" | "switchable") => apply(() => api.putModel(model.name, { [field]: !model[field] }));

  return (
    <>
      <tr>
        <td>
          <div className="model-name">{model.name}{loaded && <span className="chip ok" title={t("the server has this model loaded", "服务器已加载该模型")}>{t("loaded", "已加载")}</span>}</div>
          {model.model_id !== model.name && <div className="dim small">{model.model_id}</div>}
          {usedBy.length > 0 && <div className="dim small">{t("role: ", "角色： ")}{usedBy.join(", ")}</div>}
        </td>
        <td>{kilo(model.context_length)}</td>
        <td><input type="checkbox" checked={model.vision} onChange={() => toggle("vision")} aria-label={t("sees images", "支持图像")} /></td>
        <td><input type="checkbox" checked={model.switchable} onChange={() => toggle("switchable")} aria-label={t("agent may switch", "允许切换")} /></td>
        <td>{model.thinking}</td>
        <td className="row-actions">
          <button onClick={test} disabled={testing}>{testing ? "Testing…" : "Test"}</button>
          <button onClick={onEdit}>{t("Edit", "编辑")}</button>
          <button className="danger" disabled={usedBy.length > 0} title={usedBy.length ? "used by a role" : "remove"}
            onClick={async () => await confirmAction({
              title: `Remove ${model.name}?`, message: "It is taken out of the model list; the server keeps its files.",
              confirmLabel: "Remove", danger: true,
            }) && apply(() => api.deleteModel(model.name))}>
            <Icon name="trash" size={14} />
          </button>
        </td>
      </tr>
      {(results || testError) && (
        <tr><td colSpan={6}>
          <div className="probe-results">
            {testError && <span className="info tone-error">{testError}</span>}
            {results?.map((r) => (
              <span key={r.name} className={`info ${r.ok ? "tone-ok" : "tone-error"}`}>{r.ok ? "✓" : "✗"} {r.name}: {r.detail}</span>
            ))}
          </div>
        </td></tr>
      )}
      {editing && (
        <tr><td colSpan={6}>
          <ModelForm model={model} onCancel={onCancelEdit}
            onSave={async (body) => (await apply(() => api.putModel(model.name, body))) && onCancelEdit()} />
        </td></tr>
      )}
    </>
  );
}

function ModelForm({ model, onSave, onCancel }: { model: ModelSpec; onSave: (body: Partial<ModelSpec>) => void; onCancel: () => void }) {
  const t = useText();
  const [form, setForm] = useState({
    model_id: model.model_id, context_length: String(model.context_length), max_output_tokens: String(model.max_output_tokens), max_output_tokens_first: String(model.max_output_tokens_first ?? 0), max_thinking_tokens: String(model.max_thinking_tokens ?? 0), max_subtask_context: String(model.max_subtask_context ?? 0), max_parallel_subtasks: String(model.max_parallel_subtasks ?? 1),
    continue_at: String(model.continue_at), thinking: model.thinking, thinking_off: JSON.stringify(model.thinking_off),
    extra_params: JSON.stringify(model.extra_params ?? {}),
    mode_params: JSON.stringify(model.mode_params ?? {}),
    effort_levels: JSON.stringify(model.effort_levels ?? {}), default_effort: model.default_effort ?? "",
    price_input: String(model.price_input ?? 0), price_output: String(model.price_output ?? 0), price_cached: String(model.price_cached ?? 0),
    notes: model.notes, display_name: model.display_name ?? "", guidance: model.guidance ?? "",
  });
  const [error, setError] = useState("");
  const field = (key: keyof typeof form) => ({ value: form[key], onChange: (e: { target: { value: string } }) => setForm({ ...form, [key]: e.target.value }) });
  // What a budget becomes at the window above (models/window.py): the number typed is not the one sent.
  const effective = (key: "max_output_tokens" | "max_output_tokens_first" | "max_thinking_tokens", scales = true) => {
    const value = Number(form[key]) || 0;
    const context = Number(form.context_length) || 0;
    const actual = scales ? scaledBudget(value, context) : value;
    if (value <= 0 || actual === value) return null;
    return (
      <span className="effective"
        title={`At a ${context.toLocaleString()}-token window budgets are ×${windowScale(context).toFixed(2)}, rounded to ${ROUND}`}>
        → {actual.toLocaleString()}{t(" at this window", " 当前窗口")}
      </span>
    );
  };

  const save = () => {
    let thinkingOff: Record<string, unknown>;
    let extraParams: Record<string, unknown>;
    let modeParams: Record<string, Record<string, unknown>>;
    let effortLevels: Record<string, Record<string, unknown>>;
    try {
      effortLevels = JSON.parse(form.effort_levels || "{}");
      if (!effortLevels || Array.isArray(effortLevels) || typeof effortLevels !== "object"
          || Object.entries(effortLevels).some(([name, params]) => !name || !params || Array.isArray(params) || typeof params !== "object")) {
        throw new Error("invalid mapping");
      }
      if (form.default_effort && !Object.hasOwn(effortLevels, form.default_effort)) throw new Error("invalid default");
    } catch {
      setError("Effort levels must be a JSON object mapping level names to request parameters; default must name a level.");
      return;
    }
    try {
      thinkingOff = form.thinking_off.trim() ? JSON.parse(form.thinking_off) : {};
    } catch {
      setError("thinking off must be JSON, e.g. {\"reasoning_effort\": \"none\"}");
      return;
    }
    try {
      extraParams = form.extra_params.trim() ? JSON.parse(form.extra_params) : {};
    } catch {
      setError("request params must be JSON, e.g. {\"temperature\": 1.0, \"top_k\": 20}");
      return;
    }
    try {
      modeParams = form.mode_params.trim() ? JSON.parse(form.mode_params) : {};
    } catch {
      setError("request params by mode must be JSON, e.g. {\"write\": {\"temperature\": 1.0}}");
      return;
    }
    onSave({
      model_id: form.model_id.trim(), context_length: Number(form.context_length), max_output_tokens: Number(form.max_output_tokens), max_output_tokens_first: Number(form.max_output_tokens_first) || 0, max_thinking_tokens: Number(form.max_thinking_tokens) || 0, max_subtask_context: Number(form.max_subtask_context) || 0, max_parallel_subtasks: Math.max(1, Number(form.max_parallel_subtasks) || 1),
      continue_at: Number(form.continue_at), thinking: form.thinking as ModelSpec["thinking"], thinking_off: thinkingOff,
      extra_params: extraParams, mode_params: modeParams,
      effort_levels: effortLevels, default_effort: form.default_effort.trim(),
      price_input: Number(form.price_input) || 0, price_output: Number(form.price_output) || 0, price_cached: Number(form.price_cached) || 0, notes: form.notes,
      display_name: form.display_name.trim(), guidance: form.guidance as ModelSpec["guidance"],
    });
  };

  return (
    <div className="form-grid">
      <label>{t("model id", "模型 ID")}<input {...field("model_id")} /></label>
      <label title="Shown in the status bar instead of the name, e.g. qwen3.8 27b iq3xxs for a long LM Studio id. Menus and settings keep the full name. Empty: the name.">
        {t("short name (status bar)", "简称（状态栏）")}<input placeholder={model.name} {...field("display_name")} />
      </label>
      <label>{t("default thinking effort", "默认思考强度")}<input {...field("default_effort")} /></label>
      <label className="wide" title="JSON mapping of level names to request parameters. Empty keeps legacy thinking compatibility or known service presets.">{t("thinking effort levels (JSON)", "思考强度级别（JSON）")}<textarea rows={3} {...field("effort_levels")} /></label>
      <label>{t("context window (tokens)", "上下文窗口（token）")}<input type="number" {...field("context_length")} /></label>
      <div className="wide dim small">
        The token budgets below suit a window of up to 100K. A larger window (as loaded on the server, read at
        every task) scales them up in proportion, at most fourfold: a local model's output cap, the thinking
        limit, the handoff notes and a local sub-agent's default window. A cloud model's output cap is the
        service's own and is not raised.
      </div>
      <label title="Output cap sent with every step. 0 = none sent, the service's own limit applies (a cloud model that does not report its limit is added with 0)">{t("max output tokens", "最大输出 token")}<input type="number" {...field("max_output_tokens")} />{effective("max_output_tokens", !!model.local)}</label>
      <label title="Cap for the first step of a session, where the model reads the task and plans the whole job; a thinking model needs more room there. 0 = the same as max output tokens">{t("first step output tokens", "首步输出 token")}<input type="number" step="1024" {...field("max_output_tokens_first")} />{effective("max_output_tokens_first", !!model.local)}</label>
      <label title="How far the model may think in one reply before the reply is stopped and the step retried, counted while it streams. The output budget above has to hold the largest file the model writes in one call, which is far more room than thinking needs. 0 = only the output budget bounds it">{t("thinking limit (tokens)", "思考上限（token）")}<input type="number" step="100" {...field("max_thinking_tokens")} />{effective("max_thinking_tokens")}</label>
      <label title="Largest window a sub-agent of a task on this model gets. 0 = 32,768 on a local server (its memory holds the caller and the sub-agent at once) and 131,072 for a cloud model; raise it where a local KV cache is much larger">{t("sub-agent context", "子助手上下文")}<input type="number" step="1024" {...field("max_subtask_context")} /></label>
      <label title="Read-only sub-agents that may run at the same time. 1 = one after another; more only helps a server that gains throughput from parallel requests, and stay below its slot count">{t("parallel sub-agents", "并行子助手")}<input type="number" min="1" {...field("max_parallel_subtasks")} /></label>
      <label title={t("share of the window after which a fresh session continues", "达到窗口占用比例后切换到新会话续跑")}>{t("hand off at", "交接阈值")}<input type="number" step="0.05" {...field("continue_at")} /></label>
      <label>{t("thinking", "思考")}
        <select {...field("thinking")}>
          <option value="toggle">{t("can be switched off", "可关闭")}</option>
          <option value="always">{t("always thinks", "总是思考")}</option>
          <option value="never">{t("never thinks", "从不思考")}</option>
        </select>
      </label>
      <label title="How firmly the harness holds this model to its rules: strict refuses more (local models), standard reminds more (cloud models), light only reminds. Changes what the harness does, never the prompt.">{t("guidance", "约束档位")}
        <select {...field("guidance")}>
          <option value="">{t("by where it runs", "按运行位置")}</option>
          <option value="strict">strict</option>
          <option value="standard">standard</option>
          <option value="light">light</option>
        </select>
      </label>
      <label className="wide" title='Sent with every request to this model: sampling above all. Left empty, the server decides -- and a server that defaults to greedy decoding makes a thinking model repeat itself until it runs out of budget. Qwen3.8 asks for {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0} while thinking. What you leave out is not sent.'>{t("request params (sampling; empty = the server's own)", "请求参数（采样，留空使用服务端默认值）")}<input {...field("extra_params")} /></label>
      <label className="wide" title='Merged over the params above for tasks in Write or Chat mode only, and under the thinking effort. Keys: write, chat. Example: {"write": {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0}}'>{t("request params by mode (JSON: write, chat)", "按模式的请求参数（JSON：write、chat）")}<input {...field("mode_params")} /></label>
      <label className="wide" title='Merged on top of the params above when thinking is off, so each mode can have its own sampling. Qwen3.8 without thinking: {"reasoning_effort": "none", "temperature": 0.7, "top_p": 0.8, "presence_penalty": 1.5}'>{t("request params to switch thinking off", "关闭思考时的请求参数")}<input {...field("thinking_off")} /></label>
      <label title="USD per million input tokens; leave 0 for a local model">{t("price in ($/M tokens)", "输入价格（美元／百万 token）")}<input type="number" step="0.01" {...field("price_input")} /></label>
      <label title="USD per million output tokens">{t("price out ($/M tokens)", "输出价格（美元／百万 token）")}<input type="number" step="0.01" {...field("price_output")} /></label>
      <label title="USD per million input tokens the server read from its prompt cache; 0 = the same as price in">{t("price cached in ($/M tokens)", "缓存输入价格（美元／百万 token）")}<input type="number" step="0.001" {...field("price_cached")} /></label>
      <label className="wide">{t("notes (shown to the agent in set_model: say when to use it)", "备注（供助手在 set_model 中判断何时使用）")}<input {...field("notes")} /></label>
      {error && <div className="info tone-error wide">{error}</div>}
      <div className="modal-actions wide">
        <div className="spacer" />
        <button onClick={onCancel}>{t("Cancel", "取消")}</button>
        <button className="primary" onClick={save}>{t("Save", "保存")}</button>
      </div>
    </div>
  );
}

function ProviderForm({ presets, provider, onSave, onCancel }: {
  presets: Preset[];
  provider?: ProviderView;
  onSave: (name: string, body: Record<string, unknown>) => void;
  onCancel: () => void;
}) {
  const t = useText();
  const [preset, setPreset] = useState<Preset | null>(null);
  const [form, setForm] = useState({
    name: provider?.name ?? "", base_url: provider?.base_url ?? "", api_key: "", api_key_env: provider?.api_key_env ?? "",
    max_concurrency: String(provider?.max_concurrency ?? 2), where: provider ? (provider.local ? "local" : "cloud") : "auto",
  });
  const field = (key: keyof typeof form) => ({ value: form[key], onChange: (e: { target: { value: string } }) => setForm({ ...form, [key]: e.target.value }) });

  const choose = (id: string) => {
    const p = presets.find((x) => x.id === id) ?? null;
    setPreset(p);
    if (p) {
      setForm({
        ...form, name: form.name || p.id, base_url: p.base_url, api_key_env: p.api_key_env,
        max_concurrency: String(p.max_concurrency),
      });
    }
  };

  const save = () => {
    const body: Record<string, unknown> = {
      base_url: form.base_url.trim(), api_key_env: form.api_key_env.trim(), max_concurrency: Number(form.max_concurrency) || 1,
      discovery: preset?.discovery ?? provider?.discovery ?? "auto",
    };
    if (form.api_key.trim()) body.api_key = form.api_key.trim();
    if (form.where !== "auto") body.local = form.where === "local";
    else if (provider) body.local = null;
    onSave(form.name.trim(), body);
  };

  return (
    <div className="form-grid provider-form">
      {!provider && (
        <label className="wide">{t("service", "服务")}
          <select value={preset?.id ?? ""} onChange={(e) => choose(e.target.value)}>
            <option value="">{t("choose…", "请选择…")}</option>
            {presets.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
          </select>
        </label>
      )}
      {preset?.note && <div className="dim small wide">{preset.note}</div>}
      <label>{t("name", "名称")}<input {...field("name")} disabled={!!provider} placeholder="e.g. gemini" /></label>
      <label>{t("base URL", "基础 URL")}<input {...field("base_url")} placeholder="http://host:1234/v1" /></label>
      <label>{t("API key", "API 密钥")}
        <input type="password" autoComplete="off" {...field("api_key")}
          placeholder={provider?.has_key ? "stored — leave empty to keep" : "not needed for local servers"} />
      </label>
      <label>{t("key variable", "密钥变量")}<input {...field("api_key_env")} placeholder="e.g. GEMINI_API_KEY" /></label>
      <label>{t("parallel requests", "并行请求")}<input type="number" min={1} {...field("max_concurrency")} /></label>
      <label>{t("where it runs", "运行位置")}
        <select {...field("where")}>
          <option value="auto">{t("guess from the URL", "根据 URL 判断")}</option>
          <option value="local">{t("local (this computer or network)", "本地（此电脑或局域网）")}</option>
          <option value="cloud">{t("cloud", "云端")}</option>
        </select>
      </label>
      <div className="dim small wide">
        Keys are saved in ~/.familiar/secrets.env on this computer (models.yaml only names the variable).
        {preset?.key_url && <>{t(" Get a key at ", " 在这里获取密钥 ")}<span className="mono">{preset.key_url}</span>.</>}
      </div>
      <div className="modal-actions wide">
        <div className="spacer" />
        <button onClick={onCancel}>{t("Cancel", "取消")}</button>
        <button className="primary" onClick={save} disabled={!form.name.trim() || !form.base_url.trim()}>{t("Save", "保存")}</button>
      </div>
    </div>
  );
}
