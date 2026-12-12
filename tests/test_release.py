import io
import json
import tarfile
from datetime import date
from pathlib import Path

import httpx
import pandas as pd
import pytest

from spotforecast.features.weather_model import FeatureData
from spotforecast.forecast.service import ForecasterSettings, find_model, model_candidates
from spotforecast.models import release
from spotforecast.models.release import ReleaseError
from spotforecast.models.updater import Updater, UpdaterSettings, candidates
from spotforecast.models.weather_model import MANIFEST_FILE, MODEL_FILE, train, training_rows
from tests.test_weather_model import LOCS, synthetic

REPO = "valveo/SpotForecastFi"


@pytest.fixture(scope="module")
def model_dir(tmp_path_factory):
    prices, weather = synthetic(days=100)
    data = FeatureData(prices=prices, weather=weather, locations=LOCS)
    rows = training_rows(data, date(2025, 6, 10), date(2025, 8, 31))
    model = train(rows, LOCS, pd.Timestamp("2025-08-10T00:00Z"), {}, max_rounds=30)
    return model.save(tmp_path_factory.mktemp("trained") / "local-1")


@pytest.fixture(scope="module")
def archive(model_dir, tmp_path_factory):
    return release.package(model_dir, tmp_path_factory.mktemp("dist"))


def tar_with(path: Path, members: dict[str, bytes], link: str | None = None) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        if link:
            info = tarfile.TarInfo(link)
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tar.addfile(info)
    return path


def members_of(model_dir: Path) -> dict[str, bytes]:
    return {n: (model_dir / n).read_bytes() for n in (MODEL_FILE, MANIFEST_FILE)}


def test_package_name_and_round_trip(archive, model_dir, tmp_path):
    manifest = json.loads((model_dir / MANIFEST_FILE).read_text())
    assert archive.name == release.asset_name(manifest)
    assert release.is_compatible_asset(archive.name)
    assert not release.is_compatible_asset("spotforecast-model-weather-v0-20250101-abc.tar.gz")
    release.extract(archive, tmp_path / "x")
    assert members_of(tmp_path / "x") == members_of(model_dir)


@pytest.mark.parametrize(
    "extra",
    [
        {"../evil.txt": b"x"},
        {"/abs.txt": b"x"},
        {"other.py": b"print(1)"},
    ],
)
def test_extract_refuses_unexpected_members(model_dir, tmp_path, extra):
    bad = tar_with(tmp_path / "bad.tar.gz", members_of(model_dir) | extra)
    with pytest.raises(ReleaseError, match="unexpected"):
        release.extract(bad, tmp_path / "out")


def test_extract_refuses_links_and_missing_files(model_dir, tmp_path):
    members = members_of(model_dir)
    with pytest.raises(ReleaseError, match="lacks"):
        release.extract(tar_with(tmp_path / "a.tar.gz", {MODEL_FILE: members[MODEL_FILE]}), tmp_path / "o1")
    linked = tar_with(tmp_path / "b.tar.gz", {MODEL_FILE: members[MODEL_FILE]}, link=MANIFEST_FILE)
    with pytest.raises(ReleaseError, match="regular file"):
        release.extract(linked, tmp_path / "o2")


