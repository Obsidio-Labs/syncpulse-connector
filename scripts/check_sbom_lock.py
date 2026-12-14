"""Check that an image's SBOM lists exactly the Python packages of requirements.lock.

Usage:  python scripts/check_sbom_lock.py SBOM.spdx.json [requirements.lock]

The SBOM is syft's SPDX JSON of the built image. Every Python package in it must be
pinned in the lock at the same version, and every lock pin must be in the SBOM. Two
extras are allowed: ``pip`` (the venv's bootstrap copy, fixed by the base image digest)
and the connector itself (``syncpulse-connector``, built from the tagged source). The
base image's own system Python packages (under /usr/local) count too, so a pip that
differs between the base and the venv shows up twice: both copies are reported.

Exit 0 = equal; 1 = a difference (printed); 2 = bad input. Standard library only.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ALLOWED_EXTRA = {"pip", "syncpulse-connector"}
_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\;]+)", re.M)


def normalise(name: str) -> str:
    """PEP 503 name normalisation."""
    return re.sub(r"[-_.]+", "-", name).lower()


def lock_pins(text: str) -> dict[str, str]:
    return {normalise(m[1]): m[2] for m in _PIN.finditer(text)}


def sbom_python_packages(doc: dict) -> dict[str, set[str]]:
    """Python packages in an SPDX JSON document: name -> set of versions.

    A package is Python when one of its purls is ``pkg:pypi/...``.
    """
    found: dict[str, set[str]] = {}
    for pkg in doc.get("packages", []):
        refs = pkg.get("externalRefs") or []
        if not any(str(r.get("referenceLocator", "")).startswith("pkg:pypi/") for r in refs):
            continue
        name = pkg.get("name")
        version = pkg.get("versionInfo")
        if not name or not version:
            continue
        found.setdefault(normalise(name), set()).add(version)
    return found


def compare(sbom: dict[str, set[str]], lock: dict[str, str]) -> list[str]:
    problems: list[str] = []
    for name, version in sorted(lock.items()):
        versions = sbom.get(name)
        if not versions:
            problems.append(f"in the lock, not in the image: {name}=={version}")
        elif versions != {version}:
            problems.append(f"version differs: {name} lock {version}, image {sorted(versions)}")
    for name, versions in sorted(sbom.items()):
        if name not in lock and name not in ALLOWED_EXTRA:
            problems.append(f"in the image, not in the lock: {name} {sorted(versions)}")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    sbom_path = Path(argv[1])
    lock_path = Path(argv[2]) if len(argv) == 3 else Path("requirements.lock")
    try:
        doc = json.loads(sbom_path.read_text(encoding="utf-8"))
        lock = lock_pins(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"cannot read input: {exc}", file=sys.stderr)
        return 2
    if not lock:
        print(f"no pins found in {lock_path}", file=sys.stderr)
        return 2
    sbom = sbom_python_packages(doc)
    problems = compare(sbom, lock)
    for line in problems:
        print(line)
    extras = sorted(f"{n} {sorted(v)}" for n, v in sbom.items() if n in ALLOWED_EXTRA)
    print(
        f"{'DIFFERENT' if problems else 'EQUAL'}: {len(lock)} lock pins, "
        f"{len(sbom)} Python packages in the SBOM (allowed extras: {', '.join(extras) or 'none'})"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
