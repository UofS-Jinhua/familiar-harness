import { useMemo } from "react";
import { Solar } from "lunar-typescript";

// The lunar part of the home page's calendar, loaded only for the Chinese interface (lunar-typescript is not
// small): the lunar date and the day's solar term and festivals for the date row, and the almanac under it.

function useLunar(date: Date) {
  const year = date.getFullYear();
  const month = date.getMonth() + 1;
  const day = date.getDate();
  return useMemo(() => Solar.fromYmd(year, month, day).getLunar(), [year, month, day]);
}

function activities(items: string[]) {
  // The dots between them are CSS: narrow ones, so a long day's list still fits two lines.
  return items.map((item, index) => <span key={index}>{item}</span>);
}

/** In the date row, after the date: the lunar date, the day's solar term and festivals, and whether it is an
 *  auspicious day. */
export function LunarDate({ date }: { date: Date }) {
  const lunar = useLunar(date);
  const zodiac = lunar.getDayTianShenType();
  const festivals = [...new Set([lunar.getJieQi(), ...lunar.getFestivals(), ...lunar.getOtherFestivals()].filter(Boolean))];
  return (
    <>
      <span className="home-lunar">农历{lunar.getYearInGanZhi()}年{lunar.getMonthInChinese()}月{lunar.getDayInChinese()}</span>
      {festivals.map((name) => <strong key={name}>{name}</strong>)}
      <span className={`home-zodiac ${zodiac === "黄道" ? "auspicious" : ""}`}>{lunar.getDayTianShen()} · {zodiac}日</span>
    </>
  );
}

/** Under the date row, across the section's whole width: what the day suits and what it does not. */
export function AlmanacBody({ date }: { date: Date }) {
  const lunar = useLunar(date);
  return (
    <section className="home-almanac" lang="zh-Hans" aria-label="今日黄历">
      <dl className="home-almanac-list">
        <dt className="home-yi">宜</dt>
        <dd>{activities(lunar.getDayYi())}</dd>
        <dt className="home-ji">忌</dt>
        <dd>{activities(lunar.getDayJi())}</dd>
      </dl>
    </section>
  );
}
