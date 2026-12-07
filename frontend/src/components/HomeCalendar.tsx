import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { countryName, localDateKey, mainlandHoliday, subdivisionName } from "../homeCalendar";
import { useLanguage, useText, type UiLanguage } from "../language";
import { Codicon } from "./Codicon";

export function useHomeClock(): Date {
  const [date, setDate] = useState(() => new Date());
  useEffect(() => {
    let timer: number;
    const refresh = () => {
      const now = new Date();
      setDate(now);
      window.clearTimeout(timer);
      timer = window.setTimeout(refresh, 60_000 - (now.getTime() % 60_000));
    };
    refresh();
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, []);
  return date;
}

type Rules = typeof import("../holidayRules");

function regionLabel(region: string, language: UiLanguage, rules?: Rules): string {
  const [country, subdivision] = region.split("-");
  if (region === "CA") return language === "en" ? "Canada · Nationwide" : "加拿大 · 全国共同假日";
  const name = countryName(country, language);
  if (!subdivision) return name;
  return `${name} · ${subdivisionName(country, subdivision, language, rules?.holidaySubdivisions(country)[subdivision])}`;
}

/** The holiday rules of the world's countries (date-holidays, a chunk of its own), loaded once *need*ed. */
function useHolidayRules(need: boolean): { rules?: Rules; failed: boolean } {
  const [rules, setRules] = useState<Rules>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!need || rules) return;
    let active = true;
    import("../holidayRules").then((module) => {
      if (active) setRules(module);
    }).catch(() => {
      if (active) setFailed(true);
    });
    return () => { active = false; };
  }, [need, rules]);
  return { rules, failed };
}

/**
 * The home page's date row, in both languages: the date and weekday, then *children* (the lunar date, in
 * Chinese), then what today is in each region: a workday, a weekend, or the holiday by name. A region whose
 * rules have not loaded (or cannot be) is left out rather than shown as loading.
 */
export function HomeDate({ date, regions, children }: { date: Date; regions: string[]; children?: ReactNode }) {
  const t = useText();
  const language = useLanguage();
  const { rules } = useHolidayRules(regions.some((region) => region !== "CN"));
  const day = language === "en"
    ? date.toLocaleDateString(language, { weekday: "long", year: "numeric", month: "long", day: "numeric" })
    : `${date.toLocaleDateString(language, { year: "numeric", month: "long", day: "numeric" })} · ${date.toLocaleDateString(language, { weekday: "short" })}`;
  const today = regions.flatMap((region) => {
    const status = region === "CN" ? mainlandHoliday(date, language) : rules?.publicHoliday(region, date, language);
    return status ? [{ region, status }] : [];
  });
  return (
    <div className="home-date">
      <time dateTime={localDateKey(date)}>{day}</time>
      {children}
      {today.length > 0 && (
        <dl className="home-holiday-list" aria-label={t("Today in your regions", "各地区今日")}>
          {today.map(({ region, status }) => (
            <div key={region}>
              <dt>{regionLabel(region, language, rules)}</dt>
              <dd className={status.kind}>{status.text}</dd>
            </div>
          ))}
        </dl>
      )}
    </div>
  );
}

/** Settings: the regions whose holidays the home page's date row shows, and the dialog that changes them. */
export function HolidayRegionsButton({ regions, onRegions }: { regions: string[]; onRegions: (regions: string[]) => void }) {
  const t = useText();
  const [open, setOpen] = useState(false);
  const { rules, failed } = useHolidayRules(open);
  return (
    <>
      <button className="home-holiday-manage" aria-haspopup="dialog" onClick={() => setOpen(true)}>
        <Codicon name="calendar" /> {t("Manage regions…", "管理地区…")}
      </button>
      {open && <HolidayRegions regions={regions} rules={rules} failed={failed} onRegions={onRegions} onClose={() => setOpen(false)} />}
    </>
  );
}

/** The regions' names, as the settings row lists them. */
export function holidayRegionNames(regions: string[], language: UiLanguage): string {
  return regions.map((region) => regionLabel(region, language)).join(language === "en" ? ", " : "、");
}

