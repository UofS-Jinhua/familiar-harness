import { useEffect, useRef, useState } from "react";
import { api, type ChatRecord, type DeviceInfo, type ProjectsView } from "../api";
import { Codicon } from "./Codicon";
import { basename } from "./ProjectMenu";
import { RowSash } from "./Sash";
import { useText } from "../language";

const REFRESH_MS = 10_000;
export const DEVICES_HEIGHT = 220; // the expanded pane's default height, in pixels
const MIN_HEIGHT = 90;

/**
 * What the section last knew, kept outside the components: the side bar unmounts the Chats view when another
 * view is shown, and coming back must show the devices, projects and folds as they were (then refresh them),
 * not an empty section that fills in ten seconds later.
 */
const cache = {
  devices: null as DeviceInfo[] | null,
  error: "",
  expanded: new Set<string>(), // device addresses
  trees: new Map<string, ProjectsView>(),
  projects: new Map<string, boolean>(), // "<address>\n<folder>" -> expanded
};

export interface RemoteChat {
  address: string;
  device: string;
  folder: string;
  chatId: string;
  title: string;
}

/**
 * The Projects view's Devices pane, docked at the bottom of the side bar like VS Code's lower panes: the owner's
 * other Tailscale devices whose Familiar shares, their projects and chats, and which of them is running.
 * Everything comes through this window's server (docs/devices.md). Folded, it is one row and asks nothing:
 * every listing has the server run `tailscale status` and knock on each online device.
 */
export function DevicesSection({ open: openChat, active, onSettings, folded, onFold, height, onHeight }: {
  open: (chat: RemoteChat) => void;
  /** Open Settings at Other devices (to share this device). */
  onSettings: () => void;
  /** The remote chat shown in the main area, if any. */
  active: RemoteChat | null;
  folded: boolean;
  onFold: (folded: boolean) => void;
  /** The expanded pane's height in pixels; *onHeight* stores a new one. */
  height: number;
  onHeight: (height: number) => void;
}) {
  const t = useText();
  const [devices, setDevices] = useState<DeviceInfo[] | null>(cache.devices);
  const [error, setError] = useState(cache.error);
  const [dragged, setDragged] = useState<number | null>(null);
  const pane = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (folded) return;
    const load = () => api.devices()
      .then((r) => { cache.devices = r.devices; cache.error = r.error; setDevices(r.devices); setError(r.error); })
      .catch((e) => { cache.error = String(e.message ?? e); setError(cache.error); });
    load();
    const timer = setInterval(load, REFRESH_MS);
    return () => clearInterval(timer);
  }, [folded]);
  const sharing = (devices ?? []).filter((d) => d.sharing);
  const silent = (devices ?? []).filter((d) => !d.sharing);
  const shown = dragged ?? height;
  // Leave the projects above at least this much of the column.
  const room = () => (pane.current?.parentElement?.clientHeight ?? 600) - 140;
  return (
    <div ref={pane} className={`devices-section ${folded ? "folded" : ""}`} role="group" aria-label={t("Other devices", "其他设备")}
      style={folded ? undefined : { height: Math.max(MIN_HEIGHT, Math.min(shown, Math.max(MIN_HEIGHT, room()))) }}>
      {!folded && (
        <RowSash height={shown} min={MIN_HEIGHT} max={room} onHeight={setDragged}
          onDone={(h) => { setDragged(null); onHeight(h); }} onReset={() => { setDragged(null); onHeight(DEVICES_HEIGHT); }} />
      )}
      <div className="list-row project-row devices-head" role="button" tabIndex={0} aria-expanded={!folded}
        title={folded ? t("Show your other devices (lists them through Tailscale while open)", "显示你的其他设备（展开期间通过 Tailscale 列出）") : t("Fold: one row, and nothing is asked of Tailscale", "收起成一行，不再向 Tailscale 查询")}
        onClick={() => onFold(!folded)} onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && onFold(!folded)}>
        <Codicon name={folded ? "chevron-up" : "chevron-down"} />
        <Codicon name="remote-explorer" className="project-icon" />
        <span className="devices-title">{t("Devices", "设备")}</span>
        {!folded && sharing.some((d) => d.busy) && <span className="project-running"><Codicon name="loading" spin /> {t("running", "运行中")}</span>}
      </div>
      {!folded && (
        <div className="devices-body">
          {error && <div className="view-empty small">{error}</div>}
          {devices !== null && !error && sharing.length === 0 && (
            <div className="view-empty small">
              {silent.length
                ? t(`${silent.map((d) => d.name).join(", ")} ${silent.length === 1 ? "is" : "are"} online but not sharing.`, `${silent.map((d) => d.name).join("、")} 在线，但没有开启共享。`)
                : t("None of your other Tailscale devices is online.", "你的其他 Tailscale 设备都不在线。")}{" "}
              {t("On a device, turn on Settings → Other devices to see it here.", "在那台设备上打开 设置 → 其他设备，它就会出现在这里。")}{" "}
              <button className="link-button" onClick={onSettings}>{t("Share this device…", "共享这台设备…")}</button>
            </div>
          )}
          {sharing.map((device) => <DeviceGroup key={device.address} device={device} open={openChat} active={active} />)}
        </div>
      )}
    </div>
  );
}

