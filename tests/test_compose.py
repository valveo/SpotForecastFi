"""docker-compose.yml gives each service only the secrets it needs (issue #30)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SECRETS = {
    "POSTGRES_PASSWORD": "pg-owner-secret",
    "API_DB_PASSWORD": "api-readonly-secret",
    "FINGRID_API_KEY": "fingrid-secret",
    "ENTSOE_API_TOKEN": "entsoe-secret",
    "ADMIN_TOKEN": "admin-secret",
}
# Which secret values each service may see.
ALLOWED = {
    "db": {"pg-owner-secret"},
    "migrate": {"pg-owner-secret", "api-readonly-secret"},
    "archiver": {"fingrid-secret"},
    "collector": {"pg-owner-secret", "fingrid-secret", "entsoe-secret"},
    "model-updater": set(),  # no secrets: only public GitHub Releases
    "forecaster": {"pg-owner-secret"},
    "api": {"api-readonly-secret", "admin-secret"},
    "trainer": {"pg-owner-secret"},
}


def _has_compose() -> bool:
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _has_compose(), reason="docker compose not installed")
def test_services_get_only_their_secrets(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in SECRETS.items()))
    out = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(env_file),
            "--profile",
            "trainer",
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, "docker compose config failed"  # output not shown: it holds the secrets
    services = json.loads(out.stdout)["services"]
    assert set(services) == set(ALLOWED)
    for name, service in services.items():
        assert "env_file" not in service, name
        values = set((service.get("environment") or {}).values())
        seen = values & set(SECRETS.values())
        assert seen == ALLOWED[name], f"{name} sees unexpected secrets: {sorted(seen ^ ALLOWED[name])}"
    api = services["api"]["environment"]
    assert api["POSTGRES_USER"] == "spotforecast_api"