function CountryPicker({ countries, country, onCountry }: {
  countries: string[];
  country: string;
  onCountry: (country: string) => void;
}) {
  const t = useText();
  const language = useLanguage();
  const id = useId();
  const listId = `${id}-countries`;
  const input = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState<string | null>(null);
  const [active, setActive] = useState("");
  const term = query?.trim().toLowerCase() ?? "";
  const matches = term ? countries.filter((code) => [code, countryName(code, "zh-Hans"), countryName(code, "en"),
    ...(code === "CN" ? ["China"] : [])].some((name) => name.toLowerCase().startsWith(term))) : countries;
  const highlighted = open && matches.includes(active) ? active : undefined;

  useEffect(() => {
    if (highlighted) list.current?.querySelector(".active")?.scrollIntoView({ block: "nearest" });
  }, [highlighted]);

  const close = () => {
    setOpen(false);
    setQuery(null);
    setActive("");
  };
  const choose = (code: string) => {
    onCountry(code);
    close();
  };
  const onKey = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      setOpen(true);
      const current = highlighted ? matches.indexOf(highlighted) : -1;
      const down = event.key === "ArrowDown";
      const next = down ? Math.min(current + 1, matches.length - 1)
        : current < 0 ? matches.length - 1 : Math.max(current - 1, 0);
      setActive(matches[next] ?? "");
    } else if (open && event.key === "Enter") {
      event.preventDefault();
      const selected = highlighted ?? (matches.length === 1 ? matches[0] : undefined);
      if (selected) choose(selected);
    } else if (open && event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close();
    }
  };

  return (
    <div className="holiday-country-picker" onBlur={(event) => {
      if (!event.currentTarget.contains(event.relatedTarget)) close();
    }}>
      <label htmlFor={id}>{t("Country or territory", "国家或地区")}</label>
      <div className="holiday-country-field">
        <input ref={input} id={id} role="combobox" aria-autocomplete="list" aria-expanded={open}
          aria-controls={open ? listId : undefined} aria-activedescendant={highlighted ? `${listId}-${highlighted}` : undefined}
          placeholder={t("Choose or search in English or Chinese", "选择国家或用中英文搜索")}
          value={query ?? (country ? countryName(country, language) : "")}
          autoComplete="off" spellCheck={false} onKeyDown={onKey}
          onClick={() => {
            if (!open) {
              if (country) input.current?.select();
              setOpen(true);
            }
          }}
          onChange={(event) => {
            if (country) onCountry("");
            setQuery(event.target.value);
            setActive("");
            setOpen(true);
          }} />
        <button type="button" className="icon-button holiday-country-toggle" tabIndex={-1}
          aria-label={open ? t("Close country list", "收起国家列表") : t("Show country list", "展开国家列表")}
          aria-expanded={open} aria-controls={open ? listId : undefined}
          onMouseDown={(event) => event.preventDefault()}
          onClick={() => {
            input.current?.focus();
            if (open) close();
            else {
              if (country) input.current?.select();
              setActive(country);
              setOpen(true);
            }
          }}><Codicon name={open ? "chevron-up" : "chevron-down"} /></button>
      </div>
      {open && <>
        <div className="quick-list holiday-country-list" id={listId} ref={list} role="listbox"
          aria-label={t("Countries and territories", "国家和地区")}>
          {matches.map((code) => (
            <div key={code} id={`${listId}-${code}`} data-country={code} role="option" aria-selected={highlighted === code}
              className={`quick-row ${highlighted === code ? "active" : ""}`}
              onMouseDown={(event) => event.preventDefault()} onClick={() => choose(code)}>
              <span className="quick-label">{countryName(code, language)}</span>
            </div>
          ))}
        </div>
        {!matches.length && <div className="quick-empty" role="status">{t("No matching countries", "没有匹配的国家")}</div>}
      </>}
    </div>
  );
}

