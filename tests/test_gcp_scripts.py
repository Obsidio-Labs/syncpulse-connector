"""Offline tests of the Google Cloud install scripts (deploy/gcp/*.sh).

The scripts run under bash with a fake gcloud / cosign / crane / curl on PATH
(tests/gcp_shim/fake_cloud.py): a file-backed model of one project that records every call.
Nothing here reaches a network; the fake curl fails if it is ever called.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GCP = ROOT / "deploy" / "gcp"
SHIM = ROOT / "tests" / "gcp_shim" / "fake_cloud.py"
GOLDEN = ROOT / "tests" / "golden" / "gcp-install-dry-run.txt"
GOLDEN_MODE = ROOT / "tests" / "golden" / "gcp-mode-dry-run.txt"
GOLDEN_OS = ROOT / "tests" / "golden" / "gcp-update-os-dry-run.txt"
P = "customer-proj-1"
D1 = "sha256:" + "a" * 64
D2 = "sha256:" + "b" * 64
D3 = "sha256:" + "c" * 64
D4 = "sha256:" + "d" * 64
MUTATING = {
    "create",
    "deploy",
    "update",
    "delete",
    "add-metadata",
    "start",
    "stop",
    "snapshot",
    "add-resource-policies",
    "add-iam-policy-binding",
    "enable",
    "attach-disk",
    "detach-disk",
    "set-disk-auto-delete",
    "add-labels",
}
TODAY = "2026-12-10"


def _find_bash() -> str | None:
    if os.environ.get("SYNCPULSE_TEST_BASH"):
        return os.environ["SYNCPULSE_TEST_BASH"]
    if os.name == "nt":
        for c in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe"):
            if Path(c).exists():
                return c
        return None  # System32\bash.exe is WSL: not this
    return shutil.which("bash")


BASH = _find_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash (Git Bash on Windows)")


class Cloud:
    """One fake project: a state dir, the wrappers on PATH, and a runner."""

    def __init__(self, tmp: Path) -> None:
        self.dir = tmp
        self.gcp = GCP
        self.bin = tmp / "bin"
        self.state = tmp / "state"
        self.bin.mkdir()
        self.state.mkdir()
        # the shim is stdlib-only: the base interpreter skips the venv launcher (one process less)
        py = getattr(sys, "_base_executable", sys.executable).replace("\\", "/")
        shim = str(SHIM).replace("\\", "/")
        for tool in ("gcloud", "cosign", "crane", "curl"):
            w = self.bin / tool
            w.write_bytes(f'#!/usr/bin/env bash\nexec "{py}" -S -E "{shim}" {tool} "$@"\n'.encode())
            w.chmod(0o755)

    def set(self, **values) -> None:
        path = self.state / "state.json"
        state = json.loads(path.read_text()) if path.exists() else {}
        state.update(values)
        path.write_text(json.dumps(state))

    def resources(self) -> dict:
        path = self.state / "state.json"
        return json.loads(path.read_text()).get("resources", {}) if path.exists() else {}

    def calls(self) -> list[list[str]]:
        path = self.state / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def run(
        self, script: str, *args: str, confirm: str | None = P, **extra_env: str
    ) -> tuple[subprocess.CompletedProcess, list]:
        before = len(self.calls())
        env = dict(os.environ)
        env.update(
            SHIM_STATE=str(self.state),
            SYNCPULSE_TEST_TOOLS="1",
            SYNCPULSE_POLL_SECONDS="0",
            SYNCPULSE_TEST_TODAY=TODAY,
            PATH=str(self.bin) + os.pathsep + env.get("PATH", ""),
        )
        env.update(extra_env)
        proc = subprocess.run(
            [BASH, str(self.gcp / script).replace("\\", "/"), *args],
            input=(confirm + "\n") if confirm is not None else "",
            capture_output=True,
            text=True,
            env=env,
            timeout=600,
        )
        return proc, self.calls()[before:]


OS1 = "cos-stable-117-18613-164-38"  # the fake's default newest image (published 2026-11-20)
OS2 = "cos-stable-121-19000-1-2"


def vm_user_data(resources: dict, prefix: str = "syncpulse") -> str:
    return resources[f"compute instances||{prefix}-connector"]["metadata"].get("user-data", "")


def gcloud_calls(calls):
    return [c[1:] for c in calls if c[0] == "gcloud"]


def mutating(calls):
    out = []
    for c in gcloud_calls(calls):
        pos = [a for a in c if not a.startswith("--")]
        if pos[:4] == ["beta", "services", "identity", "create"]:
            out.append(c)
            continue
        if any(p in MUTATING for p in pos):
            out.append(c)
    return out


def verb_line(c):
    return " ".join(a for a in c if not a.startswith("--"))


def install_args(prefix="syncpulse", d1=D1, d2=D2, *extra):
    return (
        f"--project={P}",
        f"--prefix={prefix}",
        "--version=0.1.0",
        f"--connector-digest={d1}",
        f"--proxy-digest={d2}",
        *extra,
    )


# --- refusals --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "script", ["install.sh", "update.sh", "uninstall.sh", "status.sh", "restore.sh"]
)
def test_refuses_without_an_explicit_project(tmp_path, script):
    cloud = Cloud(tmp_path)
    proc, calls = cloud.run(script)
    assert proc.returncode != 0
    assert "give the Google Cloud project explicitly" in proc.stderr
    assert calls == []


@pytest.mark.parametrize(
    "script", ["install.sh", "update.sh", "uninstall.sh", "status.sh", "restore.sh"]
)
def test_refuses_the_production_project(tmp_path, script):
    """The scripts refuse one project by the sha256 of its id (so the id is never written
    here). Proven on a copy of the scripts whose refused hash is that of a stand-in id; the
    shipped hash is checked against the real id where that id is known."""
    refused = "refused-example-project"
    copy = tmp_path / "gcp"
    shutil.copytree(GCP, copy)
    lib = (copy / "lib.sh").read_text(encoding="utf-8")
    shipped = re.search(r'^REFUSED_PROJECT_SHA256="([0-9a-f]{64})"$', lib, re.M)
    assert shipped, "lib.sh lost its refused-project hash"
    stand_in = hashlib.sha256(refused.encode()).hexdigest()
    (copy / "lib.sh").write_bytes(lib.replace(shipped.group(1), stand_in).encode("utf-8"))
    cloud = Cloud(tmp_path)
    cloud.gcp = copy
    proc, calls = cloud.run(script, f"--project={refused}", confirm=refused)
    assert proc.returncode != 0
    assert "must never run the connector install" in proc.stderr
    assert calls == []


def test_refuses_when_the_project_id_is_not_typed(tmp_path):
    cloud = Cloud(tmp_path)
    proc, calls = cloud.run("install.sh", *install_args(), confirm="something-else")
    assert proc.returncode != 0 and "was not typed" in proc.stderr
    assert mutating(calls) == []


# --- the full life cycle in one project ------------------------------------------------------


@pytest.fixture(scope="module")
def life(tmp_path_factory):
    cloud = Cloud(tmp_path_factory.mktemp("life"))
    out = {"cloud": cloud}
    out["install"] = cloud.run("install.sh", *install_args())
    out["install_state"] = cloud.resources()
    out["again"] = cloud.run("install.sh", *install_args())
    out["update"] = cloud.run("update.sh", *install_args("syncpulse", D3, D4))
    out["after_update"] = cloud.resources()
    out["uninstall"] = cloud.run("uninstall.sh", f"--project={P}", "--prefix=syncpulse")
    out["after_uninstall"] = cloud.resources()
    out["reinstall"] = cloud.run("install.sh", *install_args("syncpulse", D3, D4))
    out["delete"] = cloud.run(
        "uninstall.sh",
        f"--project={P}",
        "--prefix=syncpulse",
        "--delete-data",
        confirm=f"{P}\ndelete syncpulse-data",
    )
    out["after_delete"] = cloud.resources()
    return out


def test_first_install_creates_the_expected_resources(life):
    proc, calls = life["install"]
    assert proc.returncode == 0, proc.stdout + proc.stderr
    creates = sorted(verb_line(c) for c in mutating(calls))
    assert creates == sorted(
        [
            "artifacts repositories add-iam-policy-binding syncpulse-images",
            "artifacts repositories create syncpulse-images",
            "beta services identity create",
            "compute addresses create syncpulse-vm-ip",
            "compute disks add-resource-policies syncpulse-data",
            "compute disks create syncpulse-data",
            "compute instances create syncpulse-connector",
            "compute network-firewall-policies associations create",
            "compute network-firewall-policies create syncpulse-fw",
            *[
                f"compute network-firewall-policies rules create {p}"
                for p in (100, 110, 1000, 1010, 1200, 2000)
            ],
            "compute networks create syncpulse-net",
            "dns managed-zones create syncpulse-googleapis",
            "dns managed-zones create syncpulse-pkg-dev",
            "dns record-sets create private.googleapis.com.",
            "dns record-sets create *.googleapis.com.",
            "dns record-sets create pkg.dev.",
            "dns record-sets create *.pkg.dev.",
            "compute networks subnets create syncpulse-proxy",
            "compute networks subnets create syncpulse-vm",
            "compute resource-policies create snapshot-schedule syncpulse-daily",
            "compute routers create syncpulse-router",
            "compute routers nats create syncpulse-nat",
            "iam service-accounts create syncpulse-proxy",
            "iam service-accounts create syncpulse-vm",
            "iap web add-iam-policy-binding",
            "run deploy syncpulse-ui",
            "run services add-iam-policy-binding syncpulse-ui",
            "services enable compute.googleapis.com run.googleapis.com iap.googleapis.com "
            "artifactregistry.googleapis.com networksecurity.googleapis.com logging.googleapis.com "
            "cloudresourcemanager.googleapis.com dns.googleapis.com googleads.googleapis.com "
            "displayvideo.googleapis.com "
            "doubleclickbidmanager.googleapis.com",
        ]
    )
    assert "https://syncpulse-ui-123456789012.europe-west1.run.app" in proc.stdout
    assert "obs_setup_" in proc.stdout and "DRY RUN" in proc.stdout


def test_every_resource_carries_the_owner_marker(life):
    res = life["after_update"]
    for key, r in res.items():
        kind = key.split("|")[0]
        flags = r["flags"]
        if kind in (
            "compute routers nats",
            "compute network-firewall-policies associations",
            "dns record-sets",
        ):
            continue  # no labels or description: owned through their router / policy / zone
        if r.get("boot_disk_of_create") and "--labels" not in flags:
            continue  # the VM's first boot disk: the documented exception (labelled at 1st swap)
        marker = "install=syncpulse" in flags.get("--labels", "") or flags.get(
            "--description", ""
        ).startswith("syncpulse-connector install=syncpulse")
        assert marker, key


def test_the_vm_has_no_public_address_and_runs_dry_run_by_digest(life):
    proc, calls = life["install"]
    create = next(
        c
        for c in gcloud_calls(calls)
        if verb_line(c) == "compute instances create syncpulse-connector"
    )
    assert "--no-address" in create
    assert any(
        a == f"--metadata=enable-oslogin=TRUE,syncpulse-image="
        f"europe-west1-docker.pkg.dev/{P}/syncpulse-images/syncpulse-connector@{D1},"
        f"syncpulse-mode=dry-run,syncpulse-os-image={OS1},syncpulse-os-date=2026-11-20,"
        f"syncpulse-os-checked={TODAY},cos-update-strategy=update_disabled"
        for a in create
    )
    # the exact newest image, never the family (the record is the image used)
    assert f"--image={OS1}" in create and "--image-project=cos-cloud" in create
    assert not [a for a in create if a.startswith("--image-family")]
    text = (GCP / "cloud-init.yaml").read_text()
    assert "OBSIDIO_DRY_RUN=__DRY_RUN__" in text and "__IMAGE__" in text
    ud = vm_user_data(life["install_state"])
    assert "OBSIDIO_DRY_RUN=true" in ud and f"OBSIDIO_HOST_OS_CHECKED_DATE={TODAY}" in ud


def test_images_are_verified_then_copied_and_compared_before_any_vm(life):
    _, calls = life["install"]
    tools = [c for c in calls if c[0] in ("cosign", "crane")]
    assert [c[1] for c in tools] == ["auth", "verify", "verify", "copy", "copy", "digest", "digest"]
    verify = tools[1]
    assert verify[2] == f"ghcr.io/obsidio-labs/syncpulse-connector@{D1}"
    assert "--certificate-identity" in verify
    assert (
        "https://github.com/Obsidio-Labs/syncpulse-connector/.github/workflows/release.yml"
        "@refs/tags/v0.1.0"
    ) in verify
    order = [c[0] if c[0] != "gcloud" else verb_line(c[1:]) for c in calls]
    assert order.index("cosign") < order.index("compute instances create syncpulse-connector")
    assert not [c for c in calls if c[0] == "curl"]


def test_every_gcloud_call_names_the_project(life):
    for phase in ("install", "again", "update", "uninstall", "reinstall", "delete"):
        for c in gcloud_calls(life[phase][1]):
            assert f"--project={P}" in c, (phase, c)


def test_a_second_run_creates_nothing(life):
    proc, calls = life["again"]
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert mutating(calls) == []


def test_the_policy_attachment_is_read_from_describe(life, tmp_path):
    # Found in a live run: "gcloud compute network-firewall-policies associations list" does not
    # exist (only organisation policies have it). The scripts hid the error, saw no attachment
    # and the re-run tried to create it again ("An association with that name already
    # exists"). The attachments are read from the policy's describe instead.
    for phase in ("install", "again", "uninstall", "reinstall", "delete"):
        for c in gcloud_calls(life[phase][1]):
            assert verb_line(c) != "compute network-firewall-policies associations list", phase
    assert "ok      policy attached to syncpulse-net" in life["again"][0].stdout
    removed = [verb_line(c) for c in mutating(life["uninstall"][1])]
    assert "compute network-firewall-policies associations delete" in removed
    assert removed.index("compute network-firewall-policies associations delete") < removed.index(
        "compute network-firewall-policies delete syncpulse-fw"
    )
    # the fake refuses the non-existent command, as gcloud does
    cloud = Cloud(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(SHIM), "gcloud", "compute", "network-firewall-policies",
         "associations", "list", "--firewall-policy=syncpulse-fw", "--global-firewall-policy",
         f"--project={P}"],
        capture_output=True, text=True,
        env={**os.environ, "SHIM_STATE": str(cloud.state), "CLOUDSDK_CORE_DISABLE_PROMPTS": "1"},
    )
    assert proc.returncode == 97, proc.stderr


def test_gcloud_never_prompts():
    # A describe of a not-yet-enabled API (dns) made gcloud ask "enable and retry?
    # (y/N)" behind 2>/dev/null, and the dry run hung. lib.sh turns prompts off for every call;
    # the fake gcloud refuses any call made with prompts on (exit 96).
    assert "export CLOUDSDK_CORE_DISABLE_PROMPTS=1" in (GCP / "lib.sh").read_text()


def test_update_changes_only_the_image_and_vm_metadata(life):
    proc, calls = life["update"]
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert [verb_line(c) for c in mutating(calls)] == [
        "compute instances stop syncpulse-connector",
        "compute disks snapshot syncpulse-data",
        "compute instances add-metadata syncpulse-connector",
        "compute instances start syncpulse-connector",
        "run deploy syncpulse-ui",
    ]
    lines = [verb_line(c) for c in gcloud_calls(calls)]
    window = next(i for i, c in enumerate(gcloud_calls(calls)) if "open-windows" in " ".join(c))
    assert window < lines.index("compute instances stop syncpulse-connector")
    vm = life["after_update"]["compute instances||syncpulse-connector"]
    assert vm["metadata"]["syncpulse-image"].endswith(D3)
    assert life["after_update"]["run services||syncpulse-ui"]["flags"]["--image"].endswith(D4)
    assert "compute disks||syncpulse-data" in life["after_update"]


def test_uninstall_keeps_the_data_and_removes_the_rest(life):
    proc, calls = life["uninstall"]
    assert proc.returncode == 0, proc.stdout + proc.stderr
    left = sorted(k.split("|")[0] + " " + k.split("|")[2] for k in life["after_uninstall"])
    assert left[:2] == ["compute disks syncpulse-data", "compute resource-policies syncpulse-daily"]
    assert (
        all(x.startswith("compute snapshots syncpulse-pre-update-") for x in left[2:])
        and len(left) == 3
    )


def test_reinstall_reuses_the_kept_disk(life):
    proc, calls = life["reinstall"]
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = [verb_line(c) for c in mutating(calls)]
    assert "compute disks create syncpulse-data" not in lines
    assert "compute instances create syncpulse-connector" in lines
    assert "kept from an earlier install" in proc.stdout


def test_uninstall_delete_data_removes_everything(life):
    proc, _ = life["delete"]
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert life["after_delete"] == {}


def test_delete_data_needs_the_typed_confirmation(installed):
    cloud = installed
    proc, calls = cloud.run("uninstall.sh", f"--project={P}", "--delete-data", confirm=f"{P}\nyes")
    assert proc.returncode != 0 and "not confirmed" in proc.stderr
    assert mutating(calls) == []


# --- prefixes and foreign resources ----------------------------------------------------------


def test_two_prefixes_never_touch_each_other(installed):
    cloud = installed  # prefix "syncpulse" is installed; add "bbb", then remove "syncpulse"
    proc, _ = cloud.run("install.sh", *install_args("bbb", D1, D2, "--cidr-base=10.20"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    b_before = {k: v for k, v in cloud.resources().items() if "bbb-" in k}
    assert len(b_before) > 20
    proc, calls = cloud.run(
        "uninstall.sh",
        f"--project={P}",
        "--prefix=syncpulse",
        "--delete-data",
        confirm=f"{P}\ndelete syncpulse-data",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert all("bbb-" not in " ".join(c) for c in mutating(calls))
    assert {k: v for k, v in cloud.resources().items() if "bbb-" in k} == b_before
    assert not [k for k in cloud.resources() if "syncpulse-" in k]


def test_an_unlabelled_resource_with_our_name_stops_the_install_before_any_change(tmp_path):
    cloud = Cloud(tmp_path)
    # an earlier, unlabelled deployment's Cloud Run service called syncpulse-ui
    cloud.set(resources={"run services||syncpulse-ui": {"name": "syncpulse-ui", "flags": {}}})
    proc, calls = cloud.run("install.sh", *install_args())
    assert proc.returncode != 0
    assert "Cloud Run service syncpulse-ui already exists in project" in proc.stderr
    assert "not made by this install" in proc.stderr and "nothing was changed" in proc.stderr
    assert mutating(calls) == []


def test_uninstall_leaves_foreign_resources_alone(tmp_path):
    cloud = Cloud(tmp_path)
    cloud.set(
        resources={
            "compute networks||syncpulse-net": {
                "name": "syncpulse-net",
                "flags": {"--description": "theirs"},
            }
        }
    )
    proc, calls = cloud.run("uninstall.sh", f"--project={P}")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "skip    network syncpulse-net" in proc.stdout
    assert mutating(calls) == []


# --- the open-window gate -------------------------------------------------

OPEN = "open_windows=1\nnext_ends_at=2026-12-01T10:00:00Z\nrestores_pending=0"
CLOSED = "open_windows=0\nnext_ends_at=-\nrestores_pending=0"


@pytest.fixture(scope="module")
def installed_state(tmp_path_factory) -> str:
    """One default install, run once; tests start from a copy of its state."""
    cloud = Cloud(tmp_path_factory.mktemp("installed"))
    proc, _ = cloud.run("install.sh", *install_args())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return (cloud.state / "state.json").read_text()


@pytest.fixture
def installed(tmp_path, installed_state) -> Cloud:
    cloud = Cloud(tmp_path)
    (cloud.state / "state.json").write_text(installed_state)
    return cloud


def test_update_waits_for_open_windows_to_end(installed):
    cloud = installed
    cloud.set(windows_queue=[OPEN, OPEN, CLOSED])
    proc, calls = cloud.run("update.sh", *install_args("syncpulse", D3, D4))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.count("window(s) open, next ends at 2026-12-01T10:00:00Z") == 2
    checks = [i for i, c in enumerate(gcloud_calls(calls)) if "open-windows" in " ".join(c)]
    stop = [verb_line(c) for c in gcloud_calls(calls)].index(
        "compute instances stop syncpulse-connector"
    )
    assert len(checks) == 3 and checks[-1] < stop


def test_update_refuses_while_a_window_stays_open(installed):
    cloud = installed
    cloud.set(windows_queue=[OPEN] * 5)
    proc, calls = cloud.run("update.sh", *install_args("syncpulse", D3, D4), "--wait-minutes=2")
    assert proc.returncode != 0
    assert "still open after 2 minutes" in proc.stderr and "--force" in proc.stderr
    assert mutating(calls) == []


def test_update_force_goes_ahead_with_a_warning(installed):
    cloud = installed
    cloud.set(windows_queue=[OPEN])
    proc, calls = cloud.run("update.sh", *install_args("syncpulse", D3, D4), "--force")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "WARNING: 1 window(s) are open" in proc.stdout and "delayed" in proc.stdout
    assert "compute instances stop syncpulse-connector" in [verb_line(c) for c in mutating(calls)]


def test_update_refuses_when_the_windows_cant_be_checked(installed):
    cloud = installed
    cloud.set(ssh_fail=True)
    proc, calls = cloud.run("update.sh", *install_args("syncpulse", D3, D4))
    assert proc.returncode != 0 and "could not check the connector's open windows" in proc.stderr
    assert mutating(calls) == []


def test_uninstall_refuses_while_a_window_is_open(installed):
    cloud = installed
    cloud.set(windows_queue=[OPEN] * 5)
    proc, calls = cloud.run("uninstall.sh", f"--project={P}", "--wait-minutes=1")
    assert proc.returncode != 0 and "still open" in proc.stderr
    assert mutating(calls) == []


def test_update_to_the_same_version_changes_nothing(installed):
    cloud = installed
    proc, calls = cloud.run("update.sh", *install_args())
    assert proc.returncode == 0 and "Already on 0.1.0" in proc.stdout
    assert mutating(calls) == []


# --- images ----------------------------------------------------------------------------------


def test_a_bad_signature_stops_before_any_vm(tmp_path):
    cloud = Cloud(tmp_path)
    cloud.set(cosign_fail=True)
    proc, calls = cloud.run("install.sh", *install_args())
    assert proc.returncode != 0 and "signature did not verify" in proc.stderr
    assert not [c for c in mutating(calls) if "instances" in c or "deploy" in c]


def test_a_changed_digest_after_copy_stops(tmp_path):
    cloud = Cloud(tmp_path)
    cloud.set(crane_wrong_digest=D4)
    proc, calls = cloud.run("install.sh", *install_args())
    assert proc.returncode != 0 and "different digest" in proc.stderr
    assert not [c for c in mutating(calls) if "instances" in c]


def test_test_key_mode_verifies_with_the_given_public_key(tmp_path):
    cloud = Cloud(tmp_path)
    key = tmp_path / "test.pub"
    key.write_text("-----BEGIN PUBLIC KEY-----\n")
    src = "europe-west1-docker.pkg.dev/example-project/gate-staging"
    proc, calls = cloud.run(
        "install.sh",
        *install_args(
            "gate",
            D1,
            D2,
            "--cidr-base=10.20",
            f"--source-registry={src}",
            f"--cosign-pubkey={str(key).replace(chr(92), '/')}",
        ),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    verify = [c for c in calls if c[0] == "cosign"]
    assert verify and all("--key" in c and "--insecure-ignore-tlog" in c for c in verify)
    assert verify[0][-1] == f"{src}/syncpulse-connector@{D1}"


# --- egress policy modes ---------------------------------------------------------------------


def test_egress_modes_converge_rule_2000(installed):
    cloud = installed
    proc, calls = cloud.run("install.sh", *install_args("syncpulse", D1, D2, "--egress-policy=log"))
    assert [verb_line(c) for c in mutating(calls)] == [
        "compute network-firewall-policies rules update 2000"
    ]
    rule = cloud.resources()["compute network-firewall-policies rules|syncpulse-fw|2000"]
    assert rule["flags"]["--action"] == "allow"
    proc, calls = cloud.run("install.sh", *install_args("syncpulse", D1, D2, "--egress-policy=off"))
    assert [verb_line(c) for c in mutating(calls)] == [
        "compute network-firewall-policies rules delete 2000"
    ]
    proc, calls = cloud.run("install.sh", *install_args())
    assert [verb_line(c) for c in mutating(calls)] == [
        "compute network-firewall-policies rules create 2000"
    ]
    assert (
        cloud.resources()["compute network-firewall-policies rules|syncpulse-fw|2000"]["flags"][
            "--action"
        ]
        == "deny"
    )


def test_the_egress_rules_allow_only_the_allowlist(installed):
    from agent.net import egress

    cloud = installed
    rules = {k.split("|")[2]: v["flags"] for k, v in cloud.resources().items() if " rules|" in k}
    google = {h for h in egress.PLATFORM_HOSTS if h.endswith(".googleapis.com")}
    assert set(rules["1000"]["--dest-fqdns"].split(",")) == (
        set(egress.PLATFORM_HOSTS) - google
    ) | {"feed.obsidiolabs.com"}
    # Every Google host (and the registry) goes through Private Google Access instead
    assert rules["1010"]["--dest-ip-ranges"] == "199.36.153.8/30"
    assert rules["1010"]["--layer4-configs"] == "tcp:443"
    assert rules["1010"]["--target-service-accounts"].startswith("syncpulse-vm@")
    assert "1100" not in rules
    assert rules["2000"] == {
        **rules["2000"],
        "--action": "deny",
        "--dest-ip-ranges": "0.0.0.0/0",
        "--layer4-configs": "all",
        "--direction": "EGRESS",
    }
    assert rules["100"]["--src-ip-ranges"] == "10.10.1.0/26"
    assert rules["110"]["--src-ip-ranges"] == "35.235.240.0/20"
    assert all("0.0.0.0/0" not in r.get("--src-ip-ranges", "") for r in rules.values())


# --- dry run ---------------------------------------------------------------------------------


def test_dry_run_changes_nothing_and_matches_the_golden_output(tmp_path):
    cloud = Cloud(tmp_path)
    proc, calls = cloud.run("install.sh", *install_args(), "--dry-run", confirm=None)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert mutating(calls) == [] and cloud.resources() == {}
    assert not [c for c in calls if c[0] in ("cosign", "crane", "curl")]
    out = re.sub(r"/tmp/tmp\.\w+", "<start-up file>", proc.stdout)
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(out, encoding="utf-8", newline="\n")
    assert out == GOLDEN.read_text(encoding="utf-8")


# --- static rules ----------------------------------------------------------------------------


def test_lib_fqdns_equal_the_connector_allowlist():
    from agent.net import egress

    text = (GCP / "lib.sh").read_text()
    block = re.search(r"CONNECTOR_FQDNS=\((.*?)\)", text, re.S).group(1)
    hosts = {h.strip('"') for h in block.split()}
    assert hosts == set(egress.PLATFORM_HOSTS) | {"$FEED_HOST"}
    assert 'FEED_HOST="feed.obsidiolabs.com"' in text


def test_gcloud_is_only_called_through_the_project_wrappers():
    direct = []
    for path in GCP.glob("*.sh"):
        for n, line in enumerate(path.read_text().splitlines(), 1):
            code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
            if re.search(r"(^|[;&|({]|\$\()\s*gcloud\s", code):
                direct.append((path.name, n, line.strip()))
    assert sorted(x[2] for x in direct) == sorted(
        [
            'gc_read() { gcloud "$@" --project="$PROJECT"; }',
            'gcloud "$@" --project="$PROJECT"',
        ]
    ), direct


def test_install_prints_the_sign_in_addresses_the_connector_uses():
    """The Google and TikTok redirect addresses printed at the end of the install are the
    connector's own callback paths (the customer registers them before signing in)."""
    from agent.oauth import google as google_oauth
    from agent.oauth import tiktok as tiktok_oauth

    install = (GCP / "install.sh").read_text()
    assert f"redirect URI $URL{google_oauth.CALLBACK_PATH}" in install
    assert f"redirect URL $URL{tiktok_oauth.CALLBACK_PATH}" in install


