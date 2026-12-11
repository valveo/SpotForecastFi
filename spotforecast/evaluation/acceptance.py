"""Release acceptance: does a trained model beat the baselines on the locked test set?

PLAN.md section 9: the model must beat the baseline in cheapest-hours hit rate and MAE
for D+2, and its regret must be smaller than the baseline's, before it is recommended
for steering consumption. A 10 % improvement is the target, reported but not required.

The input is the `metrics` block that `train` writes into the model manifest. Every
model there was scored on the same test days (`common_days`), so the comparison is fair.
The model is compared with the best baseline for each metric separately.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

MODEL = "weather"
OFFSET = 2  # D+2
MIN_DAYS = 30
TARGET_IMPROVEMENT = 0.10

# metric -> True if higher is better
REQUIRED = {
    "cheapest_hit_3": True,
    "mae_eur_mwh": False,
    "regret3_eur_mwh": False,
}


@dataclass(frozen=True)
class Check:
    metric: str
    model: float | None
    baseline: str | None
    baseline_value: float | None
    passed: bool
    improvement: float | None  # relative, positive = better than the baseline
    target_met: bool


@dataclass(frozen=True)
class Acceptance:
    accepted: bool
    offset: int
    days: int
    checks: list[Check]
    reasons: list[str]

    def as_dict(self) -> dict:
        return {
            "accepted": self.accepted,
            "offset": self.offset,
            "days": self.days,
            "target_improvement": TARGET_IMPROVEMENT,
            "checks": [asdict(c) for c in self.checks],
            "reasons": self.reasons,
        }

    def report(self) -> str:
        lines = [
            f"acceptance (D+{self.offset}, {self.days} common test days): "
            + ("ACCEPTED" if self.accepted else "NOT ACCEPTED")
        ]
        for c in self.checks:
            imp = "n/a" if c.improvement is None else f"{c.improvement:+.1%}"
            target = " (target met)" if c.target_met else ""
            lines.append(
                f"  {'ok ' if c.passed else 'FAIL'} {c.metric}: model {_fmt(c.model)} vs "
                f"{c.baseline or '-'} {_fmt(c.baseline_value)}, {imp}{target}"
            )
        lines += [f"  - {r}" for r in self.reasons]
        return "\n".join(lines)


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def _value(row: dict | None, metric: str) -> float | None:
    if not row:
        return None
    v = row.get(metric)
    if v is None:
        return None
    v = float(v)
    return None if math.isnan(v) else v


def evaluate(metrics: dict | None, offset: int = OFFSET, min_days: int = MIN_DAYS) -> Acceptance:
    """Acceptance of `metrics` (the manifest's block) for the given lead day."""
    reasons: list[str] = []
    by_model = (metrics or {}).get("by_model") or {}
    model_row = (by_model.get(MODEL) or {}).get(str(offset))
    baselines = {name: rows.get(str(offset)) for name, rows in by_model.items() if name != MODEL}
    if model_row is None:
        return Acceptance(False, offset, 0, [], [f"no D+{offset} metrics for model '{MODEL}'"])
    if not any(baselines.values()):
        return Acceptance(False, offset, 0, [], [f"no baseline metrics for D+{offset}"])

    days = int(_value(model_row, "common_days") or 0)
    if days < min_days:
        reasons.append(f"only {days} common test days, need at least {min_days}")

    checks = []
    for metric, higher in REQUIRED.items():
        mine = _value(model_row, metric)
        scored = {n: _value(r, metric) for n, r in baselines.items()}
        scored = {n: v for n, v in scored.items() if v is not None}
        if mine is None or not scored:
            checks.append(Check(metric, mine, None, None, False, None, False))
            reasons.append(f"{metric}: missing for the model or every baseline")
            continue
        best = (max if higher else min)(scored, key=scored.get)
        ref = scored[best]
        passed = mine > ref if higher else mine < ref
        improvement = None
        if ref != 0:
            improvement = (mine - ref) / abs(ref) if higher else (ref - mine) / abs(ref)
        checks.append(
            Check(
                metric,
                mine,
                best,
                ref,
                passed,
                improvement,
                improvement is not None and improvement >= TARGET_IMPROVEMENT,
            )
        )
        if not passed:
            reasons.append(f"{metric}: not better than {best}")
    accepted = not reasons
    return Acceptance(accepted, offset, days, checks, reasons)
