import { createContext, useContext } from "react";

export type UiLanguage = "en" | "zh-Hans";
export const LanguageContext = createContext<UiLanguage>("en");

export function useLanguage(): UiLanguage {
  return useContext(LanguageContext);
}

export function useText() {
  const language = useLanguage();
  return (english: string, chinese: string) => language === "zh-Hans" ? chinese : english;
}
