import { describe, expect, it } from "vitest";
import { Vat } from "./vat";

const FI = [
  { valid_from: "2012-12-31T22:00:00Z", value: 24, note: null },
  { valid_from: "2022-11-30T22:00:00Z", value: 10, note: null },
  { valid_from: "2023-04-30T21:00:00Z", value: 24, note: null },
  { valid_from: "2024-08-31T21:00:00Z", value: 25.5, note: null },
];

describe("Vat", () => {
  it("uses the rate in force at each time", () => {
    const vat = new Vat(FI);
    expect(vat.rateAt(Date.parse("2012-12-31T21:59:59Z"))).toBeNull();
    expect(vat.rateAt(Date.parse("2022-11-30T21:00:00Z"))).toBe(24);
    expect(vat.rateAt(Date.parse("2022-11-30T22:00:00Z"))).toBe(10);
    expect(vat.rateAt(Date.parse("2024-08-31T20:45:00Z"))).toBe(24);
    expect(vat.rateAt(Date.parse("2024-08-31T21:00:00Z"))).toBe(25.5);
    expect(vat.apply(10, Date.parse("2023-01-15T12:00:00Z"))).toBeCloseTo(11);
    expect(vat.apply(10, Date.parse("2026-01-15T12:00:00Z"))).toBeCloseTo(12.55);
  });

  it("applies VAT to negative prices unless turned off", () => {
    const t = Date.parse("2026-01-15T12:00:00Z");
    expect(new Vat(FI).apply(-2, t)).toBeCloseTo(-2.51);
    expect(new Vat(FI, false).apply(-2, t)).toBe(-2);
    expect(new Vat(FI, false).apply(2, t)).toBeCloseTo(2.51);
  });

  it("gives no price before the first rate or for a missing value", () => {
    expect(new Vat(FI).apply(5, Date.parse("2000-01-01T00:00:00Z"))).toBeNull();
    expect(new Vat(FI).apply(null, Date.parse("2026-01-01T00:00:00Z"))).toBeNull();
  });
});
