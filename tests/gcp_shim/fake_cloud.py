"""A fake gcloud / cosign / crane / curl for the offline tests of deploy/gcp/*.sh.

Run as ``fake_cloud.py <tool> <args...>`` by the small bash wrappers that
``tests/test_gcp_scripts.py`` writes onto PATH. It keeps a file-backed model of the project's
resources in ``$SHIM_STATE/state.json`` and appends every call to ``$SHIM_STATE/calls.jsonl``.
It never opens a socket. Only the gcloud shapes the scripts use are modelled; anything else
fails loudly (exit 97), so a new command can't slip through untested.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

STATE_DIR = Path(os.environ["SHIM_STATE"])
STATE = STATE_DIR / "state.json"
CALLS = STATE_DIR / "calls.jsonl"

VERBS = {
    "create",
    "describe",
    "delete",
    "deploy",
    "update",
    "list",
    "add-metadata",
    "start",
    "stop",
    "snapshot",
    "add-resource-policies",
    "get-iam-policy",
    "add-iam-policy-binding",
    "ssh",
    "enable",
    "attach-disk",
    "detach-disk",
    "set-disk-auto-delete",
    "add-labels",
}

#: The Container-Optimized OS images Google publishes (state "images" overrides). An image may
#: carry "state": DEPRECATED / OBSOLETE / DELETED ("deprecated": True = DEPRECATED); a plain
#: list hides every image with a state, --show-deprecated shows them all (real gcloud).
DEFAULT_IMAGES = [
    {"name": "cos-stable-117-18613-164-38", "created": "2026-11-20T10:00:00.000-08:00",
     "family": "cos-stable", "project": "cos-cloud"},
]


def load() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {}


def save(state: dict) -> None:
    STATE.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")


def fail(msg: str, code: int = 1) -> None:
    print(msg, file=sys.stderr)
    sys.exit(code)


def split(args: list[str]) -> tuple[list[str], dict[str, str]]:
    pos, flags = [], {}
    for a in args:
        if a.startswith("--"):
            k, _, v = a.partition("=")
            flags[k] = v
        else:
            pos.append(a)
    return pos, flags


def win_path(path: str) -> str:
    """A path from Git Bash (``/tmp/x``, ``/c/x``) that this Windows Python can open."""
    if os.name != "nt" or not path.startswith("/"):
        return path
    m = re.match(r"^/([a-zA-Z])/(.*)$", path)
    if m:
        return f"{m.group(1)}:/{m.group(2)}"
    import shutil
    import subprocess

    cyg = shutil.which("cygpath")
    if cyg:
        return subprocess.run([cyg, "-m", path], capture_output=True, text=True).stdout.strip()
    return path


def user_data(flags: dict[str, str]) -> str | None:
    """The start-up file named by --metadata-from-file=user-data=PATH, read now."""
    spec = flags.get("--metadata-from-file", "")
    if not spec.startswith("user-data="):
        return None
    return Path(win_path(spec[len("user-data="):])).read_text(encoding="utf-8")


def configured_dry_run(vm: dict) -> str:
    """What the connector on this VM runs with: OBSIDIO_DRY_RUN in its start-up file."""
    m = re.search(r"^\s*OBSIDIO_DRY_RUN=(\S+)$", vm.get("metadata", {}).get("user-data", ""), re.M)
    return m.group(1) if m else "true"


def kv(text: str) -> dict[str, str]:
    out = {}
    for part in filter(None, text.split(",")):
        k, _, v = part.partition("=")
        out[k] = v
    return out


def link(state: dict, kind: str, url: str) -> str:
    """A resource link as real gcloud prints it in value(...).

    Images: Cloud Shell's gcloud printed an image's selfLink as the bare project ("cos-cloud",
    seen live); other links as URLs. State "link_shape" = "url" prints every link as a URL,
    "bare" prints the other links as bare names (the scripts must accept both shapes).
    """
    shape = state.get("link_shape")
    if kind == "image":
        return url if shape == "url" else url.split("/projects/", 1)[1].split("/", 1)[0]
    return url.rsplit("/", 1)[1] if shape == "bare" else url


def image_state(image: dict) -> str:
    return image.get("state") or ("DEPRECATED" if image.get("deprecated") else "")


def field(res: dict, name: str, fname: str, project: str) -> str:
    flags = res["flags"]
    if fname == "name":
        return name
    if fname in ("labels.install", "metadata.labels.install"):
        return kv(flags.get("--labels", "")).get("install", "")
    if fname == "description":
        return flags.get("--description", "")
    if fname == "ipCidrRange":
        return flags.get("--range", "")
    if fname == "address":
        return flags.get("--addresses", "")
    if fname == "status":
        return res.get("status", "")
    if fname == "action":
        return flags.get("--action", "")
    if fname == "spec.template.spec.containers[0].image":
        return flags.get("--image", "")
    if fname == "sourceImage.basename()":
        return res.get("source_image", "")
    if fname == "resourcePolicies":
        return ";".join(
            link(load(), "policy", f"https://x/projects/{project}/regions/r/resourcePolicies/{p}")
            for p in res.get("policies", [])
        )
    if fname == "privateIpGoogleAccess":
        return "True" if "--enable-private-ip-google-access" in flags else "False"
    if fname == "rrdatas":
        return flags.get("--rrdatas", "").replace(",", ";")
    if fname == "privateVisibilityConfig.networks[].networkUrl":
        return ";".join(
            link(load(), "network",
                 f"https://www.googleapis.com/compute/v1/projects/{project}/global/networks/{n}")
            for n in filter(None, flags.get("--networks", "").split(","))
        )
    if fname.startswith("metadata.items."):
        return res.get("metadata", {}).get(fname[len("metadata.items.") :], "")
    fail(f"fake gcloud: unknown field {fname}", 97)
    return ""


def fmt(res: dict, name: str, flags: dict[str, str], project: str) -> str:
    f = flags.get("--format", "")
    m = re.fullmatch(r"value\((.*)\)", f)
    if not m:
        return name
    return "\t".join(field(res, name, x.strip(), project) for x in m.group(1).split(","))


def gcloud(args: list[str]) -> None:
    state = load()
    pos, flags = split(args)
    project = flags.get("--project", "")
    if not project:
        fail("fake gcloud: a call without --project", 98)
    if os.environ.get("CLOUDSDK_CORE_DISABLE_PROMPTS") != "1":
        # real gcloud may stop at a question (e.g. enable an API) that a 2>/dev/null hides
        fail("fake gcloud: called with prompts enabled (CLOUDSDK_CORE_DISABLE_PROMPTS)", 96)
    res_all = state.setdefault("resources", {})
    iam = state.setdefault("iam", {})

    if pos[:2] == ["config", "get-value"]:
        print(os.environ.get("SHIM_ACCOUNT", "operator@example.com"))
        return
    if pos[:2] == ["projects", "describe"]:
        if state.get("no_project"):
            fail("NOT_FOUND")
        values = {
            "projectNumber": "123456789012",
            "parent.type": state.get("parent", "organization"),
        }
        m = re.fullmatch(r"value\((.*)\)", flags.get("--format", ""))
        print("\t".join(values[x] for x in m.group(1).split(",")))
        return
    if pos[:3] == ["billing", "projects", "describe"]:
        print(state.get("billing", "True"))
        return
    if pos[:2] == ["auth", "print-access-token"]:
        print("fake-access-token")
        return
    if pos[:2] == ["services", "list"]:
        print("\n".join(state.get("enabled", [])))
        return
    if pos[:2] == ["services", "enable"]:
        state.setdefault("enabled", []).extend(pos[2:])
        save(state)
        return
    if pos[:4] == ["beta", "services", "identity", "create"]:
        return

    verb_i = next((i for i, p in enumerate(pos) if p in VERBS), None)
    if verb_i is None:
        fail(f"fake gcloud: unmodelled command {args}", 97)
    verb = pos[verb_i]
    kind = " ".join(pos[:verb_i])
    rest = pos[verb_i + 1 :]
    name = rest[-1] if rest else flags.get("--name") or flags.get("--service", "")
    if kind == "run" and verb == "deploy":
        kind = "run services"
    if kind == "iam service-accounts" and "@" not in name:
        name = f"{name}@{project}.iam.gserviceaccount.com"
    qual = flags.get("--firewall-policy") or flags.get("--router") or ""
    if kind == "dns record-sets":
        qual = f"{flags.get('--zone', '')}/{flags.get('--type', '')}"
    key = f"{kind}|{qual}|{name}"
    res = res_all.get(key)

    if verb == "ssh":
        cmd = flags.get("--command", "")
        if state.get("ssh_fail"):
            fail("ssh: connect failed", 255)
        res = res_all.get(f"compute instances||{name}", {})
        if res.get("status") != "RUNNING":
            fail("ssh: the VM is not running", 255)
        if "agent.db mode" in cmd:
            if state.get("mode_cli_missing"):
                fail("usage: python -m agent.db [-h] {open-windows} ...\n"
                     "python -m agent.db: error: argument command: invalid choice: 'mode'", 2)
            print(f"dry_run_configured={configured_dry_run(res)}")
            print(f"dry_run_recorded={res.get('recorded', '-')}")
            print(f"recorded_at={res.get('recorded_at', '-')}")
            return
        if "open-windows" in cmd:
            queue = state.get("windows_queue", [])
            out = queue.pop(0) if queue else "open_windows=0\nnext_ends_at=-\nrestores_pending=0"
            state["windows_queue"] = queue
            save(state)
            print(out)
        elif "healthz" in cmd:
            boot = next((d["name"] for d in res.get("disks", []) if d.get("boot")), None)
            image = res_all.get(f"compute disks||{boot}", {}).get("source_image")
            if res.get("status") == "RUNNING" and image not in state.get("bad_images", []):
                print('{"status":"ok"}')
        elif "setup_token" in cmd:
            print("obs_setup_" + "0" * 32)
        elif "__version__" in cmd:
            print("0.1.0")
        elif "agent.activity verify" in cmd:
            print("/data/store/connector.db: ok, 120 rows, chain intact")
        else:
            fail(f"fake gcloud: unmodelled ssh command {cmd}", 97)
        return
    if verb == "describe":
        if res is None:
            fail(f"ERROR: NOT_FOUND {key}")
        if flags.get("--format") == "value(disks.boot,disks.source.basename())":
            if kind != "compute instances" or flags.get("--flatten") != "disks":
                fail(f"fake gcloud: unmodelled disks read {args}", 97)
            print("\n".join(f"{bool(d.get('boot'))}\t{d['name']}" for d in res.get("disks", [])))
            return
        if flags.get("--format") == "value(disks.deviceName)":
            if kind != "compute instances" or flags.get("--flatten") != "disks":
                fail(f"fake gcloud: unmodelled disks read {args}", 97)
            print("\n".join(d["device"] for d in res.get("disks", [])))
            return
        if flags.get("--format") == "value(associations.name)":
            # A network firewall policy lists its attachments in describe (one per line with
            # --flatten=associations). There is no "associations list" for network policies
            #, so it is deliberately not modelled: a call fails (97).
            if kind != "compute network-firewall-policies" or flags.get("--flatten") != (
                "associations"
            ):
                fail(f"fake gcloud: unmodelled associations read {args}", 97)
            assoc = f"{kind} associations|{name}|"
            print("\n".join(r["name"] for k, r in res_all.items() if k.startswith(assoc)))
            return
        print(fmt(res, name, flags, project))
        return
    if verb == "list":
        if kind == "compute images":
            filt = flags.get("--filter", "")
            images = state.get("images", DEFAULT_IMAGES)
            shown = [i for i in images if "--show-deprecated" in flags or not image_state(i)]
            if filt.startswith("family="):
                found = [i for i in shown if i["family"] == filt[len("family="):]]
            elif filt.startswith("name="):
                found = [i for i in shown if i["name"] == filt[len("name="):]]
            else:
                fail(f"fake gcloud: unmodelled images filter {filt}", 97)
            found.sort(key=lambda i: i["created"], reverse=True)
            cols = re.fullmatch(r"value\((.*)\)", flags["--format"]).group(1).split(",")
            values = {
                "name": lambda i: i["name"],
                "creationTimestamp": lambda i: i["created"],
                "family": lambda i: i["family"],
                "selfLink": lambda i: link(state, "image",
                                           "https://www.googleapis.com/compute/v1/projects/"
                                           f"{i['project']}/global/images/{i['name']}"),
                "deprecated.state": image_state,
            }
            for i in found:
                print("\t".join(values[c](i) for c in cols))
            return
        if kind == "compute disks":
            filt = flags.get("--filter", "")
            want = re.search(r"labels\.install=(\S+)", filt).group(1)
            if "labels.role=os" not in filt or "-users:*" not in filt:
                fail(f"fake gcloud: unmodelled disks filter {filt}", 97)
            attached = {d["name"] for k, r in res_all.items() if k.startswith("compute instances|")
                        for d in r.get("disks", [])}
            found = [r for k, r in res_all.items() if k.startswith("compute disks|")
                     and kv(r["flags"].get("--labels", "")).get("install") == want
                     and kv(r["flags"].get("--labels", "")).get("role") == "os"
                     and r["name"] not in attached]
            found.sort(key=lambda r: r.get("created", 0), reverse=True)
            print("\n".join(r["name"] for r in found))
            return
        if kind == "compute snapshots":
            want = re.search(r"labels\.install=(\S+)", flags.get("--filter", "")).group(1)
            print(
                "\n".join(
                    r["name"]
                    for k, r in res_all.items()
                    if k.startswith("compute snapshots|")
                    and kv(r["flags"].get("--labels", "")).get("install") == want
                )
            )
        else:
            fail(f"fake gcloud: unmodelled list {args}", 97)
        return
    if verb in ("create", "deploy"):
        if res is not None and verb == "create":
            fail(f"ERROR: ALREADY_EXISTS {key}")
        if verb == "deploy" and res is not None:
            res["flags"].update(flags)
        else:
            res = {"name": name, "flags": flags}
            state["created"] = state.get("created", 0) + 1
            res["created"] = state["created"]
            if kind == "compute instances":
                res["status"] = "RUNNING"
                res["metadata"] = kv(flags.get("--metadata", ""))
                ud = user_data(flags)
                if ud is not None:
                    res["metadata"]["user-data"] = ud
                disk = kv(flags.get("--disk", ""))
                # the boot disk "instances create" makes: named after the VM, NO labels
                res_all[f"compute disks||{name}"] = {
                    "name": name, "flags": {}, "source_image": flags.get("--image", ""),
                    "created": res["created"], "boot_disk_of_create": True}
                res["disks"] = [
                    {"name": name, "device": "persistent-disk-0", "boot": True,
                     "auto_delete": True},
                    {"name": disk["name"], "device": disk["device-name"]},
                ]
                if not state.get("runtime_not_started"):
                    res["recorded"] = configured_dry_run(res)
                    res["recorded_at"] = f"start-{res['created']}"
            elif kind == "compute disks" and "--image" in flags:
                res["source_image"] = flags["--image"]
            res_all[key] = res
        save(state)
        return
    if res is None and not (verb == "get-iam-policy" or kind == "iap web"):
        fail(f"ERROR: NOT_FOUND {key}")
    if verb == "update":
        if kind == "compute networks subnets":
            res["flags"].update(flags)  # a subnet update changes only the flags it names
        else:
            res["flags"] = flags
    elif verb == "delete":
        if kind == "compute disks" and any(
            d["name"] == name
            for k, r in res_all.items()
            if k.startswith("compute instances|")
            for d in r.get("disks", [])
        ):
            fail(f"ERROR: The disk resource '{name}' is already being used by an instance")
        if kind == "compute instances":
            for d in res.get("disks", []):
                if d.get("auto_delete"):
                    res_all.pop(f"compute disks||{d['name']}", None)
        if key in state.get("held", []):
            # Cloud Run's Direct VPC egress keeps addresses in its subnet for a while
            fail(
                f"ERROR: (gcloud.{kind.replace(' ', '.')}.delete) The resource '{name}' is "
                "already being used by 'serverless-ipv4-1234'"
            )
        if kind == "compute networks" and any(
            k.startswith("compute networks subnets|") and r["flags"].get("--network") == name
            for k, r in res_all.items()
        ):
            fail(f"ERROR: The network resource '{name}' is already being used by a subnetwork")
        if kind == "dns managed-zones" and any(
            k.startswith(f"dns record-sets|{name}/") for k in res_all
        ):
            fail(f"ERROR: (gcloud.dns.managed-zones.delete) The zone {name} is not empty")
        del res_all[key]
        for k in [
            k
            for k in res_all
            if k.startswith((f"{kind} associations|{name}|", f"{kind} rules|{name}|"))
        ]:
            del res_all[k]
    elif verb == "add-metadata":
        res["metadata"].update(kv(flags.get("--metadata", "")))
        ud = user_data(flags)
        if ud is not None:
            res["metadata"]["user-data"] = ud
    elif verb == "start":
        if not any(d.get("boot") for d in res.get("disks", [])):
            fail(f"ERROR: The instance {name} has no boot disk")
        res["status"] = "RUNNING"
        # the connector starts: its runtime records the mode its start-up file sets
        if not state.get("runtime_not_started"):
            state["starts"] = state.get("starts", 0) + 1
            res["recorded"] = configured_dry_run(res)
            res["recorded_at"] = f"start-{state['starts']}"
    elif verb == "stop":
        res["status"] = "TERMINATED"
    elif verb == "snapshot":
        snap = flags["--snapshot-names"]
        res_all[f"compute snapshots||{snap}"] = {
            "name": snap,
            "flags": {"--labels": flags.get("--labels", "")},
        }
    elif verb == "attach-disk":
        if f"compute disks||{flags['--disk']}" not in res_all:
            fail(f"ERROR: NOT_FOUND disk {flags['--disk']}")
        boot = "--boot" in flags
        if boot and (res.get("status") != "TERMINATED"
                     or any(d.get("boot") for d in res.get("disks", []))):
            fail("ERROR: a boot disk can be attached only to a stopped VM without one")
        disk = {"name": flags["--disk"],
                "device": flags.get("--device-name", "persistent-disk-0")}
        if boot:
            disk["boot"] = True
        res.setdefault("disks", []).append(disk)
    elif verb == "detach-disk":
        gone = [d for d in res.get("disks", []) if d["name"] == flags["--disk"]]
        if any(d.get("boot") for d in gone) and res.get("status") != "TERMINATED":
            fail("ERROR: the boot disk can be detached only from a stopped VM")
        res["disks"] = [d for d in res.get("disks", []) if d["name"] != flags["--disk"]]
    elif verb == "set-disk-auto-delete":
        for d in res.get("disks", []):
            if d["name"] == flags["--disk"]:
                d["auto_delete"] = "--auto-delete" in flags
    elif verb == "add-labels":
        labels = kv(res["flags"].get("--labels", ""))
        labels.update(kv(flags["--labels"]))
        res["flags"]["--labels"] = ",".join(f"{k}={v}" for k, v in labels.items())
    elif verb == "add-resource-policies":
        res.setdefault("policies", []).append(flags["--resource-policies"])
    elif verb == "get-iam-policy":
        role = re.search(r"bindings\.role=(\S+)", flags.get("--filter", "")).group(1)
        print("\n".join(iam.get(f"{key}|{role}", [])))
        return
    elif verb == "add-iam-policy-binding":
        iam.setdefault(f"{key}|{flags['--role']}", []).append(flags["--member"])
    save(state)


def cosign(args: list[str]) -> None:
    if load().get("cosign_fail"):
        fail("Error: no signatures found", 10)


def crane(args: list[str]) -> None:
    state = load()
    copies = state.setdefault("copies", {})
    if args[:2] == ["auth", "login"]:
        sys.stdin.read()
        return
    if args[0] == "copy":
        digest = args[1].split("@", 1)[1]
        copies[args[2]] = state.get("crane_wrong_digest") or digest
        save(state)
        return
    if args[0] == "digest":
        print(copies[args[1]])
        return
    fail(f"fake crane: unmodelled {args}", 97)


def _log_call(line: str) -> None:
    """Append one line under an exclusive lock: two fakes in a pipe run at once, and an append
    is not atomic between processes on Windows (it once cut a line in half)."""
    with (STATE_DIR / "calls.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:  # LK_LOCK gives up after ~10 s
                    continue
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            with CALLS.open("a", encoding="utf-8") as fh:
                fh.write(line)
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def main() -> None:
    tool, args = sys.argv[1], sys.argv[2:]
    _log_call(json.dumps([tool, *args]) + "\n")
    if tool == "gcloud":
        gcloud(args)
    elif tool == "cosign":
        cosign(args)
    elif tool == "crane":
        crane(args)
    else:
        fail(f"fake {tool}: must not be called in tests", 99)


if __name__ == "__main__":
    main()