function DeviceGroup({ device, open, active }: { device: DeviceInfo; open: (chat: RemoteChat) => void; active: RemoteChat | null }) {
  const t = useText();
  const [expanded, expand] = useState(cache.expanded.has(device.address));
  const setExpanded = (value: boolean) => {
    if (value) cache.expanded.add(device.address);
    else cache.expanded.delete(device.address);
    expand(value);
  };
  const [tree, setTree] = useState<ProjectsView | null>(cache.trees.get(device.address) ?? null);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!expanded) return;
    const load = () => api.deviceProjects(device.address)
      .then((t) => { cache.trees.set(device.address, t); setTree(t); setError(""); })
      .catch((e) => setError(String(e.message ?? e)));
    load();
    const timer = setInterval(load, REFRESH_MS);
    return () => clearInterval(timer);
  }, [expanded, device.address]);
  const projects = tree ? [...tree.projects, ...(tree.scratch?.chats?.length ? [tree.scratch] : [])] : [];
  return (
    <div className="project-group device-group" role="treeitem" aria-expanded={expanded}>
      <div className="list-row project-row" role="button" tabIndex={0} title={`${device.name} · ${device.address}`}
        onClick={() => setExpanded(!expanded)} onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && setExpanded(!expanded)}>
        <Codicon name={expanded ? "chevron-down" : "chevron-right"} />
        <Codicon name="device-desktop" className="project-icon" />
        <span className="project-name">{device.name}</span>
        {device.busy && <span className="project-running"><Codicon name="loading" spin /> {t("running", "运行中")}</span>}
      </div>
      {expanded && (
        <div role="group">
          {error && <div className="view-empty small">{error}</div>}
          {tree === null && !error && <div className="view-empty small">{t("Loading…", "正在加载…")}</div>}
          {projects.map((project) => (
            <RemoteProject key={project.path} device={device} path={project.path} chats={project.chats} open={open} active={active} />
          ))}
        </div>
      )}
    </div>
  );
}

function RemoteProject({ device, path, chats, open, active }: {
  device: DeviceInfo; path: string; chats: ChatRecord[]; open: (chat: RemoteChat) => void; active: RemoteChat | null;
}) {
  const t = useText();
  const running = chats.filter((c) => c.running);
  const key = `${device.address}\n${path}`;
  const [expanded, expand] = useState(cache.projects.get(key) ?? running.length > 0);
  const setExpanded = (value: boolean) => { cache.projects.set(key, value); expand(value); };
  const shown = expanded ? chats.slice(0, 8) : running;
  return (
    <div className="remote-project">
      <div className="list-row project-row nested" role="button" tabIndex={0} title={path}
        onClick={() => setExpanded(!expanded)} onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && setExpanded(!expanded)}>
        <Codicon name={expanded ? "chevron-down" : "chevron-right"} />
        <Codicon name="folder" className="project-icon" />
        <span className="project-name">{basename(path) || path}</span>
        {running.length > 0 && <span className="project-running"><Codicon name="loading" spin /> {t("running", "运行中")}</span>}
        <span className="chat-actions" onClick={(e) => e.stopPropagation()}>
          <button className="action" title={t(`New session in ${basename(path)} on ${device.name}`, `在 ${device.name} 的 ${basename(path)} 中新建会话`)}
            aria-label={t(`New session in ${basename(path)} on ${device.name}`, `在 ${device.name} 的 ${basename(path)} 中新建会话`)}
            onClick={() => open({ address: device.address, device: device.name, folder: path, chatId: "", title: "" })}>
            <Codicon name="add" />
          </button>
        </span>
      </div>
      {shown.map((chat) => {
        const selected = active?.address === device.address && active.chatId === chat.id;
        return (
          <div key={chat.id} role="treeitem" aria-selected={selected} tabIndex={0}
            className={`list-row chat-row nested ${selected ? "selected" : ""}`}
            onClick={() => open({ address: device.address, device: device.name, folder: path, chatId: chat.id,
                                  title: chat.title || chat.last_task || "(untitled)" })}
            onKeyDown={(e) => e.key === "Enter" && open({ address: device.address, device: device.name, folder: path,
                                                           chatId: chat.id, title: chat.title || chat.last_task })}>
            <span className="chat-twistie">{chat.running && <Codicon name="loading" spin title={t("running", "运行中")} />}</span>
            <span className="chat-text">
              <span className="chat-title">{chat.title || chat.last_task || "(untitled)"}</span>
              <span className="chat-meta">
                {chat.running && <span className="chip running">{t("running", "运行中")}</span>}
                {t(`${chat.task_count} task${chat.task_count === 1 ? "" : "s"}`, `${chat.task_count} 个任务`)}
              </span>
            </span>
          </div>
        );
      })}
      {expanded && chats.length > 8 && <div className="view-empty small nested">{t(`and ${chats.length - 8} more on ${device.name}`, `${device.name} 上还有 ${chats.length - 8} 个`)}</div>}
    </div>
  );
}
