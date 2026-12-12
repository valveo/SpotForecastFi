"""Release acceptance: does a trained model beat the baselines on the locked test set?

PLAN.md section 9: the model must beat the baseline in cheapest-hours hit rate and MAE
for D+2, and its regret must be smaller than the baseline's, before it is recommended
for steering consumption. A 10 % improvement is the target, reported but not required.

Each lead day (D+1..D+5) is also judged on its own with the same rule: a lead day
whose forecasts do not beat the baselines is not shown by the forecaster. The
release gate is D+2, the MVP's criterion.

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


def evaluate_offsets(metrics: dict | None, min_days: int = MIN_DAYS) -> dict[int, Acceptance]:
    """Acceptance per lead day found in the metrics."""
    by_model = (metrics or {}).get("by_model") or {}
    offsets = sorted({int(o) for o in (by_model.get(MODEL) or {})})
    return {o: evaluate(metrics, offset=o, min_days=min_days) for o in offsets}


def acceptance_manifest(metrics: dict | None) -> dict:
    """The manifest's `acceptance` block: the D+2 release gate plus every lead day."""
    by_offset = evaluate_offsets(metrics)
    gate = evaluate(metrics)
    return gate.as_dict() | {
        "by_offset": {str(o): a.as_dict() for o, a in by_offset.items()},
        "accepted_offsets": [o for o, a in by_offset.items() if a.accepted],
    }


def accepted_offsets(manifest: dict) -> tuple[int, ...] | None:
    """Lead days the model may forecast; None if the manifest predates per-day acceptance."""
    block = manifest.get("acceptance")
    if not isinstance(block, dict) or "accepted_offsets" not in block:
        return None
    return tuple(int(o) for o in block["accepted_offsets"])


def full_report(metrics: dict | None) -> str:
    parts = [evaluate(metrics).report(), "", "per lead day:"]
    for offset, a in evaluate_offsets(metrics).items():
        if offset == OFFSET:
            parts.append(f"  D+{offset}: see above")
            continue
        parts.append("  " + a.report().replace("\n", "\n  "))
    return "\n".join(parts)


# Columns of the release notes' metrics table: manifest key -> heading.
NOTE_COLUMNS = {
    "common_days": "days",
    "cheapest_hit_3": "cheapest 3 h hit",
    "cheapest_hit_6": "cheapest 6 h hit",
    "spearman": "Spearman",
    "regret3_eur_mwh": "regret 3 h €/MWh",
    "mae_eur_mwh": "MAE €/MWh",
    "bias_eur_mwh": "bias €/MWh",
    "median_error_eur_mwh": "median error €/MWh",
    "coverage": "coverage",
}


def release_notes(manifest: dict, asset: str) -> str:
    """Markdown for a GitHub release body: what the model is and how it scored (PLAN.md 9)."""
    metrics = manifest.get("metrics") or {}
    shown = accepted_offsets({"acceptance": acceptance_manifest(metrics)}) or ()
    lines = [
        f"## Model `{asset}`",
        "",
        f"- Model type: {manifest.get('model_type', '?')}, "
        f"feature schema `{manifest.get('feature_schema', '?')}`",
        f"- Training cutoff: {manifest.get('training_cutoff', '?')}",
        f"- Locked test: {metrics.get('test_from', '?')} .. {metrics.get('test_until', '?')}",
        f"- Price sources (rows): {manifest.get('price_sources') or 'not recorded'}",
        f"- SHA-256 of model.txt: `{manifest.get('sha256', '?')}`",
        f"- Lead days forecast (accepted): {', '.join(f'D+{o}' for o in shown) or 'none'}",
        f"- P10..P90 coverage on validation: {manifest.get('validation_coverage') or 'not recorded'}",
        "",
        "### Acceptance (against the best baseline per metric; D+2 is the release gate)",
        "",
        "```",
        full_report(metrics),
        "```",
        "",
        "### Locked-test metrics",
        "",
        "Every model scored on the same days (`days`); coverage is the model's own share of"
        " scorable days. Hit rates: share of days where the N cheapest forecast hours are among"
        " the 2N actually cheapest.",
    ]
    by_model = metrics.get("by_model") or {}
    for offset in sorted({o for rows in by_model.values() for o in rows}, key=int):
        lines += ["", f"**D+{offset}**", "", "| model | " + " | ".join(NOTE_COLUMNS.values()) + " |"]
        lines.append("|---" * (len(NOTE_COLUMNS) + 1) + "|")
        for name, rows in by_model.items():
            row = rows.get(offset) or {}
            cells = []
            for key in NOTE_COLUMNS:
                v = _value(row, key)
                cells.append("–" if v is None else (f"{v:.0f}" if key == "common_days" else f"{v:.3f}"))
            lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"
