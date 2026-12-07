import Holidays from "date-holidays";
import { localDateKey, type HolidayStatus } from "./homeCalendar";
import type { UiLanguage } from "./language";

const catalog = new Holidays();
const countries = catalog.getCountries();

export function holidayCountries(): string[] {
  return Object.keys(countries);
}

export function holidaySubdivisions(country: string): Record<string, string> {
  return catalog.getStates(country) ?? {};
}

// The national CA calendar contains the common public dates. Federal labour standards also
// list these five dates. The province rules supply the movable dates for Victoria Day and Thanksgiving.
function canadianFederal(year: number) {
  const federal = new Holidays("CA").getHolidays(year).filter(({ type, rule }) =>
    type === "public" || rule === "09-30 since 2021");
  const provincial = new Holidays("CA", "SK", { types: ["public"] }).getHolidays(year)
    .filter(({ name }) => ["Victoria Day", "Thanksgiving", "Remembrance Day"].includes(name));
  return [...federal, ...provincial, { date: `${year}-12-26`, name: "Boxing Day", rule: "12-26" }];
}

const annual = new Map<string, Map<string, Set<string>>>();

export function publicHoliday(region: string, date: Date, language: UiLanguage): HolidayStatus {
  const [country, subdivision] = region.split("-");
  const year = date.getFullYear();
  const key = `${year}:${region}:${language}`;
  let dates = annual.get(key);
  if (!dates) {
    if (!Object.hasOwn(countries, country) || (region !== "CA-FED" && subdivision &&
      !Object.hasOwn(holidaySubdivisions(country), subdivision))) {
      return { text: language === "en" ? "Holiday data unavailable" : "假日数据暂不可用" };
    }
    const options = { types: ["public"] as ["public"] };
    const entries = region === "CA-FED" ? canadianFederal(year) :
      (subdivision ? new Holidays(country, subdivision, options) : new Holidays(country, options))
        .getHolidays(year, language === "en" ? "en" : "zh");
    dates = new Map();
    for (const entry of entries) {
      // Ontario's Employment Standards Act excludes Easter Monday from provincial public holidays.
      if (region === "CA-ON" && entry.rule === "easter 1") continue;
      // The provider encodes whole-day durations as P<n>D in its rules. Use its civil start date.
      const days = Number(entry.rule.match(/\bP(\d+)D/)?.[1] ?? 1);
      const day = new Date(`${entry.date.slice(0, 10)}T00:00:00Z`);
      for (let offset = 0; offset < days; offset++) {
        const dateKey = day.toISOString().slice(0, 10);
        const names = dates.get(dateKey) ?? new Set<string>();
        names.add(entry.name);
        dates.set(dateKey, names);
        day.setUTCDate(day.getUTCDate() + 1);
      }
    }
    annual.set(key, dates);
  }
  const names = dates.get(localDateKey(date));
  return names ? { text: [...names].join(" · "), kind: "holiday" }
    : { text: language === "en" ? "No public holiday" : "无公共假日" };
}
