"""Read entry points and file lists from wheels and installed distributions."""
from __future__ import annotations

import configparser
import re
import zipfile
from email.parser import Parser


def parse_all_entry_points(text: str) -> dict[str, dict[str, str]]:
    """Parse supported script groups, retaining case and the last duplicate."""
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    cp.optionxform = str
    cp.read_string(text.lstrip("\ufeff"))
    return {group: dict(cp.items(group)) if cp.has_section(group) else {}
            for group in ("console_scripts", "gui_scripts")}


def parse_entry_points(text: str) -> dict[str, str]:
    return parse_all_entry_points(text)["console_scripts"]


def read_wheel_all_entry_points(path: str) -> dict[str, dict[str, str]]:
    with zipfile.ZipFile(path) as zf:
        matches = [n for n in zf.namelist() if n.endswith(".dist-info/entry_points.txt")]
        text = zf.read(matches[0]).decode("utf-8", "replace") if matches else ""
        return parse_all_entry_points(text)


def read_wheel_entry_points(path: str) -> dict[str, str]:
    return read_wheel_all_entry_points(path)["console_scripts"]


def wheel_files(path: str) -> list[str]:
    """All file names inside a wheel."""
    with zipfile.ZipFile(path) as zf:
        return zf.namelist()


def dist_name(req: str) -> str:
    """'requests (>=2.0); python_version>"3.8"' -> 'requests'; 'gguf @ file:///x' -> 'gguf';
    'Pillow>=9' -> 'Pillow'."""
    head = req.split(";")[0].strip()
    # strip URL spec and version constraints: take the leading name token
    m = re.match(r"([A-Za-z0-9_.\-]+)", head)
    return m.group(1) if m else ""


def read_wheel_metadata(path: str) -> dict:
    """Best-effort METADATA parse -> {'requires_dist': [names], 'top_level': [modules]}."""
    out: dict = {"requires_dist": [], "top_level": []}
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        md = [n for n in names if n.endswith(".dist-info/METADATA")]
        if md:
            message = Parser().parsestr(zf.read(md[0]).decode("utf-8", "replace"))
            for value in message.get_all("Requires-Dist", []):
                out["requires_dist"].append(dist_name(value.replace("\n", " ")))
        tl = [n for n in names if n.endswith(".dist-info/top_level.txt")]
        if tl:
            out["top_level"] = [
                ln.strip() for ln in zf.read(tl[0]).decode("utf-8", "replace").splitlines()
                if ln.strip()
            ]
    return out


def target_module(target: str) -> str:
    """'pkg.mod:attr' -> 'pkg.mod'; drops extras like '[extra]'."""
    return target.split("[")[0].strip().split(":")[0].strip()


def module_file_candidates(module: str) -> list[str]:
    """Possible in-wheel paths for a module.

    Covers both the full dotted path and the legacy 'module.attr' spelling
    without a colon (where the last segment may be the attribute, not a module).
    """
    parts = module.split(".")
    cands: list[str] = []
    for n in (len(parts), len(parts) - 1):
        if n >= 1:
            base = "/".join(parts[:n])
            cands.append(base + ".py")
            cands.append(base + "/__init__.py")
    return cands


def module_present(files: list[str], module: str) -> bool:
    base = module.replace(".", "/")
    for path in files:
        path = path.replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if path.startswith(base + "/"):
            return True
        if path in (base + ".py", base + ".pyc"):
            return True
        if path.startswith(base + ".") and path.endswith((".so", ".pyd")):
            return True
    return False
