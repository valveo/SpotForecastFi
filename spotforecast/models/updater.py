"""Fetches signed prebuilt models from GitHub Releases into the models volume.

Runs in its own service (the forecaster has no internet access). Once at start and
then daily it lists the repository's releases, takes the newest compatible model asset
that is not installed yet, checks its Sigstore bundle, unpacks and validates it, and
moves it into place. A failure leaves the installed models as they are, so forecasting
goes on with the previous one. MODEL_PIN installs one asset name and nothing newer.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from spotforecast.models import release
from spotforecast.models.release import ReleaseError

log = logging.getLogger(__name__)

API_URL = "https://api.github.com"
MAX_ASSET_BYTES = 100 * 1024 * 1024
MAX_BUNDLE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class UpdaterSettings:
    models_dir: Path = Path("/data/models")
    repo: str = "valveo/SpotForecastFi"
    pin: str | None = None
    keep: int = 3
    interval: timedelta = timedelta(hours=24)
    enabled: bool = True

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> UpdaterSettings:
        env = dict(os.environ if env is None else env)
        return cls(
            models_dir=Path(env.get("MODELS_DIR", "").strip() or "/data/models"),
            repo=env.get("MODEL_REPO", "valveo/SpotForecastFi").strip() or "valveo/SpotForecastFi",
            pin=env.get("MODEL_PIN", "").strip() or None,
            keep=max(1, int(env.get("MODEL_KEEP", "").strip() or "3")),
            interval=timedelta(hours=max(1, int(env.get("MODEL_CHECK_HOURS", "").strip() or "24"))),
            enabled=(env.get("MODEL_UPDATES", "").strip().lower() or "true") not in ("0", "false", "no"),
        )


@dataclass(frozen=True)
class Candidate:
    tag: str
    published_at: str
    asset: str
    asset_url: str
    bundle_url: str


def candidates(releases: list[dict], pin: str | None = None) -> list[Candidate]:
    """Compatible, bundled model assets of published releases, newest first."""
    found = []
    for rel in releases:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
        for name, url in assets.items():
            if not release.is_compatible_asset(name) or (pin and name != pin):
                continue
            bundle = assets.get(name + release.BUNDLE_SUFFIX)
            if bundle is None:
                log.info("release %s: %s has no signature bundle yet", rel.get("tag_name"), name)
                continue
            found.append(Candidate(rel["tag_name"], rel.get("published_at") or "", name, url, bundle))
    return sorted(found, key=lambda c: c.published_at, reverse=True)


def installed_names(models_dir: Path) -> set[str]:
    return {
        p.name.removeprefix(release.RELEASE_DIR_PREFIX) + release.ASSET_SUFFIX
        for p in release.release_dirs(models_dir)
    }


class Updater:
    def __init__(
        self,
        settings: UpdaterSettings,
        *,
        transport: httpx.BaseTransport | None = None,
        verify: Callable[[Path, Path, str, str], None] = release.verify_signature,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.settings = settings
        self._client = httpx.Client(
            timeout=120.0,
            transport=transport,
            follow_redirects=True,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "SpotForecastFi-model-updater"},
        )
        self._verify = verify
        self._now = now

    def close(self) -> None:
        self._client.close()

    def _download(self, url: str, path: Path, limit: int) -> None:
        with self._client.stream("GET", url) as response:
            if response.status_code != 200:
                raise ReleaseError(f"download answered HTTP {response.status_code}")
            size = 0
            with path.open("wb") as fh:
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise ReleaseError("download is larger than allowed")
                    fh.write(chunk)

    def releases(self) -> list[dict]:
        response = self._client.get(f"{API_URL}/repos/{self.settings.repo}/releases", params={"per_page": 30})
        if response.status_code != 200:
            raise ReleaseError(f"GitHub releases answered HTTP {response.status_code}")
        return response.json()

    def update(self) -> Path | None:
        """Install the newest compatible model if it is new. Returns its directory, if any."""
        self.settings.models_dir.mkdir(parents=True, exist_ok=True)
        have = installed_names(self.settings.models_dir)
        for cand in candidates(self.releases(), self.settings.pin):
            if cand.asset in have:
                log.info("newest model %s is installed", cand.asset)
                return None
            try:
                return self._install(cand)
            except ReleaseError as exc:
                # Try the next older one; the installed models stay as they are.
                log.error("model %s from %s refused: %s", cand.asset, cand.tag, exc)
        log.info("no compatible signed model in %s releases", self.settings.repo)
        return None

    def _install(self, cand: Candidate) -> Path:
        with tempfile.TemporaryDirectory(dir=self.settings.models_dir, prefix=".download-") as tmp:
            archive, bundle = Path(tmp) / cand.asset, Path(tmp) / (cand.asset + release.BUNDLE_SUFFIX)
            self._download(cand.asset_url, archive, MAX_ASSET_BYTES)
            self._download(cand.bundle_url, bundle, MAX_BUNDLE_BYTES)
            self._verify(archive, bundle, self.settings.repo, cand.tag)
            info = {
                "repo": self.settings.repo,
                "tag": cand.tag,
                "asset": cand.asset,
                "published_at": cand.published_at,
                "installed_at": self._now().isoformat(),
                "signer": release.signer_identity(self.settings.repo, cand.tag),
            }
            installed = release.install(archive, self.settings.models_dir, info)
        log.info("installed model %s (%s)", installed.directory.name, cand.tag)
        for old in release.prune(self.settings.models_dir, self.settings.keep):
            log.info("removed old model %s", old.name)
        return installed.directory

    def run_forever(self, stop: threading.Event) -> None:
        log.info("model updater for %s, every %s", self.settings.repo, self.settings.interval)
        while not stop.is_set():
            try:
                self.update()
            except (ReleaseError, httpx.HTTPError, OSError, ValueError) as exc:
                log.error("model update failed: %s", exc)
            stop.wait(self.settings.interval.total_seconds())
