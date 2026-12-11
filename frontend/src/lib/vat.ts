// VAT from the dated rate table (GET /api/v1/rates/vat). Prices from the API are
// VAT-exclusive; each period gets the rate in force at its start.

export interface VatRate {
  valid_from: string;
  value: number;
  note: string | null;
}

export interface VatTable {
  rates: VatRate[];
  vat_on_negative: boolean;
}

export class Vat {
  private starts: number[];
  private values: number[];

  constructor(
    rates: VatRate[],
    readonly onNegative = true,
  ) {
    const sorted = [...rates].sort((a, b) => Date.parse(a.valid_from) - Date.parse(b.valid_from));
    this.starts = sorted.map((r) => Date.parse(r.valid_from));
    this.values = sorted.map((r) => r.value);
  }

  /** Rate in % at time t (ms), or null before the first row. */
  rateAt(t: number): number | null {
    let lo = 0;
    let hi = this.starts.length - 1;
    let found = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if ((this.starts[mid] ?? Infinity) <= t) {
        found = mid;
        lo = mid + 1;
      } else hi = mid - 1;
    }
    return found < 0 ? null : (this.values[found] ?? null);
  }

  /** The VAT-inclusive value of a VAT-exclusive price at time t. */
  apply(net: number | null, t: number): number | null {
    if (net === null) return null;
    const rate = this.rateAt(t);
    if (rate === null) return null;
    if (net < 0 && !this.onNegative) return net;
    return net * (1 + rate / 100);
  }
}
