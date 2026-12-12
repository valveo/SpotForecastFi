"""Prebuilt model releases: packaging, signature checks and safe installation.

A release asset is `spotforecast-model-<feature schema>-<cutoff>-<sha12>.tar.gz` holding
`model.txt` (LightGBM's text format), `manifest.json` and, for quantile models,
`model_p10.txt` and `model_p90.txt`, next to a Sigstore
bundle `<asset>.sigstore.json` made by the repository's model-release workflow (Cosign,
keyless, GitHub OIDC). Installing checks the bundle against that workflow's identity,
unpacks only those expected regular files, loads the model (which checks the SHA-256
and the feature schema) and only then moves it into place with one rename.
"""

from __future__ import annotations

import io
import json
import logging
import shutil
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from spotforecast.features.weather_model import FEATURE_SCHEMA
from spotforecast.models.weather_model import (
    MANIFEST_FILE,
    MODEL_FILE,
    QUANTILE_FILES,
    ModelError,
    WeatherModel,
)

log = logging.getLogger(__name__)

ASSET_PREFIX = "spotforecast-model-"
ASSET_SUFFIX = ".tar.gz"
BUNDLE_SUFFIX = ".sigstore.json"
RELEASE_INFO = "release.json"
RELEASE_DIR_PREFIX = "release-"
MEMBERS = (MODEL_FILE, MANIFEST_FILE)  # required
OPTIONAL_MEMBERS = tuple(QUANTILE_FILES.values())
MAX_MEMBER_BYTES = 64 * 1024 * 1024
# The whole archive: every allowed member at most once, at most this much in total.
MAX_ARCHIVE_MEMBERS = len(MEMBERS) + len(OPTIONAL_MEMBERS)
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
GITHUB_ISSUER = "https://token.actions.githubusercontent.com"
WORKFLOW_PATH = ".github/workflows/model-release.yml"


class ReleaseError(RuntimeError):
    """A release that must not be used, with the reason."""


def asset_name(manifest: dict) -> str:
    cutoff = datetime.fromisoformat(manifest["training_cutoff"]).astimezone(UTC).strftime("%Y%m%d")
    return f"{ASSET_PREFIX}{manifest['feature_schema']}-{cutoff}-{manifest['sha256'][:12]}{ASSET_SUFFIX}"


def is_compatible_asset(name: str) -> bool:
    return name.startswith(f"{ASSET_PREFIX}{FEATURE_SCHEMA}-") and name.endswith(ASSET_SUFFIX)


def package(model_dir: Path, out_dir: Path) -> Path:
    """Write a release archive of a saved model (checked by loading it first)."""
    model = WeatherModel.load(model_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / asset_name(model.manifest)
    with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        names = [*MEMBERS, *(QUANTILE_FILES[q] for q in sorted(model.quantiles))]
        for name in names:
            data = (model_dir / name).read_bytes()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    return path


def extract(archive: Path, target: Path) -> None:
    """Unpack exactly the expected files; anything else (links, paths, extras) is refused."""
    target.mkdir(parents=True, exist_ok=False)
    seen: set[str] = set()
    total = 0
    with tarfile.open(archive, "r:gz") as tar:
        # Iterate lazily (not getmembers()), so a hostile archive with huge numbers of
        # headers is refused after the first unexpected one instead of being indexed whole.
        for count, member in enumerate(tar, start=1):
            if count > MAX_ARCHIVE_MEMBERS:
                raise ReleaseError("archive has too many members")
            if member.name not in (*MEMBERS, *OPTIONAL_MEMBERS) or member.name in seen:
                raise ReleaseError(f"unexpected archive member {member.name!r}")
            if not member.isreg():
                raise ReleaseError(f"archive member {member.name!r} is not a regular file")
            if member.size > MAX_MEMBER_BYTES:
                raise ReleaseError(f"archive member {member.name!r} is too large")
            total += member.size
            if total > MAX_ARCHIVE_BYTES:
                raise ReleaseError("archive is too large")
            source = tar.extractfile(member)
            if source is None:
                raise ReleaseError(f"cannot read {member.name!r}")
            (target / member.name).write_bytes(source.read(MAX_MEMBER_BYTES + 1))
            seen.add(member.name)
    if not set(MEMBERS) <= seen:
        raise ReleaseError(f"archive lacks {sorted(set(MEMBERS) - seen)}")


def signer_identity(repo: str, tag: str) -> str:
    return f"https://github.com/{repo}/{WORKFLOW_PATH}@refs/tags/{tag}"


def verify_signature(archive: Path, bundle: Path, repo: str, tag: str) -> None:
    """Check the Sigstore bundle: signed by this repo's model-release workflow for this tag."""
    from sigstore.errors import Error as SigstoreError
    from sigstore.models import Bundle
    from sigstore.verify import Verifier, policy

    expected = policy.AllOf(
        [
            policy.OIDCIssuerV2(GITHUB_ISSUER),
            policy.OIDCSourceRepositoryURI(f"https://github.com/{repo}"),
            policy.OIDCBuildSignerURI(signer_identity(repo, tag)),
        ]
    )
    try:
        parsed = Bundle.from_json(bundle.read_bytes())  # before any network use
        Verifier.production().verify_artifact(archive.read_bytes(), parsed, expected)
    except (SigstoreError, ValueError) as exc:
        raise ReleaseError(f"signature check failed: {exc}") from exc


@dataclass(frozen=True)
class Installed:
    directory: Path
    model: WeatherModel


def install(
    archive: Path,
    models_dir: Path,
    info: dict,
    locations: tuple[str, ...] | None = None,
) -> Installed:
    """Validate an already signature-checked archive and move it into place atomically."""
    final = models_dir / f"{RELEASE_DIR_PREFIX}{archive.name.removesuffix(ASSET_SUFFIX)}"
    if final.exists():
        raise ReleaseError(f"{final.name} is already installed")
    # A fresh staging directory per call: concurrent installers never share or clean up
    # each other's files. It is on the same file system, so the final rename is atomic.
    models_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".staging-{final.name}-", dir=models_dir))
    staging = work / "model"
    try:
        extract(archive, staging)
        try:
            model = WeatherModel.load(staging, locations)
        except (ModelError, KeyError, ValueError) as exc:
            raise ReleaseError(f"model does not load: {exc}") from exc
        (staging / RELEASE_INFO).write_text(json.dumps(info, indent=2, sort_keys=True), encoding="utf-8")
        staging.rename(final)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return Installed(final, model)


def release_dirs(models_dir: Path) -> list[Path]:
    """Installed release models, newest training cutoff first."""
    found = []
    for directory in models_dir.glob(f"{RELEASE_DIR_PREFIX}*"):
        try:
            manifest = json.loads((directory / MANIFEST_FILE).read_text(encoding="utf-8"))
            info = json.loads((directory / RELEASE_INFO).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        found.append((manifest.get("training_cutoff", ""), info.get("published_at", ""), directory))
    return [d for _, _, d in sorted(found, reverse=True)]


def prune(models_dir: Path, keep: int = 3) -> list[Path]:
    """Remove all but the newest `keep` release models (the older ones are for rollback)."""
    removed = []
    for directory in release_dirs(models_dir)[keep:]:
        shutil.rmtree(directory)
        removed.append(directory)
    return removed
