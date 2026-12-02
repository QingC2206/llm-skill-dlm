#!/usr/bin/env python3
"""Path normalisation, write-boundary semantics (most specific rule wins) and workspace availability.

Workspace availability: an aggregate checkout may leave registered submodules deinitialized on some
devices (optional workspace profiles). A path inside such a submodule is *unavailable on this device*,
which is a different fact from *missing*: callers must not ask the user to fetch the repository.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

BOUNDARY_KINDS = ("write", "generated", "read_only", "forbidden")
# On equal specificity the more restrictive kind wins.
_RESTRICTIVENESS = {"forbidden": 3, "read_only": 2, "generated": 1, "write": 0}
_WILDCARDS = re.compile(r"[*?\[]")


def norm(path: str) -> str:
    value = path.strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    value = re.sub(r"/+", "/", value)
    return value.rstrip("/") if value not in {"", "/"} else value


def validate_pattern(pattern: str) -> str:
    value = norm(pattern)
    if (not value or value in {".", ".."} or value.startswith("/") or value.startswith("../")
            or "/../" in value or value.endswith("/..") or re.match(r"^[A-Za-z]:", value)):
        raise ValueError(f"路径必须是宿主根下的相对路径或 glob：{pattern}")
    return value


def literal_prefix(pattern: str) -> str:
    match = _WILDCARDS.search(pattern)
    return pattern if match is None else pattern[: match.start()]


def specificity(pattern: str) -> int:
    if not _WILDCARDS.search(pattern):
        return 100_000 + len(pattern)
    return len(literal_prefix(pattern))


@lru_cache(maxsize=4096)
def _regex(pattern: str) -> re.Pattern[str]:
    out = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(char))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def matches(path: str, pattern: str) -> bool:
    path = norm(path)
    pattern = norm(pattern)
    if pattern.endswith("/**"):
        base = pattern[:-3]
        if not _WILDCARDS.search(base):
            return path == base or path.startswith(base + "/")
    return bool(_regex(pattern).match(path))


def classify(path: str, boundary: dict[str, list[str]]) -> tuple[str | None, str | None]:
    best: tuple[int, int, str, str] | None = None
    for kind in BOUNDARY_KINDS:
        for pattern in boundary.get(kind, []) or []:
            if matches(path, pattern):
                key = (specificity(pattern), _RESTRICTIVENESS[kind], kind, pattern)
                if best is None or key[:2] > best[:2]:
                    best = key
    return (best[2], best[3]) if best else (None, None)


def sample_path(pattern: str) -> str:
    """A concrete path representative of the pattern, guaranteed to match ``pattern``."""
    pattern = norm(pattern)
    if not _WILDCARDS.search(pattern):
        return pattern
    if pattern.endswith("/**") and not _WILDCARDS.search(pattern[:-3]):
        base = pattern[:-3].rstrip("/")
        return f"{base}/__dlm_sample__" if base else "__dlm_sample__"
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("__dlm_dir__/")
            i += 3
        elif pattern.startswith("**", i):
            out.append("__dlm_sample__")
            i += 2
        elif pattern[i] == "*":
            out.append("__dlm_sample__")
            i += 1
        elif pattern[i] == "?":
            out.append("x")
            i += 1
        elif pattern[i] == "[":
            end = pattern.find("]", i + 1)
            if end != -1 and end > i + 1:
                ch = pattern[i + 1]
                out.append("a" if ch == "!" else ch)
                i = end + 1
            else:
                out.append(pattern[i])
                i += 1
        else:
            out.append(pattern[i])
            i += 1
    return norm("".join(out)) or "__dlm_sample__"


def _parse_seg_tokens(seg: str) -> tuple[object, ...]:
    tokens: list[object] = []
    i = 0
    while i < len(seg):
        ch = seg[i]
        if ch == "*":
            while i < len(seg) and seg[i] == "*":
                i += 1
            tokens.append("*")
        elif ch == "?":
            tokens.append("?")
            i += 1
        elif ch == "[":
            end = seg.find("]", i + 1)
            if end == -1:
                tokens.append(ch)
                i += 1
                continue
            body = seg[i + 1 : end]
            neg = body.startswith(("!", "^"))
            if neg:
                body = body[1:]
            chars: set[str] = set()
            k = 0
            while k < len(body):
                if k + 2 < len(body) and body[k + 1] == "-":
                    lo, hi = ord(body[k]), ord(body[k + 2])
                    for code in range(min(lo, hi), max(lo, hi) + 1):
                        chars.add(chr(code))
                    k += 3
                else:
                    chars.add(body[k])
                    k += 1
            if neg:
                universe = {chr(c) for c in range(32, 127) if chr(c) != "/"}
                chars = universe - chars
            tokens.append(frozenset(chars) if chars else frozenset())
            i = end + 1
        else:
            tokens.append(ch)
            i += 1
    return tuple(tokens)


def _token_compat(ta: object, tb: object) -> bool:
    if ta == "?" or tb == "?":
        return bool(ta) and bool(tb)
    if isinstance(ta, str) and isinstance(tb, str):
        return ta == tb
    if isinstance(ta, frozenset) and isinstance(tb, str):
        return tb in ta
    if isinstance(ta, str) and isinstance(tb, frozenset):
        return ta in tb
    if isinstance(ta, frozenset) and isinstance(tb, frozenset):
        return bool(ta & tb)
    return False


@lru_cache(maxsize=4096)
def _segment_overlap(sa: str, sb: str) -> bool:
    if sa == sb:
        return True
    ta = _parse_seg_tokens(sa)
    tb = _parse_seg_tokens(sb)

    @lru_cache(maxsize=None)
    def dp(i: int, j: int) -> bool:
        if i == len(ta) and j == len(tb):
            return True
        if i < len(ta) and ta[i] == "*":
            return dp(i + 1, j) or (j < len(tb) and dp(i, j + 1))
        if j < len(tb) and tb[j] == "*":
            return dp(i, j + 1) or (i < len(ta) and dp(i + 1, j))
        if i < len(ta) and j < len(tb):
            return _token_compat(ta[i], tb[j]) and dp(i + 1, j + 1)
        return False

    return dp(0, 0)


def _expand_seg_variants(segs: list[str]) -> list[tuple[str, ...]]:
    """Expand rare embedded ``foo**bar`` segments into single-segment vs multi-segment forms."""
    choices: list[list[tuple[str, ...]]] = []
    for seg in segs:
        if "**" in seg and seg != "**":
            pre, _, post = seg.partition("**")
            collapsed = re.sub(r"\*{2,}", "*", seg)
            choices.append([(collapsed,), (f"{pre}*", "**", f"*{post}")])
        else:
            choices.append([(seg,)])
    acc: list[tuple[str, ...]] = [()]
    for opts in choices:
        acc = [prev + opt for prev in acc for opt in opts]
    return acc


@lru_cache(maxsize=4096)
def patterns_overlap(a: str, b: str) -> bool:
    """True when at least one relative path matches both glob ``a`` and glob ``b``."""
    a, b = norm(a), norm(b)
    if not a or not b:
        return False
    if a == b or within(a, b) or within(b, a):
        return True
    if not _WILDCARDS.search(a):
        return matches(a, b)
    if not _WILDCARDS.search(b):
        return matches(b, a)
    if a.endswith("/**") and not _WILDCARDS.search(a[:-3]) and matches(a[:-3], b):
        return True
    if b.endswith("/**") and not _WILDCARDS.search(b[:-3]) and matches(b[:-3], a):
        return True

    for sa in _expand_seg_variants(a.split("/")):
        for sb in _expand_seg_variants(b.split("/")):
            @lru_cache(maxsize=None)
            def dp(i: int, j: int, _sa: tuple[str, ...] = sa, _sb: tuple[str, ...] = sb) -> bool:
                if i == len(_sa) and j == len(_sb):
                    return True
                if i < len(_sa) and _sa[i] == "**":
                    return dp(i + 1, j) or (j < len(_sb) and dp(i, j + 1))
                if j < len(_sb) and _sb[j] == "**":
                    return dp(i, j + 1) or (i < len(_sa) and dp(i + 1, j))
                if i < len(_sa) and j < len(_sb):
                    return _segment_overlap(_sa[i], _sb[j]) and dp(i + 1, j + 1)
                return False

            if dp(0, 0):
                return True
    return False


def _segment_within(cs: str, ps: str) -> bool:
    if cs == ps or ps == "*":
        return True
    if not _WILDCARDS.search(cs):
        return _segment_overlap(cs, ps)
    if ps.startswith("*") and not _WILDCARDS.search(ps[1:]):
        return cs.endswith(ps[1:])
    if ps.endswith("*") and not _WILDCARDS.search(ps[:-1]):
        return cs.startswith(ps[:-1])
    if len(ps) > 2 and ps.startswith("*") and ps.endswith("*") and not _WILDCARDS.search(ps[1:-1]):
        return ps[1:-1] in cs
    return False


@lru_cache(maxsize=4096)
def within(child: str, parent: str) -> bool:
    child, parent = norm(child), norm(parent)
    if not child or not parent:
        return False
    if child == parent or parent == "**":
        return True
    if parent.endswith("/**") and not _WILDCARDS.search(parent[:-3]):
        base = parent[:-3]
        prefix = literal_prefix(child)
        return prefix == base or prefix.startswith(base + "/")
    if not _WILDCARDS.search(child):
        return matches(child, parent)

    c_segs = child.split("/")
    p_segs = parent.split("/")
    if any("**" in s and s != "**" for s in c_segs + p_segs):
        return False

    @lru_cache(maxsize=None)
    def dp(i: int, j: int) -> bool:
        if i == len(c_segs) and j == len(p_segs):
            return True
        if j < len(p_segs) and p_segs[j] == "**":
            if j + 1 == len(p_segs):
                return True
            return dp(i, j + 1) or (i < len(c_segs) and dp(i + 1, j))
        if i < len(c_segs) and j < len(p_segs) and c_segs[i] != "**":
            return _segment_within(c_segs[i], p_segs[j]) and dp(i + 1, j + 1)
        return False

    return dp(0, 0)


def top_roots(patterns: list[str], depth: int = 2) -> set[str]:
    roots = set()
    for pattern in patterns:
        parts = [p for p in literal_prefix(norm(pattern)).split("/") if p]
        roots.add("/".join(parts[:depth]) if parts else "<root>")
    return roots


# ------------------------------------------------------------ workspace availability
_SUBMODULE_PATH = re.compile(r"^\s*path\s*=\s*(.+?)\s*$")


def _registered_submodules(repo_dir: str) -> tuple[str, ...]:
    """Submodule paths registered in ``<repo_dir>/.gitmodules``, most specific first."""
    try:
        stamp = (Path(repo_dir) / ".gitmodules").stat().st_mtime_ns
    except OSError:
        return ()
    return _parse_gitmodules(repo_dir, stamp)


@lru_cache(maxsize=256)
def _parse_gitmodules(repo_dir: str, _stamp: int) -> tuple[str, ...]:
    try:
        text = (Path(repo_dir) / ".gitmodules").read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ()
    found = {norm(m.group(1).strip('"')) for m in map(_SUBMODULE_PATH.match, text.splitlines()) if m}
    return tuple(sorted((f for f in found if f), key=len, reverse=True))


def _checked_out(path: Path) -> bool:
    return (path / ".git").exists()


def unavailable_submodule(root: Path, rel: str) -> str | None:
    """Root-relative path of the registered submodule holding *rel* that is not checked out on this
    device (deinitialized or never initialized), or None when *rel* is not inside such a submodule."""
    target = norm(rel)
    repo = ""
    while True:
        rest = target[len(repo) + 1:] if repo else target
        hit = next((s for s in _registered_submodules(str(root / repo)) if rest == s or rest.startswith(s + "/")), None)
        if hit is None:
            return None
        sub = f"{repo}/{hit}" if repo else hit
        if not _checked_out(root / sub):
            return sub
        if rest == hit:
            return None
        repo = sub


def unavailable_submodules_under(root: Path, prefix: str) -> list[str]:
    """Submodules not checked out on this device that overlap *prefix* (contain it or lie below it)."""
    base = norm(prefix)
    found: list[str] = []

    def walk(repo: str) -> None:
        for hit in _registered_submodules(str(root / repo)):
            sub = f"{repo}/{hit}" if repo else hit
            if base and not (sub == base or sub.startswith(base + "/") or base.startswith(sub + "/")):
                continue
            if _checked_out(root / sub):
                walk(sub)
            else:
                found.append(sub)

    walk("")
    return sorted(found)
