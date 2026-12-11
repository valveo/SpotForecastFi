import argparse
import json

from spotforecast.__main__ import cmd_package_model
from spotforecast.evaluation.acceptance import evaluate, release_notes
from spotforecast.models.weather_model import MANIFEST_FILE
from tests.test_release import model_dir  # noqa: F401  (fixture)


def row(hit, mae, regret, days=60):
    return {"common_days": days, "cheapest_hit_3": hit, "mae_eur_mwh": mae, "regret3_eur_mwh": regret}


def metrics(weather, **baselines):
    return {"by_model": {"weather": {"2": weather}} | {n: {"2": r} for n, r in baselines.items()}}


def test_accepted_when_better_than_the_best_baseline_on_each_metric():
    m = metrics(row(0.8, 20.0, 4.0), **{"last-week": row(0.7, 30.0, 6.0), "median-4w": row(0.75, 25.0, 5.0)})
    a = evaluate(m)
    assert a.accepted and a.days == 60 and a.reasons == []
    by = {c.metric: c for c in a.checks}
    # Compared with the best baseline per metric.
    assert by["cheapest_hit_3"].baseline == "median-4w" and by["mae_eur_mwh"].baseline_value == 25.0
    assert by["mae_eur_mwh"].improvement == 0.2 and by["mae_eur_mwh"].target_met
    assert not by["cheapest_hit_3"].target_met  # +6.7 %: passes, below the 10 % target
    assert "ACCEPTED" in a.report()


def test_not_accepted_when_one_metric_is_worse():
    a = evaluate(metrics(row(0.8, 20.0, 7.0), **{"last-week": row(0.7, 30.0, 6.0)}))
    assert not a.accepted and any("regret3" in r for r in a.reasons)
    assert "NOT ACCEPTED" in a.report()


def test_not_accepted_on_too_few_days_or_missing_metrics():
    assert not evaluate(metrics(row(0.8, 20.0, 4.0, days=10), b=row(0.7, 30.0, 6.0))).accepted
    assert not evaluate(metrics(row(0.8, float("nan"), 4.0), b=row(0.7, 30.0, 6.0))).accepted
    assert not evaluate(metrics(row(0.8, 20.0, 4.0))).accepted  # no baseline
    assert not evaluate(None).accepted
    assert not evaluate({"by_model": {"weather": {"1": row(0.8, 20.0, 4.0)}}}).accepted  # no D+2


def test_package_model_refuses_an_unaccepted_model_unless_forced(model_dir, tmp_path):  # noqa: F811
    manifest = json.loads((model_dir / MANIFEST_FILE).read_text())
    assert "acceptance" not in manifest  # trained without a backtest
    args = argparse.Namespace(model_dir=str(model_dir), out=str(tmp_path), force=False)
    assert cmd_package_model(args) == 1
    assert list(tmp_path.iterdir()) == []
    args.force = True
    assert cmd_package_model(args) == 0
    assert len(list(tmp_path.glob("*.tar.gz"))) == 1
    notes = list(tmp_path.glob("*.md"))
    assert len(notes) == 1 and "NOT ACCEPTED" in notes[0].read_text()


def test_verify_model_require_accepted(model_dir, tmp_path):  # noqa: F811
    from spotforecast.__main__ import cmd_verify_model
    from spotforecast.models import release

    archive = release.package(model_dir, tmp_path)
    args = argparse.Namespace(
        archive=str(archive), bundle=None, repo="valveo/SpotForecastFi", tag=None, require_accepted=False
    )
    assert cmd_verify_model(args) == 0
    args.require_accepted = True
    assert cmd_verify_model(args) == 1


def test_release_notes_table():
    m = metrics(row(0.8, 20.0, 4.0), **{"last-week": row(0.7, 30.0, 6.0)})
    m["by_model"]["weather"]["1"] = row(0.9, 15.0, float("nan"))
    m |= {"test_from": "2026-09-01", "test_until": "2026-11-30"}
    notes = release_notes({"metrics": m, "model_type": "lightgbm", "sha256": "ab"}, "x.tar.gz")
    assert "ACCEPTED" in notes and "2026-09-01 .. 2026-11-30" in notes
    assert notes.index("**D+1**") < notes.index("**D+2**")
    assert "| weather | 60 | 0.800 |" in notes
    assert "| last-week | – |" in notes  # no D+1 row for the baseline
