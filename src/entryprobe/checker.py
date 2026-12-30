"""Static check: do declared console_scripts entry points resolve inside the dist?

Beyond the entry target module itself, this also parses the target's direct
imports (one level, via ast). Imports that are absent from the distribution and
don't match any declared dependency are UNKNOWN_IMPORT -- the tool cannot tell
a missing first-party module from a third-party import whose dist name differs
from its import name (beyond a small alias table), so it reports "needs review"
instead of guessing. Third-party imports are recognized through Requires-Dist
(and top_level.txt when present); stdlib is always skipped.

ENTRY_OK means "no missing imports found within static analysis scope" -- not
a proof the module imports successfully.
"""
from __future__ import annotations

import ast
import sys
from dataclasses import dataclass, field

from .wheel import dist_name, module_file_candidates, module_present, target_module

# Verdicts
ENTRY_OK = "ENTRY_OK"  # target module present; no missing imports found in static scope
ENTRY_MISSING_MODULE = "ENTRY_MISSING_MODULE"  # the entry target module itself is absent
UNKNOWN_IMPORT = "UNKNOWN_IMPORT"  # an import-time dependency is unverifiable:
# absent from the dist and not matching any declared dependency -- either a
# missing first-party module or a third-party import whose dist name differs
# from its import name. Needs human review; never a silent pass.
NO_ENTRY_POINTS = "NO_ENTRY_POINTS"  # nothing declared; informational

ENTRY_MISSING_ATTR = "ENTRY_MISSING_ATTR"
ENTRY_UNPARSEABLE = "ENTRY_UNPARSEABLE"
PROBLEM_VERDICTS = {ENTRY_MISSING_MODULE, ENTRY_MISSING_ATTR, ENTRY_UNPARSEABLE, UNKNOWN_IMPORT}

# Famous distribution-name -> import-name divergences (documented heuristic).
# If an import root matches a *declared* dependency through this table, it is
# treated as declared. Anything else unverifiable -> UNKNOWN_IMPORT.
_DIST_TO_IMPORT = {
    "pillow": "pil",
    "beautifulsoup4": "bs4",
    "pyyaml": "yaml",
    "scikit-learn": "sklearn",
    "scikit-image": "skimage",
    "python-dateutil": "dateutil",
    "pyjwt": "jwt",
    "attrs": "attr",
}

_STDLIB = set(getattr(sys, "stdlib_module_names", ())) | {"__future__"}


def _normalize(name: str) -> str:
    return name.lower().replace("-", "_").replace(".", "_")


def _catches_import_error(try_node: ast.Try) -> bool:
    for handler in try_node.handlers:
        if handler.type is None:
            return True  # bare except
        names = set()
        if isinstance(handler.type, ast.Name):
            names.add(handler.type.id)
        elif isinstance(handler.type, ast.Tuple):
            names |= {e.id for e in handler.type.elts if isinstance(e, ast.Name)}
        if names & {"ImportError", "ModuleNotFoundError", "Exception"}:
            return True
    return False


def _guard(test):
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        value = _guard(test.operand)
        return None if value is None else not value
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return False
    if (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
            and isinstance(test.value, ast.Name) and test.value.id == "typing"):
        return False
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
        parts = (test.left, test.comparators[0])
        if (any(isinstance(x, ast.Name) and x.id == "__name__" for x in parts)
                and any(isinstance(x, ast.Constant) and x.value == "__main__" for x in parts)):
            if isinstance(test.ops[0], ast.Eq):
                return False
            if isinstance(test.ops[0], ast.NotEq):
                return True
    return None


def _blocks(stmts, imports=False):
    """Yield statements in import-time compound blocks, excluding functions."""
    for stmt in stmts:
        yield stmt
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(stmt, ast.If):
            guard = _guard(stmt.test) if imports else None
            if guard is not False:
                yield from _blocks(stmt.body, imports)
            if guard is not True:
                yield from _blocks(stmt.orelse, imports)
        elif isinstance(stmt, (ast.Try,) + ((getattr(ast, "TryStar"),) if hasattr(ast, "TryStar") else ())):
            if imports and _catches_import_error(stmt):
                continue
            for block in [stmt.body] + [h.body for h in stmt.handlers] + [stmt.orelse, stmt.finalbody]:
                yield from _blocks(block, imports)
        elif isinstance(stmt, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While, ast.ClassDef)):
            yield from _blocks(stmt.body, imports)
            yield from _blocks(getattr(stmt, "orelse", []), imports)
        elif getattr(ast, "Match", None) is not None and isinstance(stmt, ast.Match):
            for case in stmt.cases:
                yield from _blocks(case.body, imports)


def _defined(tree):
    names = set()
    star = False
    def targets(node):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for item in node.elts:
                targets(item)
    for stmt in _blocks(tree.body):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(stmt.name)
        elif isinstance(stmt, ast.Import):
            names.update(a.asname or a.name.split(".")[0] for a in stmt.names)
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name == "*":
                    star = True
                else:
                    names.add(alias.asname or alias.name)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                targets(target)
        elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
            targets(stmt.target)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                if item.optional_vars:
                    targets(item.optional_vars)
    return names, star