def test_install_validates_before_moving_into_place(model_dir, archive, tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    members = members_of(model_dir)
    tampered = tar_with(
        tmp_path / archive.name,
        {MODEL_FILE: members[MODEL_FILE] + b"\n", MANIFEST_FILE: members[MANIFEST_FILE]},
    )
    with pytest.raises(ReleaseError, match="checksum"):
        release.install(tampered, models, {})
    assert list(models.iterdir()) == []  # nothing half-installed

    installed = release.install(archive, models, {"tag": "v1", "published_at": "2026-01-01T00:00:00Z"})
    assert installed.directory.name.startswith(release.RELEASE_DIR_PREFIX)
    assert (installed.directory / release.RELEASE_INFO).exists()
    with pytest.raises(ReleaseError, match="already installed"):
        release.install(archive, models, {})


def test_signature_check_refuses_a_bad_bundle(archive, tmp_path):
    bundle = tmp_path / "x.sigstore.json"
    bundle.write_text('{"mediaType": "nonsense"}')
    with pytest.raises(ReleaseError, match="signature"):
        release.verify_signature(archive, bundle, REPO, "v1")
    assert release.signer_identity(REPO, "v1") == (
        "https://github.com/valveo/SpotForecastFi/.github/workflows/model-release.yml@refs/tags/v1"
    )


def gh_release(tag, published, names, draft=False):
    base = f"https://github.com/{REPO}/releases/download/{tag}/"
    return {
        "tag_name": tag,
        "published_at": published,
        "draft": draft,
        "prerelease": False,
        "assets": [{"name": n, "browser_download_url": base + n} for n in names],
    }


def test_candidates_need_bundle_and_compatibility():
    good = "spotforecast-model-weather-v1-20261130-aaaaaaaaaaaa.tar.gz"
    rels = [
        gh_release("v2", "2026-12-02T00:00:00Z", [good.replace("aaa", "bbb")]),  # no bundle
        gh_release("v1", "2026-12-01T00:00:00Z", [good, good + ".sigstore.json"]),
        gh_release("v3", "2026-12-03T00:00:00Z", ["spotforecast-model-weather-v9-x.tar.gz"]),
        gh_release("v4", "2026-12-04T00:00:00Z", [good, good + ".sigstore.json"], draft=True),
    ]
    assert [c.tag for c in candidates(rels)] == ["v1"]
    assert candidates(rels, pin="something-else.tar.gz") == []


def make_updater(tmp_path, archive, releases, verify=None, pin=None):
    served = {}
    for rel in releases:
        for a in rel["assets"]:
            if a["name"].endswith(".sigstore.json"):
                served[a["browser_download_url"]] = b"{}"
            else:
                served[a["browser_download_url"]] = archive.read_bytes()

    def handler(request):
        url = str(request.url)
        if url.startswith("https://api.github.com/"):
            return httpx.Response(200, json=releases)
        if url in served:
            return httpx.Response(200, content=served[url])
        return httpx.Response(404)

    calls = []

    def default_verify(a, b, repo, tag):
        calls.append(tag)

    settings = UpdaterSettings(models_dir=tmp_path / "models", repo=REPO, pin=pin)
    up = Updater(settings, transport=httpx.MockTransport(handler), verify=verify or default_verify)
    return up, calls


def test_updater_installs_newest_once_and_falls_back(tmp_path, archive):
    name = archive.name
    rels = [
        gh_release("v2", "2026-12-02T00:00:00Z", [name, name + ".sigstore.json"]),
        gh_release("v1", "2026-12-01T00:00:00Z", [name, name + ".sigstore.json"]),
    ]

    def verify(a, b, repo, tag):
        if tag == "v2":
            raise ReleaseError("signature check failed: not ours")

    up, _ = make_updater(tmp_path, archive, rels, verify=verify)
    installed = up.update()
    assert installed is not None
    info = json.loads((installed / release.RELEASE_INFO).read_text())
    assert info["tag"] == "v1"  # v2 was refused, the older signed one is used
    assert up.update() is None  # already installed: nothing to do
    assert not [p for p in (tmp_path / "models").iterdir() if p.name.startswith(".")]


def test_updater_refuses_everything_when_signature_fails(tmp_path, archive):
    name = archive.name
    rels = [gh_release("v1", "2026-12-01T00:00:00Z", [name, name + ".sigstore.json"])]

    def verify(*args):
        raise ReleaseError("signature check failed")

    up, _ = make_updater(tmp_path, archive, rels, verify=verify)
    assert up.update() is None
    assert release.release_dirs(tmp_path / "models") == []


def test_settings_from_env():
    s = UpdaterSettings.from_env({"MODEL_KEEP": "", "MODEL_UPDATES": "false", "MODEL_PIN": " x.tar.gz "})
    assert s.keep == 3 and not s.enabled and s.pin == "x.tar.gz"


def test_forecaster_prefers_release_and_rolls_back(tmp_path, model_dir, archive):
    import shutil

    models = tmp_path / "models"
    models.mkdir()
    shutil.copytree(model_dir, models / "local-20261210T1200")
    settings = ForecasterSettings(models_dir=models, locations=LOCS)
    assert find_model(settings).manifest["_dir"].endswith("local-20261210T1200")

    installed = release.install(archive, models, {"tag": "v1", "published_at": "2026-12-01T00:00:00Z"})
    model = find_model(settings)
    assert model.manifest["_dir"] == str(installed.directory)
    assert model.manifest["release"]["tag"] == "v1"
    assert model_candidates(settings)[-1].name == "local-20261210T1200"

    # A broken release model is skipped: the next candidate is used.
    (installed.directory / MODEL_FILE).write_text("broken")
    assert find_model(settings).manifest["_dir"].endswith("local-20261210T1200")

    pinned = ForecasterSettings(models_dir=models, model_dir=models / "local-20261210T1200", locations=LOCS)
    assert model_candidates(pinned) == [models / "local-20261210T1200"]


def test_prune_keeps_newest(tmp_path):
    models = tmp_path / "models"
    for n, cutoff in enumerate(["2026-01-01", "2026-03-01", "2026-02-01", "2026-04-01"]):
        d = models / f"{release.RELEASE_DIR_PREFIX}{n}"
        d.mkdir(parents=True)
        (d / MANIFEST_FILE).write_text(json.dumps({"training_cutoff": cutoff}))
        (d / release.RELEASE_INFO).write_text("{}")
    removed = release.prune(models, keep=3)
    assert [p.name for p in removed] == [f"{release.RELEASE_DIR_PREFIX}0"]
    assert [p.name for p in release.release_dirs(models)] == [
        f"{release.RELEASE_DIR_PREFIX}{n}" for n in (3, 1, 2)
    ]


def test_extract_refuses_too_many_members(model_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(release, "MAX_ARCHIVE_MEMBERS", 1)
    with pytest.raises(ReleaseError, match="too many"):
        release.extract(tar_with(tmp_path / "m.tar.gz", members_of(model_dir)), tmp_path / "out")


def test_extract_enforces_total_size(model_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(release, "MAX_ARCHIVE_BYTES", 10)
    with pytest.raises(ReleaseError, match="too large"):
        release.extract(tar_with(tmp_path / "s.tar.gz", members_of(model_dir)), tmp_path / "out")


def test_install_uses_a_private_staging_dir(archive, tmp_path):
    models = tmp_path / "models"
    stale = models / f".staging-{release.RELEASE_DIR_PREFIX}{archive.name.removesuffix(release.ASSET_SUFFIX)}"
    stale.mkdir(parents=True)
    (stale / "other-installer.txt").write_text("busy")  # another installer's files stay untouched
    release.install(archive, models, {"tag": "v1", "published_at": "2026-01-01T00:00:00Z"})
    assert (stale / "other-installer.txt").exists()
    assert [p.name for p in models.iterdir() if p.name.startswith(".staging-") and p != stale] == []
