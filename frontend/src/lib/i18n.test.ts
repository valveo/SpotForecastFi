import { describe, expect, it } from "vitest";
import { locale, messagesFor, t } from "./i18n";

describe("i18n", () => {
  it("has every key in both languages", () => {
    const fi = messagesFor("fi");
    const en = messagesFor("en");
    expect(Object.keys(fi).sort()).toEqual(Object.keys(en).sort());
    for (const v of Object.values(fi)) expect(v.trim()).not.toBe("");
  });

  it("fills parameters", () => {
    locale.value = "fi";
    expect(t("prices.cheapest", { h: 3 })).toBe("Halvin 3 h");
    locale.value = "en";
    expect(t("prices.cheapest", { h: 3 })).toBe("Cheapest 3 h");
  });

  it("keeps placeholders in the same form in both languages", () => {
    const fi = messagesFor("fi");
    const en = messagesFor("en");
    const names = (s: string) => (s.match(/\{\w+\}/g) ?? []).sort();
    for (const k of Object.keys(en) as (keyof typeof en)[]) expect(names(fi[k])).toEqual(names(en[k]));
  });
});
