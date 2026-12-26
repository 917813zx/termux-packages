#!/usr/bin/env python3
"""Select a bootstrap's runtime dependency closure from generated Debian packages.

build-package.sh also leaves build-only dependencies in output/ (for example
Python, Perl, documentation toolchains and static libraries).  Putting every
.deb from output/ into the Bootstrap needlessly inflates the archive.
"""
from __future__ import annotations

import argparse
import email
import re
import subprocess
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Package:
    name: str
    architecture: str
    path: Path
    depends: str
    pre_depends: str
    provides: str


def split_top_level(value: str, separator: str) -> list[str]:
    result: list[str] = []
    start = 0
    round_depth = square_depth = angle_depth = 0
    for index, char in enumerate(value):
        if char == "(":
            round_depth += 1
        elif char == ")" and round_depth:
            round_depth -= 1
        elif char == "[":
            square_depth += 1
        elif char == "]" and square_depth:
            square_depth -= 1
        elif char == "<":
            angle_depth += 1
        elif char == ">" and angle_depth:
            angle_depth -= 1
        elif char == separator and not (round_depth or square_depth or angle_depth):
            result.append(value[start:index].strip())
            start = index + 1
    tail = value[start:].strip()
    if tail:
        result.append(tail)
    return result


def architecture_applies(expression: str, architecture: str) -> bool:
    aliases = {
        "aarch64": {"aarch64", "arm64"},
        "arm": {"arm", "armhf", "armel"},
        "i686": {"i686", "i386"},
        "x86_64": {"x86_64", "amd64"},
    }.get(architecture, {architecture})
    for restriction in re.findall(r"\[([^\]]+)\]", expression):
        terms = restriction.split()
        positive = {term for term in terms if not term.startswith("!")}
        negative = {term[1:] for term in terms if term.startswith("!")}
        if positive and not (positive & aliases):
            return False
        if negative & aliases:
            return False
    return True


def dependency_name(expression: str) -> str | None:
    cleaned = re.sub(r"\[[^\]]*\]", " ", expression)
    cleaned = re.sub(r"<[^>]*>", " ", cleaned)
    cleaned = re.sub(r"\([^)]*\)", " ", cleaned)
    match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9+.-]*)(?::[A-Za-z0-9_-]+)?", cleaned)
    return match.group(1) if match else None


def read_package(path: Path) -> Package:
    control = subprocess.run(
        ["dpkg-deb", "--field", str(path)],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ).stdout
    fields = email.message_from_string(control)
    name = fields.get("Package")
    architecture = fields.get("Architecture")
    if not name or not architecture:
        raise ValueError(f"missing Package/Architecture fields in {path.name}")
    return Package(
        name=name.strip(),
        architecture=architecture.strip(),
        path=path,
        depends=fields.get("Depends", ""),
        pre_depends=fields.get("Pre-Depends", ""),
        provides=fields.get("Provides", ""),
    )


def choose_package(
    name: str,
    index: dict[str, Package],
    providers: dict[str, list[Package]],
) -> Package | None:
    if name in index:
        return index[name]
    candidates = providers.get(name, [])
    return candidates[0] if candidates else None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--architecture", required=True)
    parser.add_argument("roots", nargs="+")
    args = parser.parse_args()

    if not args.directory.is_dir():
        parser.error(f"not a directory: {args.directory}")

    packages: list[Package] = []
    for deb in sorted(args.directory.glob("*.deb")):
        try:
            package = read_package(deb)
        except (subprocess.CalledProcessError, ValueError) as error:
            print(f"[bootstrap-resolver] skipping {deb.name}: {error}", file=sys.stderr)
            continue
        if package.architecture not in (args.architecture, "all"):
            continue
        # Static library packages are link-time inputs, not runtime files.
        if package.name.endswith("-static") and package.name not in args.roots:
            continue
        packages.append(package)

    # Prefer an architecture-specific build over Architecture: all.
    packages.sort(key=lambda item: (item.architecture == "all", item.name, item.path.name))
    index: dict[str, Package] = {}
    providers: dict[str, list[Package]] = {}
    for package in packages:
        index.setdefault(package.name, package)
        for provided in split_top_level(package.provides, ","):
            virtual_name = dependency_name(provided)
            if virtual_name:
                providers.setdefault(virtual_name, []).append(package)

    selected: dict[str, Package] = {}
    queue: deque[Package] = deque()
    missing_roots: list[str] = []
    for root in args.roots:
        package = choose_package(root, index, providers)
        if package is None:
            missing_roots.append(root)
        else:
            queue.append(package)
    if missing_roots:
        print(
            "[bootstrap-resolver] ERROR: root package(s) not found: " + ", ".join(missing_roots),
            file=sys.stderr,
        )
        return 2

    unresolved: set[str] = set()
    while queue:
        package = queue.popleft()
        if package.name in selected:
            continue
        selected[package.name] = package
        for field in (package.pre_depends, package.depends):
            for group in split_top_level(field, ","):
                if not architecture_applies(group, args.architecture):
                    continue
                alternatives = split_top_level(group, "|")
                resolved: Package | None = None
                for alternative in alternatives:
                    name = dependency_name(alternative)
                    if not name:
                        continue
                    resolved = choose_package(name, index, providers)
                    if resolved:
                        break
                if resolved is None:
                    names = [dependency_name(part) for part in alternatives]
                    readable = " | ".join(name for name in names if name)
                    if readable:
                        unresolved.add(readable)
                    continue
                if resolved.name not in selected:
                    queue.append(resolved)

    print(
        f"[bootstrap-resolver] Selected {len(selected)} runtime packages "
        f"from {len(packages)} architecture-compatible .deb files.",
        file=sys.stderr,
    )
    if unresolved:
        print(
            "[bootstrap-resolver] Unresolved dependencies (check Android-provided "
            "libraries and virtual packages): " + ", ".join(sorted(unresolved)),
            file=sys.stderr,
        )
    for package in sorted(selected.values(), key=lambda item: item.name):
        print(package.path.name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