function HolidayRegions({ regions, rules, failed, onRegions, onClose }: {
  regions: string[];
  rules?: Rules;
  failed: boolean;
  onRegions: (regions: string[]) => void;
  onClose: () => void;
}) {
  const t = useText();
  const language = useLanguage();
  const dialog = useRef<HTMLDialogElement>(null);
  const [country, setCountry] = useState("");
  const [subdivision, setSubdivision] = useState("");
  const [editing, setEditing] = useState<{ region: string; subdivision: string } | null>(null);
  useEffect(() => {
    const element = dialog.current!;
    element.showModal();
    return () => element.close();
  }, []);
  const countries = useMemo(() => [...new Set(["CN", "CA", ...(rules?.holidayCountries() ?? [])])]
    .sort((a, b) => countryName(a, language).localeCompare(countryName(b, language), language)), [rules, language]);
  const subdivisions = (code: string) => {
    if (!rules || !code || code === "CN") return [];
    const options = Object.entries(rules.holidaySubdivisions(code));
    if (code === "CA") options.unshift(["FED", ""]);
    return options;
  };
  const fullCode = (code: string, part: string) => part ? `${code}-${part}` : code;
  const choose = (code: string) => {
    setCountry(code);
    setSubdivision("");
  };
  const subdivisionOptions = (code: string, options: [string, string][], excluded: string) => <>
    <option value="" disabled={code !== excluded && regions.includes(code)}>{t("Nationwide", "全国")}</option>
    {options.map(([id, name]) => (
      <option key={id} value={id} disabled={fullCode(code, id) !== excluded && regions.includes(fullCode(code, id))}>
        {subdivisionName(code, id, language, name)}
      </option>
    ))}
  </>;
  const region = fullCode(country, subdivision);
  const available = subdivisions(country);

  return (
    <dialog ref={dialog} className="holiday-dialog" aria-labelledby="holiday-dialog-title"
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      // Escape closes this dialog alone, not the Settings dialog it opens from.
      onKeyDown={(event) => event.key === "Escape" && event.stopPropagation()}>
      <div className="modal-head holiday-dialog-head">
        <h2 id="holiday-dialog-title"><Codicon name="calendar" /> {t("Holiday regions", "管理假日地区")}</h2>
        <button className="icon-button holiday-close" aria-label={t("Close", "关闭")} onClick={onClose}><Codicon name="close" /></button>
      </div>
      {regions.length > 0 && <ul className="holiday-region-list">
        {regions.map((saved) => {
          const [code, part = ""] = saved.split("-");
          const options = subdivisions(code);
          const name = regionLabel(saved, language, rules);
          const edit = editing?.region === saved ? editing : null;
          return <li key={saved}>
            <div className="holiday-region-row">
              <Codicon name="globe" /><span>{name}</span>
              {options.length > 0 && (
                <button className="icon-button" aria-label={t(`Edit ${name}`, `编辑${name}`)} title={t("Edit subdivision", "修改省州或地区")}
                  aria-expanded={!!edit} onClick={() => setEditing(edit ? null : { region: saved, subdivision: part })}><Codicon name="edit" /></button>
              )}
              <button className="icon-button holiday-region-remove" aria-label={t(`Remove ${name}`, `移除${name}`)} title={t("Remove", "移除")}
                onClick={() => {
                  if (edit) setEditing(null);
                  onRegions(regions.filter((value) => value !== saved));
                }}><Codicon name="trash" /></button>
            </div>
            {edit && <form className="holiday-region-edit" onSubmit={(event) => {
              event.preventDefault();
              const replacement = fullCode(code, edit.subdivision);
              if (regions.includes(replacement)) return;
              onRegions(regions.map((value) => value === saved ? replacement : value));
              setEditing(null);
            }}>
              <select aria-label={t("Province, state or region", "省、州或地区")} value={edit.subdivision}
                onChange={(event) => setEditing({ ...edit, subdivision: event.target.value })}>
                {subdivisionOptions(code, options, saved)}
              </select>
              <button type="button" onClick={() => setEditing(null)}>{t("Cancel", "取消")}</button>
              <button className="primary" disabled={regions.includes(fullCode(code, edit.subdivision))}>{t("Save", "保存")}</button>
            </form>}
          </li>;
        })}
      </ul>}
      <div className="holiday-add-panel">
        <h3>{t("Add a region", "添加地区")}</h3>
        <form className="holiday-region-add" onSubmit={(event) => {
          event.preventDefault();
          if (!country || regions.includes(region) || (country !== "CN" && !rules)) return;
          onRegions([...regions, region]);
          choose("");
        }}>
          <CountryPicker countries={countries} country={country} onCountry={choose} />
          {available.length > 0 && <label>{t("Province, state or region", "省、州或地区")}
            <select value={subdivision} onChange={(event) => setSubdivision(event.target.value)}>
              {subdivisionOptions(country, available, "")}
            </select>
          </label>}
          <button className="primary" disabled={!country || regions.includes(region) || (country !== "CN" && !rules)}>{t("Add", "添加")}</button>
        </form>
        {!rules && <p role="status">{failed ? t("Holiday calendars unavailable", "假日日历暂不可用") : t("Loading regions…", "正在加载地区…")}</p>}
      </div>
    </dialog>
  );
}