def _imports(tree, module, is_package=False):
    package = module.split(".") if is_package else module.split(".")[:-1]
    for stmt in _blocks(tree.body, imports=True):
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                yield alias.name, None
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level:
                if stmt.level > len(package):
                    continue
                base = package[:len(package) - stmt.level + 1]
                if stmt.module:
                    base += stmt.module.split(".")
            else:
                base = stmt.module.split(".") if stmt.module else []
            if not base:
                continue
            path = ".".join(base)
            # Only a one-segment absolute base or a bare relative import
            # needs submodule-or-export analysis.
            inspect_names = (stmt.level and not stmt.module) or (not stmt.level and len(base) == 1)
            yield path, [a.name for a in stmt.names if a.name != "*"] if inspect_names else None


def direct_import_roots(source: str, module: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    return list(dict.fromkeys(path.split(".")[0] for path, _ in _imports(tree, module)))


@dataclass
class EntryCheck:
    name: str
    target: str
    module: str
    verdict: str = ENTRY_OK
    detail: str = ""
    source: str = ""  # wheel path or 'installed:<name>'
    group: str = "console_scripts"


def check_entry_points(
    entry_points: dict[str, str],
    files: list[str],
    *,
    read_source=None,
    requires_dist: list[str] | None = None,
    top_level: list[str] | None = None,
    source: str = "",
    group: str = "console_scripts",
) -> list[EntryCheck]:
    """Check each console_scripts target.

    read_source(module) -> source text of that module inside the dist, or None.
    requires_dist: declared third-party dependency names (not flagged missing).
    """
    if not entry_points:
        return [EntryCheck(name="-", target="-", module="-",
                           verdict=NO_ENTRY_POINTS,
                           detail="no console_scripts/gui_scripts declared",
                           source=source)]
    declared = {_normalize(dist_name(r)) for r in (requires_dist or [])}
    declared |= {_normalize(t) for t in (top_level or [])
                 if not module_present(files, t)}
    # dist-name -> import-name aliases for declared deps (Pillow -> PIL, ...).
    for d in list(declared):
        alias = _DIST_TO_IMPORT.get(d)
        if alias:
            declared.add(alias)
    results: list[EntryCheck] = []
    for name, target in entry_points.items():
        module = target_module(target)
        check = EntryCheck(name=name, target=target, module=module, source=source, group=group)
        if not module_present(files, module):
            check.verdict = ENTRY_MISSING_MODULE
            check.detail = (
                f"entry point {name!r} targets module {module!r}, "
                "which is not in the distribution"
            )
            results.append(check)
            continue
        # One-level import analysis on the entry target module.
        # Absent + undeclared imports are UNKNOWN_IMPORT, not a hard "missing":
        # the tool cannot tell a missing first-party module from a third-party
        # import whose dist name differs (beyond the alias table above).
        unknown: list[str] = []
        if read_source is not None:
            src = read_source(module)
            if src is not None:
                try:
                    tree = ast.parse(src)
                except (SyntaxError, ValueError):
                    check.verdict = ENTRY_UNPARSEABLE
                    check.detail = "target module source cannot be parsed"
                    results.append(check)
                    continue
                names, star = _defined(tree)
                attr = target.split(":", 1)[1].split("[")[0].strip().split(".")[0] if ":" in target else ""
                if attr and attr not in names and "__getattr__" not in names and not star:
                    check.verdict = ENTRY_MISSING_ATTR
                    check.detail = f"entry point {name!r} targets missing attribute {attr!r} in {module!r}"
                    results.append(check)
                    continue
                normalized_files = [f.replace("\\", "/").lstrip("./") for f in files]
                is_package = module.replace(".", "/") + "/__init__.py" in normalized_files
                for path, from_names in _imports(tree, module, is_package):
                    root = path.split(".")[0]
                    if root in _STDLIB or _normalize(root) in declared:
                        continue
                    if not module_present(files, path):
                        if path not in unknown:
                            unknown.append(path)
                        continue
                    if from_names:
                        package_src = read_source(path)
                        if package_src is None:
                            continue
                        try:
                            defined, wildcard = _defined(ast.parse(package_src))
                        except (SyntaxError, ValueError):
                            continue
                        if wildcard or "__getattr__" in defined:
                            continue
                        for imported in from_names:
                            full = path + "." + imported
                            if imported not in defined and not module_present(files, full) and full not in unknown:
                                unknown.append(full)
        if unknown:
            check.verdict = UNKNOWN_IMPORT
            check.detail = (
                f"entry point {name!r} ({module}) imports "
                + ", ".join(repr(m) for m in unknown)
                + ": not in the distribution and not matching any declared "
                + "dependency -- either a missing first-party module or a "
                + "third-party import whose distribution name differs from its "
                + "import name (e.g. Pillow -> PIL); review needed"
            )
        results.append(check)
    return results


def has_problems(results: list[EntryCheck]) -> bool:
    return any(c.verdict in PROBLEM_VERDICTS for c in results)