def test_pinned_tool_checksums_match_the_docs():
    lib = (GCP / "lib.sh").read_text()
    setup = (ROOT / "SETUP.md").read_text(encoding="utf-8")
    cosign = re.search(r'COSIGN_SHA256="([0-9a-f]{64})"', lib).group(1)
    assert cosign in setup and 'COSIGN_VERSION="v3.1.4"' in lib
    assert re.search(r'CRANE_SHA256="[0-9a-f]{64}"', lib)


@pytest.mark.skipif(
    shutil.which("shellcheck") is None, reason="shellcheck not installed (run as a container)"
)
def test_shellcheck_is_clean():
    # The release workflow's runner has its own shellcheck (0.9.0 on ubuntu-24.04), so this
    # runs there with that version; the container test below covers both versions locally.
    subprocess.run(
        ["shellcheck", "-x", *sorted(str(p) for p in GCP.glob("*.sh"))], check=True, cwd=GCP
    )


# The runner's version and the pinned one. Never pulled by the suite: `docker pull` them once.
SHELLCHECK_IMAGES = ("koalaman/shellcheck:v0.9.0", "koalaman/shellcheck:v0.11.0")


def _docker_with_local_image(image: str) -> str | None:
    docker = shutil.which("docker")
    if docker is None:
        return None
    try:
        found = subprocess.run(
            [docker, "image", "inspect", "--format", "{{.Id}}", image],
            capture_output=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return docker if found.returncode == 0 else None


@pytest.mark.parametrize("image", SHELLCHECK_IMAGES)
def test_shellcheck_container_is_clean(image):
    """Same check as above, through a local shellcheck image (no network), so a machine
    without a shellcheck binary (Windows) still runs it. Info-level findings count: the
    runner's binary fails on them too."""
    docker = _docker_with_local_image(image)
    if docker is None:
        pytest.skip(f"{image} not available locally (docker pull {image})")
    result = subprocess.run(
        [docker, "run", "--rm", "--network", "none", "-v", f"{GCP}:/mnt:ro", "-w", "/mnt",
         image, "-x", *sorted(p.name for p in GCP.glob("*.sh"))],
        capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# --- the read-only window check the scripts call ---------------------------------------------


def test_open_windows_cli_reports_open_windows(tmp_path, capsys):
    from agent.db import Database
    from agent.db.__main__ import main

    db = Database(tmp_path / "connector.db")
    with db.transaction() as conn:
        for wid, state, ends in (
            ("w1", "open", "2026-12-01T10:00:00Z"),
            ("w2", "open", "2026-12-01T09:30:00Z"),
            ("w3", "closed", "2026-12-01T08:00:00Z"),
        ):
            conn.execute(
                "INSERT INTO windows (window_id, campaign_ref, spot_ref, channel, detected_at, "
                "last_detected_at, ends_at, ends_at_raw, state, opened_event_id, last_event_id, "
                "created_at, closed_at) VALUES (?, 'c', 's', 'ch', '2026-12-01T07:00:00Z', "
                "'2026-12-01T07:00:00Z', ?, ?, ?, 1, 1, '2026-12-01T07:00:00Z', ?)",
                (wid, ends, ends, state, None if state == "open" else ends),
            )
    db.close()
    assert main(["open-windows", "--db", str(tmp_path / "connector.db")]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "open_windows=2",
        "next_ends_at=2026-12-01T09:30:00Z",
        "restores_pending=0",
    ]
    assert main(["open-windows", "--db", str(tmp_path / "missing.db")]) == 2


def test_open_windows_cli_is_read_only(tmp_path):
    from agent.db import Database
    from agent.db.__main__ import open_windows_report

    Database(tmp_path / "connector.db").close()
    before = (tmp_path / "connector.db").read_bytes()
    assert open_windows_report(tmp_path / "connector.db")["open_windows"] == 0
    with pytest.raises(sqlite3.OperationalError):
        sqlite3.connect(f"file:{(tmp_path / 'connector.db').as_posix()}?mode=ro", uri=True).execute(
            "CREATE TABLE x (a)"
        )
    assert (tmp_path / "connector.db").read_bytes() == before


# --- Google through Private Google Access ---------------------------------

ZONES = {
    "syncpulse-googleapis": ("googleapis.com.", {
        "private.googleapis.com./A": "199.36.153.8,199.36.153.9,199.36.153.10,199.36.153.11",
        "*.googleapis.com./CNAME": "private.googleapis.com.",
    }),
    "syncpulse-pkg-dev": ("pkg.dev.", {
        "pkg.dev./A": "199.36.153.8,199.36.153.9,199.36.153.10,199.36.153.11",
        "*.pkg.dev./CNAME": "pkg.dev.",
    }),
}


def test_google_goes_through_private_zones_on_the_install_network_only(installed):
    from agent.net import egress

    res = installed.resources()
    for zone, (dns_name, records) in ZONES.items():
        z = res[f"dns managed-zones||{zone}"]["flags"]
        assert z["--dns-name"] == dns_name and z["--visibility"] == "private"
        assert z["--networks"] == "syncpulse-net"  # this install's network and nothing else
        assert "install=syncpulse" in z["--labels"]
        for rec, data in records.items():
            name, rtype = rec.rsplit("/", 1)
            r = res[f"dns record-sets|{zone}/{rtype}|{name}"]["flags"]
            assert r["--rrdatas"] == data
    # every Google host of the in-app allowlist is a googleapis.com name, so the zone covers it
    google = {h for h in egress.PLATFORM_HOSTS if "google" in h}
    assert google and all(h.endswith(".googleapis.com") for h in google)
    sub = res["compute networks subnets||syncpulse-vm"]["flags"]
    assert "--enable-private-ip-google-access" in sub


def test_an_install_with_the_retired_registry_rule_converges(installed):
    cloud = installed
    path = cloud.state / "state.json"
    state = json.loads(path.read_text())
    res = state["resources"]
    for k in [k for k in res if k.startswith(("dns ", "compute network-firewall-policies rules|syncpulse-fw|1010"))]:
        del res[k]
    rule1000 = res["compute network-firewall-policies rules|syncpulse-fw|1000"]["flags"]
    rule1000["--dest-fqdns"] += ",googleads.googleapis.com,oauth2.googleapis.com"
    rule1000["--description"] = "syncpulse-connector install=syncpulse spec=old"
    res["compute network-firewall-policies rules|syncpulse-fw|1100"] = {
        "name": "1100",
        "flags": {"--dest-fqdns": "europe-west1-docker.pkg.dev",
                  "--description": "syncpulse-connector install=syncpulse spec=old"},
    }
    del res["compute networks subnets||syncpulse-vm"]["flags"]["--enable-private-ip-google-access"]
    path.write_text(json.dumps(state))
    proc, calls = cloud.run("install.sh", *install_args())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert sorted(verb_line(c) for c in mutating(calls)) == sorted([
        "compute networks subnets update syncpulse-vm",
        "dns managed-zones create syncpulse-googleapis",
        "dns managed-zones create syncpulse-pkg-dev",
        "dns record-sets create private.googleapis.com.",
        "dns record-sets create *.googleapis.com.",
        "dns record-sets create pkg.dev.",
        "dns record-sets create *.pkg.dev.",
        "compute network-firewall-policies rules update 1000",
        "compute network-firewall-policies rules create 1010",
        "compute network-firewall-policies rules delete 1100",
    ])
    order = [verb_line(c) for c in mutating(calls)]
    # the Google path exists before rule 1000 stops matching Google names
    assert order.index("compute network-firewall-policies rules create 1010") < order.index(
        "compute network-firewall-policies rules delete 1100"
    )
    assert max(i for i, c in enumerate(order) if c.startswith("dns ")) < order.index(
        "compute network-firewall-policies rules update 1000"
    )
    assert "delete  rule 1100 (retired" in proc.stdout
    proc, calls = cloud.run("install.sh", *install_args())
    assert proc.returncode == 0 and mutating(calls) == []


def test_a_changed_dns_record_is_converged(installed):
    cloud = installed
    path = cloud.state / "state.json"
    state = json.loads(path.read_text())
    state["resources"]["dns record-sets|syncpulse-pkg-dev/A|pkg.dev."]["flags"]["--rrdatas"] = "1.2.3.4"
    path.write_text(json.dumps(state))
    proc, calls = cloud.run("install.sh", *install_args())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert [verb_line(c) for c in mutating(calls)] == ["dns record-sets update pkg.dev."]


def test_a_zone_visible_to_another_network_stops_the_install(installed):
    cloud = installed
    path = cloud.state / "state.json"
    state = json.loads(path.read_text())
    state["resources"]["dns managed-zones||syncpulse-googleapis"]["flags"]["--networks"] = (
        "syncpulse-net,someone-elses-net"
    )
    path.write_text(json.dumps(state))
    proc, calls = cloud.run("install.sh", *install_args())
    assert proc.returncode != 0 and "visible to other networks" in proc.stderr
    assert not [c for c in mutating(calls) if "dns" in c]


def test_an_unlabelled_dns_zone_with_our_name_stops_the_install(tmp_path):
    cloud = Cloud(tmp_path)
    cloud.set(resources={"dns managed-zones||syncpulse-pkg-dev": {"name": "syncpulse-pkg-dev", "flags": {}}})
    proc, calls = cloud.run("install.sh", *install_args())
    assert proc.returncode != 0 and "DNS zone syncpulse-pkg-dev already exists" in proc.stderr
    assert mutating(calls) == []


def test_uninstall_removes_the_zone_records_then_the_zones(life):
    lines = [verb_line(c) for c in mutating(life["uninstall"][1])]
    for zone in ZONES:
        assert f"dns managed-zones delete {zone}" in lines
    last_record = max(i for i, c in enumerate(lines) if c.startswith("dns record-sets delete"))
    assert last_record < lines.index("dns managed-zones delete syncpulse-pkg-dev")
    assert lines.index("dns managed-zones delete syncpulse-pkg-dev") < lines.index(
        "compute networks delete syncpulse-net"
    )
    assert not [k for k in life["after_uninstall"] if k.startswith("dns ")]


# --- restore.sh: put the data disk back to a snapshot ----------------------------------------

SNAP = "syncpulse-data-europe-west1-b-20261207023914-abcd1234"


def _with_snapshot(cloud, name=SNAP, labels="app=syncpulse-connector,install=syncpulse"):
    path = cloud.state / "state.json"
    state = json.loads(path.read_text())
    state["resources"][f"compute snapshots||{name}"] = {"name": name, "flags": {"--labels": labels}}
    path.write_text(json.dumps(state))


def test_restore_without_a_snapshot_lists_them_and_changes_nothing(installed):
    _with_snapshot(installed)
    proc, calls = installed.run("restore.sh", f"--project={P}")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert SNAP in proc.stdout and "Nothing was changed" in proc.stdout
    assert mutating(calls) == []


def test_restore_replaces_the_disk_from_the_snapshot(installed):
    cloud = installed
    _with_snapshot(cloud)
    proc, calls = cloud.run(
        "restore.sh", f"--project={P}", f"--snapshot={SNAP}", confirm=f"{P}\nrestore {SNAP}"
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = [verb_line(c) for c in mutating(calls)]
    assert [x.rsplit(" ", 1)[0] if x.startswith("compute disks snapshot") else x for x in lines] == [
        "compute instances stop syncpulse-connector",
        "compute disks snapshot",
        "compute instances detach-disk syncpulse-connector",
        "compute disks delete syncpulse-data",
        "compute disks create syncpulse-data",
        "compute disks add-resource-policies syncpulse-data",
        "compute instances attach-disk syncpulse-connector",
        "compute instances start syncpulse-connector",
    ]
    every = [verb_line(c) for c in gcloud_calls(calls)]
    window = next(i for i, c in enumerate(gcloud_calls(calls)) if "open-windows" in " ".join(c))
    assert window < every.index("compute instances stop syncpulse-connector")
    res = cloud.resources()
    disk = res["compute disks||syncpulse-data"]
    assert disk["flags"]["--source-snapshot"] == SNAP
    assert disk["flags"]["--labels"] == "app=syncpulse-connector,install=syncpulse"
    assert disk["policies"] == ["syncpulse-daily"]
    vm = res["compute instances||syncpulse-connector"]
    assert vm["disks"][-1] == {"name": "syncpulse-data", "device": "obsidio-data"}
    assert vm["status"] == "RUNNING"
    safety = [k for k in res if k.startswith("compute snapshots||syncpulse-pre-restore-")]
    assert len(safety) == 1 and "install=syncpulse" in res[safety[0]]["flags"]["--labels"]
    assert "chain intact" in proc.stdout and "Safety snapshot" in proc.stdout


def test_restore_refuses_a_snapshot_of_another_install(installed):
    _with_snapshot(installed, name="someone-elses-snap", labels="app=other")
    proc, calls = installed.run(
        "restore.sh", f"--project={P}", "--snapshot=someone-elses-snap",
        confirm=f"{P}\nrestore someone-elses-snap",
    )
    assert proc.returncode != 0 and "was not made by this install" in proc.stderr
    assert mutating(calls) == []


def test_restore_needs_the_typed_confirmation(installed):
    _with_snapshot(installed)
    proc, calls = installed.run(
        "restore.sh", f"--project={P}", f"--snapshot={SNAP}", confirm=f"{P}\nyes"
    )
    assert proc.returncode != 0 and "not confirmed" in proc.stderr
    assert mutating(calls) == []


def test_restore_never_stops_the_vm_during_an_open_window(installed):
    _with_snapshot(installed)
    installed.set(windows_queue=[OPEN] * 5)
    proc, calls = installed.run(
        "restore.sh", f"--project={P}", f"--snapshot={SNAP}", "--wait-minutes=1",
        confirm=f"{P}\nrestore {SNAP}",
    )
    assert proc.returncode != 0 and "still open" in proc.stderr
    assert mutating(calls) == []


def test_restore_carries_on_after_stopping_half_way(installed):
    cloud = installed
    _with_snapshot(cloud)
    path = cloud.state / "state.json"
    state = json.loads(path.read_text())
    del state["resources"]["compute disks||syncpulse-data"]  # stopped after the delete
    vm = state["resources"]["compute instances||syncpulse-connector"]
    vm["status"] = "TERMINATED"
    vm["disks"] = [d for d in vm["disks"] if d.get("boot")]  # the data disk is gone
    path.write_text(json.dumps(state))
    proc, calls = cloud.run(
        "restore.sh", f"--project={P}", f"--snapshot={SNAP}", confirm=f"{P}\nrestore {SNAP}"
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert [verb_line(c) for c in mutating(calls)] == [
        "compute disks create syncpulse-data",
        "compute disks add-resource-policies syncpulse-data",
        "compute instances attach-disk syncpulse-connector",
        "compute instances start syncpulse-connector",
    ]
    assert "stopped half-way" in proc.stdout


def test_restore_dry_run_changes_nothing(installed):
    _with_snapshot(installed)
    proc, calls = installed.run(
        "restore.sh", f"--project={P}", f"--snapshot={SNAP}", "--dry-run", confirm=None
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert mutating(calls) == []
    assert "+ gcloud compute disks create syncpulse-data" in proc.stdout


def test_uninstall_finishes_later_when_cloud_run_still_holds_the_proxy_subnet(installed):
    cloud = installed
    cloud.set(held=["compute networks subnets||syncpulse-proxy"])
    proc, calls = cloud.run("uninstall.sh", f"--project={P}")
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "later   subnet syncpulse-proxy is still in use" in proc.stdout
    assert "later   network syncpulse-net is still in use" in proc.stdout
    assert "NOT FINISHED" in proc.stdout and "again in an hour or two" in proc.stdout
    left = {k.split("|")[0] + " " + k.split("|")[2] for k in cloud.resources()}
    # everything after the held subnet was still removed; only it, the network and the kept data stay
    assert "compute networks subnets syncpulse-proxy" in left and "compute networks syncpulse-net" in left
    assert not {x for x in left if x.startswith(("iam ", "artifacts ", "compute instances", "run ", "dns "))}
    cloud.set(held=[])
    proc, calls = cloud.run("uninstall.sh", f"--project={P}")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert [verb_line(c) for c in mutating(calls)] == [
        "compute networks subnets delete syncpulse-proxy",
        "compute networks delete syncpulse-net",
    ]


# --- the go-live path: mode.sh ------------------------------------------------

MODE_ARGS = (f"--project={P}", "--prefix=syncpulse")


def vm(cloud: Cloud) -> dict:
    return cloud.resources()["compute instances||syncpulse-connector"]


def go_live(cloud: Cloud, *extra: str, **kw):
    return cloud.run("mode.sh", *MODE_ARGS, "--mode=live", *extra, confirm=f"{P}\nLIVE", **kw)


def test_a_fresh_install_is_dry_run(installed):
    v = vm(installed)
    assert v["metadata"]["syncpulse-mode"] == "dry-run"
    assert "OBSIDIO_DRY_RUN=true" in v["metadata"]["user-data"]
    assert v["metadata"]["cos-update-strategy"] == "update_disabled"  # COS auto-updates off
    proc, calls = installed.run("mode.sh", *MODE_ARGS, "--mode=dry-run", confirm=None)
    assert proc.returncode == 0 and "Already DRY RUN; nothing was changed." in proc.stdout
    assert mutating(calls) == []


def test_going_live_needs_the_project_id_and_the_word_live(installed):
    for confirm in (f"{P}\nlive", f"{P}\nyes", "", f"other-proj\nLIVE"):
        proc, calls = installed.run("mode.sh", *MODE_ARGS, "--mode=live", confirm=confirm)
        assert proc.returncode != 0, confirm
        assert "nothing was changed" in proc.stderr or "was not typed" in proc.stderr
        assert mutating(calls) == []
    assert vm(installed)["metadata"]["syncpulse-mode"] == "dry-run"


def test_going_live_stores_the_mode_restarts_and_checks_it(installed):
    proc, calls = go_live(installed)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Type LIVE to switch the connector to live mode" in proc.stdout
    assert "together with Obsidio" in proc.stdout
    lines = [verb_line(c) for c in gcloud_calls(calls)]
    window = next(i for i, c in enumerate(gcloud_calls(calls)) if "open-windows" in " ".join(c))
    assert window < lines.index("compute instances stop syncpulse-connector")
    assert [verb_line(c) for c in mutating(calls)] == [
        "compute instances stop syncpulse-connector",
        "compute instances add-metadata syncpulse-connector",
        "compute instances start syncpulse-connector",
    ]
    v = vm(installed)
    assert v["metadata"]["syncpulse-mode"] == "live"
    assert "OBSIDIO_DRY_RUN=false" in v["metadata"]["user-data"]
    assert v["metadata"]["syncpulse-image"].endswith(D1)  # the image is kept
    assert "the connector runs in LIVE" in proc.stdout
    assert "dry_run_changed" in proc.stdout


def test_the_live_mode_survives_a_reboot_and_an_update(installed):
    assert go_live(installed)[0].returncode == 0
    # a reboot: COS re-applies the stored start-up file
    for verb in ("stop", "start"):
        subprocess.run(
            [sys.executable, str(SHIM), "gcloud", "compute", "instances", verb,
             "syncpulse-connector", "--zone=europe-west1-b", f"--project={P}"],
            check=True, env={**os.environ, "SHIM_STATE": str(installed.state),
                             "CLOUDSDK_CORE_DISABLE_PROMPTS": "1"})
    assert vm(installed)["recorded"] == "false"
    # an update re-renders the start-up file and keeps the mode
    proc, _ = installed.run("update.sh", *install_args("syncpulse", D3, D4))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Mode:               LIVE (unchanged" in proc.stdout
    v = vm(installed)
    assert v["metadata"]["syncpulse-mode"] == "live" and v["recorded"] == "false"
    assert "OBSIDIO_DRY_RUN=false" in v["metadata"]["user-data"]
    proc, _ = installed.run("update.sh", *MODE_ARGS, "--os-only")
    assert proc.returncode == 0 and "OBSIDIO_DRY_RUN=false" in vm(installed)["metadata"]["user-data"]
    proc, _ = installed.run("status.sh", *MODE_ARGS, confirm=None)
    assert "mode:      LIVE" in proc.stdout and "reports:   DRY_RUN=false" in proc.stdout
    assert "MISMATCH" not in proc.stdout


def test_going_back_to_dry_run_needs_only_the_project_id(installed):
    assert go_live(installed)[0].returncode == 0
    proc, calls = installed.run("mode.sh", *MODE_ARGS, "--mode=dry-run")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Type LIVE" not in proc.stdout
    v = vm(installed)
    assert v["metadata"]["syncpulse-mode"] == "dry-run" and v["recorded"] == "true"
    assert "OBSIDIO_DRY_RUN=true" in v["metadata"]["user-data"]


def test_going_back_to_dry_run_refuses_force(installed):
    assert go_live(installed)[0].returncode == 0
    installed.set(windows_queue=[OPEN] * 5)
    proc, calls = installed.run("mode.sh", *MODE_ARGS, "--mode=dry-run", "--force")
    assert proc.returncode != 0
    assert "--force can't be used to go back to DRY RUN" in proc.stderr
    assert "revoke your feed key" in proc.stderr and "restore for real" in proc.stderr
    assert calls == []  # refused before any call
    assert vm(installed)["metadata"]["syncpulse-mode"] == "live"


def test_going_back_to_dry_run_always_waits_for_open_windows(installed):
    assert go_live(installed)[0].returncode == 0
    installed.set(windows_queue=[OPEN] * 5)
    proc, calls = installed.run("mode.sh", *MODE_ARGS, "--mode=dry-run", "--wait-minutes=2")
    assert proc.returncode != 0 and "still open after 2 minutes" in proc.stderr
    assert "--force" not in proc.stderr  # never offered in this direction
    assert mutating(calls) == []
    installed.set(windows_queue=[OPEN, OPEN, CLOSED])
    proc, calls = installed.run("mode.sh", *MODE_ARGS, "--mode=dry-run")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.count("window(s) open, next ends at") == 2
    assert vm(installed)["metadata"]["syncpulse-mode"] == "dry-run"


def test_going_live_waits_for_open_windows_or_goes_ahead_with_force(installed):
    installed.set(windows_queue=[OPEN] * 5)
    proc, calls = go_live(installed, "--wait-minutes=1")
    assert proc.returncode != 0 and "pass --force to switch to live anyway" in proc.stderr
    assert mutating(calls) == []
    installed.set(windows_queue=[OPEN])
    proc, calls = go_live(installed, "--force")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "WARNING (--force)" in proc.stdout and "switched for real" in proc.stdout
    assert vm(installed)["metadata"]["syncpulse-mode"] == "live"


def test_mode_refuses_a_connector_that_cant_report_its_mode(installed):
    installed.set(mode_cli_missing=True)
    proc, calls = go_live(installed)
    assert proc.returncode != 0 and "update it first with update.sh" in proc.stderr
    assert mutating(calls) == []


def test_mode_notes_a_runtime_that_has_not_started(installed):
    installed.set(runtime_not_started=True)
    proc, _ = go_live(installed)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "its runtime has not started yet" in proc.stdout


def test_mode_rejects_bad_arguments(installed):
    for args in ((), ("--mode=on",)):
        proc, calls = installed.run("mode.sh", *MODE_ARGS, *args, confirm=None)
        assert proc.returncode != 0 and "--mode" in proc.stderr and calls == []


def test_mode_dry_run_changes_nothing_and_matches_the_golden_output(installed):
    proc, calls = installed.run("mode.sh", *MODE_ARGS, "--mode=live", "--dry-run", confirm=None)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert mutating(calls) == []
    out = re.sub(r"/tmp/tmp\.\w+", "<start-up file>", proc.stdout)
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN_MODE.write_text(out, encoding="utf-8", newline="\n")
    assert out == GOLDEN_MODE.read_text(encoding="utf-8")


# --- operating-system patching: update.sh refreshes the boot image --------

# As Google publishes them: a new cos-stable image deprecates the previous one at once.
NEWER = [
    {"name": OS1, "created": "2026-11-20T10:00:00.000-08:00", "family": "cos-stable",
     "project": "cos-cloud", "state": "DEPRECATED"},
    {"name": OS2, "created": "2026-12-08T10:00:00.000-08:00", "family": "cos-stable",
     "project": "cos-cloud"},
]


def boot(cloud: Cloud) -> tuple[str, str]:
    res = cloud.resources()
    name = next(d["name"] for d in vm(cloud)["disks"] if d.get("boot"))
    return name, res[f"compute disks||{name}"].get("source_image", "")


def test_status_shows_the_mode_and_the_boot_image_age(installed):
    installed.set(images=NEWER)
    proc, calls = installed.run("status.sh", *MODE_ARGS, confirm=None)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert mutating(calls) == []
    assert "mode:      DRY RUN" in proc.stdout
    assert f"boot image: {OS1} (published 2026-11-20, 20 days ago)" in proc.stdout
    assert f"newest:     {OS2} (published 2026-12-08)" in proc.stdout
    assert f"last updated or checked by update.sh: {TODAY} (0 days ago)" in proc.stdout
    assert "--os-only" in proc.stdout  # a newer image exists
    assert "automatic OS updates: update_disabled" in proc.stdout
    assert "reports:   DRY_RUN=true" in proc.stdout


def test_os_only_with_a_current_image_restarts_to_record_the_check(installed):
    proc, calls = installed.run("update.sh", *MODE_ARGS, "--os-only",
                                SYNCPULSE_TEST_TODAY="2027-01-20")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "the operating system is current" in proc.stdout
    assert [verb_line(c) for c in mutating(calls)] == [
        "compute instances stop syncpulse-connector",
        "compute disks snapshot syncpulse-data",
        "compute instances add-metadata syncpulse-connector",
        "compute instances start syncpulse-connector",
    ]
    v = vm(installed)
    assert v["metadata"]["syncpulse-os-checked"] == "2027-01-20"
    assert "OBSIDIO_HOST_OS_CHECKED_DATE=2027-01-20" in v["metadata"]["user-data"]
    assert f"OBSIDIO_HOST_OS_IMAGE={OS1}" in v["metadata"]["user-data"]
    assert v["metadata"]["syncpulse-image"].endswith(D1)  # the release is kept
    assert not [c for c in calls if c[0] in ("cosign", "crane")]


def test_os_only_takes_no_release_arguments(installed):
    proc, calls = installed.run("update.sh", *MODE_ARGS, "--os-only", "--version=0.1.0",
                                confirm=None)
    assert proc.returncode != 0 and "--os-only keeps the running release" in proc.stderr
    assert calls == []


def test_a_newer_os_image_swaps_the_boot_disk_after_a_snapshot(installed):
    installed.set(images=NEWER)
    before = installed.resources()
    proc, calls = installed.run("update.sh", *MODE_ARGS, "--os-only")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    steps = [verb_line(c) for c in mutating(calls)]
    new = next(s.split()[-1] for s in steps if s.startswith("compute disks create"))
    assert new.startswith("syncpulse-os-")
    assert steps == [
        "compute instances stop syncpulse-connector",
        "compute disks snapshot syncpulse-data",
        f"compute disks create {new}",
        "compute disks add-labels syncpulse-connector",
        "compute instances detach-disk syncpulse-connector",
        "compute instances attach-disk syncpulse-connector",
        "compute instances set-disk-auto-delete syncpulse-connector",
        "compute instances add-metadata syncpulse-connector",
        "compute instances start syncpulse-connector",
        "compute disks delete syncpulse-connector",
    ]
    create = next(c for c in mutating(calls) if verb_line(c) == f"compute disks create {new}")
    assert f"--image={OS2}" in create and "--image-project=cos-cloud" in create
    assert "--labels=app=syncpulse-connector,install=syncpulse,role=os" in create
    after = installed.resources()
    assert boot(installed) == (new, OS2)
    assert "compute disks||syncpulse-connector" not in after  # the old boot disk is deleted
    # kept: the data disk (attached as obsidio-data), the internal address, labels, account
    assert {"name": "syncpulse-data", "device": "obsidio-data"} in vm(installed)["disks"]
    assert after["compute disks||syncpulse-data"] == before["compute disks||syncpulse-data"]
    assert after["compute addresses||syncpulse-vm-ip"] == before["compute addresses||syncpulse-vm-ip"]
    for flag in ("--labels", "--service-account", "--private-network-ip", "--no-address"):
        assert vm(installed)["flags"].get(flag) == before[
            "compute instances||syncpulse-connector"]["flags"].get(flag)
    md = vm(installed)["metadata"]
    assert md["syncpulse-os-image"] == OS2 and md["syncpulse-os-date"] == "2026-12-08"
    assert f"OBSIDIO_HOST_OS_IMAGE={OS2}" in md["user-data"]
    assert md["syncpulse-mode"] == "dry-run" and md["cos-update-strategy"] == "update_disabled"
    # a second run finds it current
    proc, calls = installed.run("update.sh", *MODE_ARGS, "--os-only")
    assert "the operating system is current" in proc.stdout
    assert not [c for c in mutating(calls) if "disks create" in verb_line(c)]


def test_a_release_update_refreshes_the_os_in_the_same_stop(installed):
    installed.set(images=NEWER)
    proc, calls = installed.run("update.sh", *install_args("syncpulse", D3, D4))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    steps = [verb_line(c) for c in mutating(calls)]
    assert steps.count("compute instances stop syncpulse-connector") == 1
    assert steps.count("compute instances start syncpulse-connector") == 1
    assert steps.index("compute disks snapshot syncpulse-data") < next(
        i for i, s in enumerate(steps) if s.startswith("compute disks create"))
    assert boot(installed)[1] == OS2 and vm(installed)["metadata"]["syncpulse-image"].endswith(D3)


def test_the_os_refresh_never_stops_the_vm_during_an_open_window(installed):
    installed.set(images=NEWER, windows_queue=[OPEN] * 5)
    proc, calls = installed.run("update.sh", *MODE_ARGS, "--os-only", "--wait-minutes=2")
    assert proc.returncode != 0 and "still open after 2 minutes" in proc.stderr
    assert mutating(calls) == [] and boot(installed) == ("syncpulse-connector", OS1)


def test_a_new_os_image_that_fails_the_health_check_is_swapped_back(installed):
    installed.set(images=NEWER, bad_images=[OS2])
    proc, calls = installed.run("update.sh", *MODE_ARGS, "--os-only",
                                SYNCPULSE_TEST_TODAY="2027-01-20")
    assert proc.returncode != 0
    assert f"did not start the connector, so the VM went back to {OS1}" in proc.stderr
    assert boot(installed) == ("syncpulse-connector", OS1)
    res = installed.resources()
    assert not [k for k in res if k.startswith("compute disks||syncpulse-os-")]
    v = vm(installed)
    assert v["status"] == "RUNNING" and v["metadata"]["syncpulse-os-image"] == OS1
    assert v["metadata"]["syncpulse-os-checked"] == TODAY  # the failed refresh is no check
    assert {"name": "syncpulse-data", "device": "obsidio-data"} in v["disks"]


def _half_swapped(cloud: Cloud) -> None:
    """The state an update leaves when it stops between detach and attach."""
    path = cloud.state / "state.json"
    state = json.loads(path.read_text())
    res = state["resources"]
    v = res["compute instances||syncpulse-connector"]
    v["status"] = "TERMINATED"
    v["disks"] = [d for d in v["disks"] if not d.get("boot")]
    res["compute disks||syncpulse-connector"]["flags"]["--labels"] = (
        "app=syncpulse-connector,install=syncpulse,role=os")
    path.write_text(json.dumps(state))


def test_the_os_refresh_carries_on_after_stopping_half_way(installed):
    _half_swapped(installed)
    proc, calls = installed.run("update.sh", *MODE_ARGS, "--os-only")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "attach  syncpulse-connector as the boot disk (an earlier update stopped half-way)" \
        in proc.stdout
    assert boot(installed) == ("syncpulse-connector", OS1)
    assert vm(installed)["status"] == "RUNNING"


def test_uninstall_removes_spare_os_disks(installed):
    _half_swapped(installed)
    proc, calls = installed.run("uninstall.sh", *MODE_ARGS, confirm=P)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "delete  spare OS disk syncpulse-connector" in proc.stdout
    assert "compute disks||syncpulse-connector" not in installed.resources()


@pytest.mark.parametrize("shape", [None, "url"])
def test_os_image_installs_an_older_image_that_os_only_then_replaces(tmp_path, shape):
    # OS1 is DEPRECATED (the only way an older cos-stable image exists); the image's selfLink
    # is printed as the bare project (real Cloud Shell gcloud) or as a URL
    cloud = Cloud(tmp_path)
    cloud.set(images=NEWER, link_shape=shape)
    proc, calls = cloud.run("install.sh", *install_args(), f"--os-image={OS1}")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"OS image {OS1} (published 2026-11-20, deprecated)" in proc.stdout
    create = next(c for c in mutating(calls)
                  if verb_line(c) == "compute instances create syncpulse-connector")
    assert f"--image={OS1}" in create and "--image-project=cos-cloud" in create
    md = vm(cloud)["metadata"]
    assert md["syncpulse-os-image"] == OS1 and md["syncpulse-os-date"] == "2026-11-20"
    assert f"OBSIDIO_HOST_OS_IMAGE={OS1}" in md["user-data"]
    # a re-run with the option keeps the VM and says so
    proc, calls = cloud.run("install.sh", *install_args(), f"--os-image={OS2}")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "--os-image is used only when the VM is created" in proc.stdout
    assert mutating(calls) == []
    # the refresh this option exists to test
    proc, calls = cloud.run("update.sh", *MODE_ARGS, "--os-only")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert boot(cloud)[1] == OS2


@pytest.mark.parametrize(
    "name, images, message",
    [
        ("cos-stable-1-2-3", NEWER, "no such image"),
        ("cos-dev-125-1-0", NEWER + [{"name": "cos-dev-125-1-0", "family": "cos-dev",
                                      "created": "2026-12-09T10:00:00.000-08:00",
                                      "project": "cos-cloud"}], "is not a cos-stable image"),
        (OS1, [dict(NEWER[0], project="someone-else")], "is not a cos-stable image"),
        (OS1, [dict(NEWER[0], state="OBSOLETE"), NEWER[1]], "is OBSOLETE"),
        (OS1, [dict(NEWER[0], state="DELETED"), NEWER[1]], "is DELETED"),
        ("ubuntu-2404", NEWER, "takes the name of a cos-stable image"),
    ],
)
def test_os_image_is_checked_before_any_change(tmp_path, name, images, message):
    cloud = Cloud(tmp_path)
    cloud.set(images=images)
    proc, calls = cloud.run("install.sh", *install_args(), f"--os-image={name}", confirm=None)
    assert proc.returncode != 0 and message in proc.stderr, proc.stdout + proc.stderr
    assert mutating(calls) == []


def test_update_os_dry_run_changes_nothing_and_matches_the_golden_output(installed):
    installed.set(images=NEWER)
    proc, calls = installed.run("update.sh", *MODE_ARGS, "--os-only", "--dry-run", confirm=None,
                                SYNCPULSE_TEST_STAMP="20261210120000")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert mutating(calls) == []
    out = re.sub(r"/tmp/tmp\.\w+", "<start-up file>", proc.stdout)
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN_OS.write_text(out, encoding="utf-8", newline="\n")
    assert out == GOLDEN_OS.read_text(encoding="utf-8")


@pytest.mark.parametrize("shape", [None, "url"])
def test_os_image_from_another_project_is_refused_in_either_shape(tmp_path, shape):
    cloud = Cloud(tmp_path)
    cloud.set(images=[dict(NEWER[0], project="someone-else"), NEWER[1]], link_shape=shape)
    proc, calls = cloud.run("install.sh", *install_args(), f"--os-image={OS1}", confirm=None)
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "is not a cos-stable image of cos-cloud" in proc.stderr
    assert mutating(calls) == []


def test_a_current_os_image_can_be_pinned_too(tmp_path):
    cloud = Cloud(tmp_path)
    cloud.set(images=NEWER)
    proc, calls = cloud.run("install.sh", *install_args(), f"--os-image={OS2}")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"OS image {OS2} (published 2026-12-08, current)" in proc.stdout


@pytest.mark.parametrize("shape", [None, "url"])
def test_the_newest_os_image_ignores_other_projects(tmp_path, shape):
    # a newer cos-stable image in someone else's project (listed with Google's) is skipped
    theirs = {"name": "cos-stable-999-1-1-1", "created": "2026-12-12T10:00:00.000-08:00",
              "family": "cos-stable", "project": "someone-else"}
    cloud = Cloud(tmp_path)
    cloud.set(images=NEWER + [theirs], link_shape=shape)
    proc, calls = cloud.run("install.sh", *install_args())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    create = next(c for c in mutating(calls)
                  if verb_line(c) == "compute instances create syncpulse-connector")
    assert f"--image={OS2}" in create
    proc, calls = cloud.run("status.sh", *MODE_ARGS, confirm=None)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"newest:     {OS2}" in proc.stdout


def test_no_image_of_cos_cloud_stops_before_any_change(tmp_path):
    cloud = Cloud(tmp_path)
    cloud.set(images=[dict(NEWER[1], project="someone-else")])
    proc, calls = cloud.run("install.sh", *install_args())
    assert proc.returncode != 0
    assert "could not find the newest cos-stable image of cos-cloud" in proc.stderr
    assert not any(verb_line(c) == "compute instances create syncpulse-connector"
                   for c in mutating(calls))


@pytest.mark.parametrize("shape", ["url", "bare"])
def test_a_rerun_converges_whatever_shape_gcloud_prints_links_in(tmp_path, shape):
    # the snapshot-schedule attachment and the DNS zones' network are read as links
    cloud = Cloud(tmp_path)
    cloud.set(link_shape=shape)
    proc, _ = cloud.run("install.sh", *install_args())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    proc, calls = cloud.run("install.sh", *install_args())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert mutating(calls) == []
    assert "ok      schedule attached" in proc.stdout


# --- the install as the docs give it ---------------------------------------------------------


def _blocks(md: str) -> list[str]:
    return re.findall(r"^ *```[a-z]*\n(.*?)^ *```", md, re.S | re.M)


def test_the_install_commands_in_the_docs_are_one_paste_safe_line():
    tutorial = (GCP / "tutorial.md").read_text(encoding="utf-8")
    setup = (ROOT / "SETUP.md").read_text(encoding="utf-8")
    section = setup.split("### 3A", 1)[1].split("\n## ", 1)[0]
    want = ('./deploy/gcp/install.sh --project="$PROJECT" --version="$VERSION" '
            '--connector-digest="$CONNECTOR_DIGEST" --proxy-digest="$PROXY_DIGEST"')
    for name, text in (("tutorial", tutorial), ("SETUP 3A", section)):
        assert want in text, name
        for block in _blocks(text):
            assert "\\\n" not in block, f"{name}: a line continuation in {block!r}"
            assert not re.search(r"<[^>]*>", block), f"{name}: an angle-bracket placeholder"
            for line in block.splitlines():
                if line.startswith("export "):  # quoted, no spaces in the value
                    assert re.fullmatch(r'export [A-Z_]+="[^" ]+"', line), line


def test_the_tutorial_example_values_stop_the_install_before_any_change(tmp_path):
    example = (GCP / "tutorial.md").read_text(encoding="utf-8")
    env = dict(re.findall(r'^export ([A-Z_]+)="([^"]+)"$', example, re.M))
    assert env["PROJECT"] == "PASTE_YOUR_PROJECT_ID_HERE" and env["VERSION"] == "X.Y.Z"
    cloud = Cloud(tmp_path)
    proc, calls = cloud.run("install.sh", f"--project={P}", f"--version={env['VERSION']}",
                            f"--connector-digest={env['CONNECTOR_DIGEST']}",
                            f"--proxy-digest={env['PROXY_DIGEST']}", confirm=None)
    assert proc.returncode != 0 and "Release details for Cloud Shell" in proc.stderr
    assert gcloud_calls(calls) == []
    proc, calls = cloud.run("install.sh", *install_args()[1:],
                            f"--project={env['PROJECT']}", confirm=None)
    assert proc.returncode != 0 and "is not a project id" in proc.stderr
    assert gcloud_calls(calls) == []
