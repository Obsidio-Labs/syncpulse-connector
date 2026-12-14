"""Guard rails for deploy/.

The install template's VM file stays DRY_RUN and secret-free and trusts only the proxy subnet;
the one project the scripts refuse never appears under deploy/ (only the sha256 of its id).
The scripts themselves are tested in tests/test_gcp_scripts.py."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
def _refused_hash() -> str:
    lib = (DEPLOY / "gcp" / "lib.sh").read_text(encoding="utf-8")
    m = re.search(r'^REFUSED_PROJECT_SHA256="([0-9a-f]{64})"$', lib, re.M)
    assert m, "lib.sh lost its refused-project hash"
    return m.group(1)


def test_the_refused_project_never_appears_under_deploy():
    """Every word under deploy/ is hashed and compared with the refused project's hash, so the
    id itself is never written here either."""
    refused = _refused_hash()
    for path in DEPLOY.rglob("*"):
        if path.is_file() and path.suffix in (".md", ".yaml", ".py", ".sh", ""):
            for word in set(re.findall(r"[a-z0-9][a-z0-9-]*", path.read_text(encoding="utf-8"))):
                assert hashlib.sha256(word.encode()).hexdigest() != refused, path


def test_cloud_init_template_is_dry_run_secret_free_and_trusts_only_the_proxy_subnet():
    yaml = pytest.importorskip("yaml")
    text = (DEPLOY / "gcp" / "cloud-init.yaml").read_text(encoding="utf-8")
    assert text.startswith("#cloud-config\n")
    doc = yaml.safe_load(text)
    env = next(f["content"] for f in doc["write_files"]
               if f["path"] == "/etc/syncpulse/connector.env")
    lines = dict(line.split("=", 1) for line in env.strip().splitlines())
    # the mode is rendered from syncpulse-mode: only "live" gives false
    assert lines["OBSIDIO_DRY_RUN"] == "__DRY_RUN__"
    assert lines["OBSIDIO_FEED_URL"] == "https://feed.obsidiolabs.com"
    assert lines["OBSIDIO_UI_PUBLIC_URL"] == "__PUBLIC_URL__"
    assert lines["OBSIDIO_UI_TRUSTED_PROXIES"] == "__PROXY_RANGE__"
    assert "OBSIDIO_FEED_API_KEY" not in text  # never an env key (it would win over the stored key)
    assert not re.search(r"obs_feed_|obs_setup_|EAA|ya29\.|GOCSPX-|1//", text)
    assert set(re.findall(r"__[A-Z_]+__", text)) == {
        "__PUBLIC_URL__", "__PROXY_RANGE__", "__IMAGE__", "__REGISTRY_HOST__", "__DRY_RUN__",
        "__OS_IMAGE__", "__OS_IMAGE_DATE__", "__OS_CHECKED_DATE__"}
    # lib.sh fills the proxy range with the proxy subnet (the /26), nothing wider
    lib = (DEPLOY / "gcp" / "lib.sh").read_text(encoding="utf-8")
    assert 'PROXY_RANGE="${CIDR_BASE}.1.0/26"' in lib
    # DRY RUN unless the stored mode is exactly "live"
    assert 'dry_run_value() { if [ "$MODE" = live ]; then echo false; else echo true; fi; }' in lib
    assert 'MODE="dry-run"' in lib
    assert '-e "s#__PROXY_RANGE__#${PROXY_RANGE}#"' in lib


def test_the_install_template_uses_the_new_names():
    """No resource name of the earlier manual deployment; the template keeps only the data
    disk's device name / file-system label `obsidio-data` (an existing disk)."""
    for path in (DEPLOY / "gcp").iterdir():
        text = path.read_text(encoding="utf-8")
        for old in ("obsidio-connector", "obsidio-net", "obsidio-vm", "obsidio-proxy",
                    "/etc/obsidio",
                    "/mnt/disks/obsidio", "Obsidio Sync Connector"):
            assert old not in text, (path.name, old)
    unit = (DEPLOY / "gcp" / "cloud-init.yaml").read_text(encoding="utf-8")
    assert "Description=SyncPulse Connector" in unit and "--name syncpulse-connector" in unit


def test_proxy_image_is_stdlib_only():
    dockerfile = (DEPLOY / "ui-proxy" / "Dockerfile").read_text(encoding="utf-8")
    assert "RUN pip" not in dockerfile and "requirements" not in dockerfile
    assert "USER proxyuser" in dockerfile
    source = (DEPLOY / "ui-proxy" / "proxy.py").read_text(encoding="utf-8")
    imports = set(re.findall(r"^(?:import|from) ([a-z_.]+)", source, re.M))
    assert imports <= {"__future__", "http.client", "http.server", "logging", "os", "re",
                       "signal", "socket", "sys", "time", "urllib.parse"}, imports


def test_every_gcp_script_is_committed_executable():
    """Every deploy/gcp/*.sh is in git with mode 100755 (restore.sh went in as
    100644 from Windows, where git doesn't record chmod; a clone would refuse ./restore.sh).
    Reads the index, so it fails as soon as such a file is staged. Fix:
    git update-index --chmod=+x deploy/gcp/<file>.sh"""
    git = shutil.which("git")
    repo = DEPLOY.parent
    if git is None or not (repo / ".git").exists():
        pytest.skip("not a git checkout")
    out = subprocess.run(
        [git, "ls-files", "-s", "--", "deploy/gcp/*.sh"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    modes = {line.split("	", 1)[1]: line.split()[0] for line in out.splitlines()}
    on_disk = {f"deploy/gcp/{f.name}" for f in (DEPLOY / "gcp").glob("*.sh")}
    assert on_disk <= modes.keys(), f"scripts not in git: {sorted(on_disk - modes.keys())}"
    wrong = {path: mode for path, mode in modes.items() if mode != "100755"}
    assert not wrong, f"not committed as 100755 (git update-index --chmod=+x): {wrong}"
