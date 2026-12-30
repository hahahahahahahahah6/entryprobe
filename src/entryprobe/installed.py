"""Inspect installed distributions via stdlib importlib.metadata."""
from __future__ import annotations

from importlib.metadata import PackageNotFoundError, distribution

from .wheel import dist_name, parse_entry_points, parse_all_entry_points, module_file_candidates
from pathlib import Path


class InstalledError(Exception):
    """The named package is not installed or cannot be inspected."""


def installed_entry_points(name: str) -> dict[str, str]:
    try:
        dist = distribution(name)
    except PackageNotFoundError:
        raise InstalledError(f"package {name!r} is not installed")
    text = dist.read_text("entry_points.txt")
    if text is None:
        return {}
    return parse_entry_points(text)


def installed_files(name: str) -> list[str]:
    """File paths (relative to site-packages) recorded for an installed dist."""
    try:
        dist = distribution(name)
    except PackageNotFoundError:
        raise InstalledError(f"package {name!r} is not installed")
    files = dist.files
    if files is None:
        raise InstalledError(
            f"package {name!r} has no recorded file list; "
            "use --wheel on a wheel file instead"
        )
    return [str(f).replace("\\", "/") for f in files]


def installed_requires_dist(name: str) -> list[str]:
    try:
        dist = distribution(name)
    except PackageNotFoundError:
        raise InstalledError(f"package {name!r} is not installed")
    reqs = dist.metadata.get_all("Requires-Dist") or []
    return [dist_name(r) for r in reqs]


def installed_all_entry_points(name: str):
    try:
        text = distribution(name).read_text("entry_points.txt")
    except PackageNotFoundError:
        raise InstalledError(f"package {name!r} is not installed")
    return parse_all_entry_points(text or "")


def installed_source_context(name: str):
    """Return optional source reader and top-level hints from recorded files."""
    try:
        dist = distribution(name)
        root = Path(dist.locate_file("")).resolve()
        files = {str(f).replace("\\", "/"): f for f in (dist.files or [])}
    except Exception:
        return None, []
    try:
        top = (dist.read_text("top_level.txt") or "").splitlines()
    except Exception:
        top = []
    def read_source(module):
        for candidate in module_file_candidates(module)[:2]:
            if candidate not in files:
                continue
            try:
                path = Path(dist.locate_file(files[candidate])).resolve()
                if path != root and root in path.parents:
                    return path.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
        return None
    return read_source, [line.strip() for line in top if line.strip()]
