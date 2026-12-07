import type { UiLanguage } from "./language";

const defaultRegions = ["CN"];
const regionCode = /^[A-Z]{2}(?:-[A-Z0-9]{1,8})?$/;

export function calendarRegions(value: unknown): string[] {
  return Array.isArray(value)
    ? [...new Set(value.filter((code): code is string => typeof code === "string" && regionCode.test(code)))]
    : defaultRegions;
}

export function localDateKey(date: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

export function homeGreeting(hour: number, language: UiLanguage): string {
  if (language === "en") return hour < 5 ? "Good night" : hour < 12 ? "Good morning" : hour < 18 ? "Good afternoon" : "Good evening";
  return hour < 5 ? "夜深灯暖" : hour < 12 ? "晨光入庭" : hour < 18 ? "午后清和" : "暮色满庭";
}

// State Council notices: 国办发明电〔2025〕7号 and 国办发明电〔2026〕10号.
const mainlandSchedule: Record<number, { breaks: [string, string, string][]; work: string[] }> = {
  2026: {
    breaks: [
      ["01-01", "01-03", "元旦"], ["02-15", "02-23", "春节"], ["04-04", "04-06", "清明节"],
      ["05-01", "05-05", "劳动节"], ["06-19", "06-21", "端午节"], ["09-25", "09-27", "中秋节"],
      ["10-01", "10-07", "国庆节"],
    ],
    work: ["01-04", "02-14", "02-28", "05-09", "09-20", "10-10"],
  },
  2027: {
    breaks: [
      ["01-01", "01-03", "元旦"], ["02-05", "02-13", "春节"], ["04-03", "04-05", "清明节"],
      ["05-01", "05-05", "劳动节"], ["06-09", "06-09", "端午节"], ["09-15", "09-15", "中秋节"],
      ["10-01", "10-07", "国庆节"],
    ],
    work: ["01-31", "02-14", "05-08", "09-26", "10-09"],
  },
};

export type HolidayStatus = { text: string; kind?: "holiday" | "rest" | "work" | "makeup" };

const englishHolidays: Record<string, string> = {
  元旦: "New Year's Day", 春节: "Spring Festival", 清明节: "Qingming Festival", 劳动节: "Labour Day",
  端午节: "Dragon Boat Festival", 中秋节: "Mid-Autumn Festival", 国庆节: "National Day",
};

export function mainlandHoliday(date: Date, language: UiLanguage): HolidayStatus {
  const english = language === "en";
  const schedule = mainlandSchedule[date.getFullYear()];
  if (!schedule) return { text: english ? "Schedule unavailable for this year" : "暂无该年放假安排" };
  const key = localDateKey(date).slice(5);
  const holiday = schedule.breaks.find(([first, last]) => first <= key && key <= last);
  if (holiday) return { text: english ? `${englishHolidays[holiday[2]]} · Holiday` : `${holiday[2]} · 放假`, kind: "holiday" };
  if (schedule.work.includes(key)) return { text: english ? "Make-up workday" : "调休上班", kind: "makeup" };
  const weekend = date.getDay() === 0 || date.getDay() === 6;
  return weekend ? { text: english ? "Weekend" : "周末休息", kind: "rest" } : { text: english ? "Workday" : "工作日", kind: "work" };
}

const countryNames = {
  en: new Intl.DisplayNames(["en"], { type: "region" }),
  "zh-Hans": new Intl.DisplayNames(["zh-Hans"], { type: "region" }),
};
const regionNames: Record<string, string> = {
  "CA-AB": "艾伯塔省", "CA-BC": "不列颠哥伦比亚省", "CA-MB": "曼尼托巴省", "CA-NB": "新不伦瑞克省",
  "CA-NL": "纽芬兰与拉布拉多省", "CA-NS": "新斯科舍省", "CA-NT": "西北地区", "CA-NU": "努纳武特地区",
  "CA-ON": "安大略省", "CA-PE": "爱德华王子岛省", "CA-QC": "魁北克省", "CA-SK": "萨斯喀彻温省",
  "CA-YT": "育空地区",
};

export function countryName(code: string, language: UiLanguage): string {
  if (code === "CN") return language === "en" ? "Mainland China" : "中国大陆";
  return countryNames[language].of(code) ?? code;
}

export function subdivisionName(country: string, code: string, language: UiLanguage, fallback?: string): string {
  if (country === "CA" && code === "FED") return language === "en" ? "Federal labour standards" : "联邦劳动标准";
  if (language === "zh-Hans") return regionNames[`${country}-${code}`] ?? fallback ?? code;
  return fallback ?? code;
}
