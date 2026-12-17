#!/usr/bin/env python3
"""Shared zero-dependency symbol extractor & incremental repository index.

Single source of truth used by:
- read_expander.py (detailed single-file outline with line numbers & signatures)
- session_context.py (compact cross-file repo module->symbols index with mtime cache)
"""

import ast
import hashlib
import json
import math
import os
import re

OUTLINE_EXTS = {
    ".py", ".go", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".php", ".vue", ".html",
}

REPO_SCAN_EXTS = {
    ".py", ".go", ".php", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".vue",
}

SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache",
    "node_modules", "vendor", "dist", "build", "out", "coverage", ".next", ".nuxt",
    ".worktrees", "worktrees", "archive", "backups", "backup", "runs", "logs", "log",
    "tmp", "temp", "storage", "bootstrap", "migrations", "reference", "discovered",
    "tests", "test", "__tests__", "e2e", "fixtures", "mocks", "benchmarks", "examples",
    "docs", "assets", "public", "static", "media", "uploads", "data", "reports",
    "database",
}

CACHE_VERSION = 4
MAX_REPO_FILES = 2200
MAX_PER_TOP_DIR = 1200
MAX_FILE_BYTES = 2 * 1024 * 1024


def extract_python_symbols(src: str, detailed: bool = True):
    """Extract classes, functions, methods & route decorators via Python AST."""
    entries = []
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return extract_regex_symbols(src, ".py", detailed=detailed)

    def fmt_args(args_obj):
        names = [a.arg for a in args_obj.posonlyargs] + [a.arg for a in args_obj.args]
        if args_obj.vararg:
            names.append("*" + args_obj.vararg.arg)
        names.extend(a.arg for a in args_obj.kwonlyargs)
        if args_obj.kwarg:
            names.append("**" + args_obj.kwarg.arg)
        sig = ", ".join(names[:6])
        if len(names) > 6:
            sig += ", ..."
        return sig

    def route_hint(node):
        for dec in getattr(node, "decorator_list", []):
            try:
                seg = ast.unparse(dec)
            except Exception:
                continue
            if any(k in seg for k in ("route", ".get(", ".post(", ".put(", ".delete(", ".patch(", "api")):
                return f" [{seg[:48]}]"
        return ""

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if detailed:
                entries.append(f"L{node.lineno} class {node.name}")
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        prefix = "async def" if isinstance(child, ast.AsyncFunctionDef) else "def"
                        entries.append(
                            f"L{child.lineno}   {prefix} {child.name}({fmt_args(child.args)}){route_hint(child)}"
                        )
            else:
                if not node.name.startswith("_"):
                    pub_methods = [
                        c.name for c in node.body
                        if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef)) and not c.name.startswith("_")
                    ][:4]
                    entries.append(f"{node.name}({', '.join(pub_methods)})" if pub_methods else node.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if detailed:
                prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                entries.append(
                    f"L{node.lineno} {prefix} {node.name}({fmt_args(node.args)}){route_hint(node)}"
                )
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        rh = route_hint(child)
                        if rh or not child.name.startswith("_"):
                            cp = "async def" if isinstance(child, ast.AsyncFunctionDef) else "def"
                            entries.append(f"L{child.lineno}   {cp} {child.name}({fmt_args(child.args)}){rh}")
            else:
                if not node.name.startswith("_"):
                    entries.append(node.name)
    return entries


def extract_regex_symbols(src: str, ext: str, detailed: bool = True):
    """Fast regex symbol extractor for Go, PHP, JS/TS, Vue, HTML <script>, and broken Python."""
    lines = src.splitlines()
    entries = []

    if ext == ".py":
        pat = re.compile(r"^(\s{0,4})(async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(\([^)]*\))?")
        for idx, line in enumerate(lines, 1):
            m = pat.match(line)
            if not m:
                continue
            name = m.group(3)
            if detailed:
                indent = "  " if m.group(1) else ""
                sig = (m.group(4) or "")[:50]
                entries.append(f"L{idx} {indent}{m.group(2)} {name}{sig}")
            elif not m.group(1) and not name.startswith("_"):
                entries.append(name)
        return entries

    if ext == ".go":
        pat_func = re.compile(r"^func\s+(\([^)]+\)\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*(\([^)]*\))?")
        pat_type = re.compile(r"^type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(struct|interface)\b")
        for idx, line in enumerate(lines, 1):
            m = pat_func.match(line)
            if m:
                recv = (m.group(1) or "").strip()
                name = m.group(2)
                if detailed:
                    sig = (m.group(3) or "")[:50]
                    entries.append(f"L{idx} func {recv + ' ' if recv else ''}{name}{sig}")
                elif name[0].isupper():
                    entries.append(name)
                continue
            m2 = pat_type.match(line)
            if m2:
                name = m2.group(1)
                if detailed:
                    entries.append(f"L{idx} type {name} {m2.group(2)}")
                elif name[0].isupper():
                    entries.append(name)
        return entries

    if ext == ".php":
        pat_cls = re.compile(r"^\s*(?:final\s+|abstract\s+)?(class|interface|trait|enum)\s+([A-Za-z_][A-Za-z0-9_]*)")
        pat_fn = re.compile(r"^\s*(?:public|protected|private|static|\s)*function\s+([A-Za-z_][A-Za-z0-9_]*)\s*(\([^)]*\))?")
        for idx, line in enumerate(lines, 1):
            m = pat_cls.match(line)
            if m:
                entries.append(f"L{idx} {m.group(1)} {m.group(2)}" if detailed else m.group(2))
                continue
            m2 = pat_fn.match(line)
            if m2:
                name = m2.group(1)
                if detailed:
                    entries.append(f"L{idx}   function {name}{(m2.group(2) or '')[:50]}")
                elif not name.startswith("__") and "private " not in line and "protected " not in line:
                    entries.append(name)
        return entries

    # JS / TS / Vue / HTML
    in_script = ext not in (".html", ".vue")
    pat_js_fn = re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(\([^)]*\))?")
    pat_js_cls = re.compile(r"^\s*(?:export\s+(?:default\s+)?)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)")
    pat_js_arrow = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>")
    for idx, line in enumerate(lines, 1):
        if ext in (".html", ".vue"):
            low = line.lower()
            if "<script" in low:
                in_script = True
                continue
            if "</script>" in low:
                in_script = False
                continue
            if not in_script:
                continue
        m = pat_js_fn.match(line)
        if m:
            name = m.group(1)
            entries.append(f"L{idx} function {name}{(m.group(2) or '')[:45]}" if detailed else name)
            continue
        m2 = pat_js_cls.match(line)
        if m2:
            entries.append(f"L{idx} class {m2.group(1)}" if detailed else m2.group(1))
            continue
        m3 = pat_js_arrow.match(line)
        if m3:
            name = m3.group(1)
            if detailed:
                entries.append(f"L{idx} const {name} = (...) =>")
            elif line.lstrip().startswith("export "):
                entries.append(name)
    return entries


def extract_symbols(src: str, ext: str, detailed: bool = True):
    if ext == ".py":
        return extract_python_symbols(src, detailed=detailed)
    return extract_regex_symbols(src, ext, detailed=detailed)


def _is_ignored_file(name: str) -> bool:
    low = name.lower()
    return (
        low.startswith("test_")
        or low.endswith("_test.py")
        or low.endswith("_test.go")
        or low.endswith("test.php")
        or ".test." in low
        or ".spec." in low
        or ".min." in low
        or ".sdk." in low
        or ".bundle." in low
        or low in ("conftest.py", "setup.py")
    )


def _stack_bucket(rel_path: str, ext: str) -> str:
    """Group files into backend, core, and frontend buckets so full-stack repos stay balanced."""
    low = rel_path.lower()
    if low.startswith("backend/") or ext in (".php", ".go"):
        return "backend"
    if low.startswith("frontend/") or "/web/" in low or ext in (".vue", ".ts", ".tsx", ".js", ".jsx"):
        return "frontend"
    return "core"


def _file_rank(rel_path: str, line_count: int) -> float:
    """Balanced relevance score favoring core/shared/service modules across stacks."""
    low = rel_path.lower()
    score = math.log2(max(line_count, 2))
    if any(k in low for k in ("/core/", "/shared/", "/common/", "/services/", "/api/", "/lib/", "/internal/", "/pkg/")):
        score += 2.2
    elif any(k in low for k in ("service", "store", "state", "client", "http", "guard", "helper", "util", "router", "handler")):
        score += 1.4
    if low.startswith("scripts/") or (low.endswith(".vue") and "page.vue" in low):
        score -= 2.5
    if line_count < 45:
        score -= 1.5
    return score


def _select_balanced(records, max_files_shown: int):
    """Round-robin select top-ranked files across stack buckets (backend/core/frontend)."""
    by_bucket = {}
    for rec in records:
        rel, lcnt, syms, ext = rec
        b = _stack_bucket(rel, ext)
        by_bucket.setdefault(b, []).append((_file_rank(rel, lcnt), rec))
    for b in by_bucket:
        by_bucket[b].sort(key=lambda x: (-x[0], x[1][0]))

    bucket_order = [b for b in ("backend", "core", "frontend") if b in by_bucket]
    picked = []
    idx = {b: 0 for b in bucket_order}
    while len(picked) < max_files_shown:
        progressed = False
        for b in bucket_order:
            if idx[b] < len(by_bucket[b]):
                picked.append(by_bucket[b][idx[b]][1])
                idx[b] += 1
                progressed = True
                if len(picked) >= max_files_shown:
                    break
        if not progressed:
            break
    return picked


def build_repo_index(root: str, cache_dir: str, max_chars: int = 5600, max_files_shown: int = 48) -> str:
    """Build or incrementally refresh a compact cross-file symbol map for a workspace."""
    root_abs = os.path.abspath(root)
    if not os.path.isdir(root_abs):
        return ""

    code_markers = (
        ".git", "pyproject.toml", "package.json", "composer.json",
        "go.mod", "Cargo.toml", "src", "backend", "app", "Makefile",
    )
    if not any(os.path.exists(os.path.join(root_abs, m)) for m in code_markers):
        return ""

    os.makedirs(cache_dir, exist_ok=True)
    key = hashlib.sha1(root_abs.encode("utf-8")).hexdigest()[:16]
    cache_path = os.path.join(cache_dir, f"repo_{key}.json")

    cached = {}
    if os.path.isfile(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("v") == CACHE_VERSION and isinstance(data.get("files"), dict):
                cached = data["files"]
        except Exception:
            cached = {}

    has_main_app_dir = any(
        os.path.isdir(os.path.join(root_abs, d))
        for d in ("src", "backend", "frontend", "app", "pkg", "cmd", "internal", "lib")
    )
    skip_dirs = SKIP_DIRS | ({"scripts"} if has_main_app_dir else set())

    candidates = []
    per_top = {}
    for cur_dir, dirnames, filenames in os.walk(root_abs):
        rel_dir = os.path.relpath(cur_dir, root_abs)
        depth = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
        top_key = "." if rel_dir == "." else rel_dir.split(os.sep, 1)[0]
        if depth >= 7 or per_top.get(top_key, 0) >= MAX_PER_TOP_DIR:
            dirnames[:] = []
            continue
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in skip_dirs and not d.startswith(".")
        )
        for fn in sorted(filenames):
            if fn.startswith(".") or _is_ignored_file(fn):
                continue
            _, ext = os.path.splitext(fn.lower())
            if ext not in REPO_SCAN_EXTS:
                continue
            full = os.path.join(cur_dir, fn)
            rel = os.path.relpath(full, root_abs)
            try:
                st = os.stat(full)
            except OSError:
                continue
            if st.st_size == 0 or st.st_size > MAX_FILE_BYTES:
                continue
            candidates.append((rel, full, ext, st.st_mtime_ns, st.st_size))
            per_top[top_key] = per_top.get(top_key, 0) + 1
            if per_top[top_key] >= MAX_PER_TOP_DIR or len(candidates) >= MAX_REPO_FILES:
                break
        if len(candidates) >= MAX_REPO_FILES:
            break

    if not candidates:
        return ""

    new_cache = {}
    records = []
    dirty = False

    for rel, full, ext, mtime_ns, size in candidates:
        prev = cached.get(rel)
        if prev and prev.get("mtime_ns") == mtime_ns and prev.get("size") == size:
            rec = prev
        else:
            dirty = True
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    src = f.read()
                lines_cnt = src.count("\n") + 1
                syms = extract_symbols(src, ext, detailed=False)
                uniq = []
                seen = set()
                for s in syms:
                    if s not in seen:
                        seen.add(s)
                        uniq.append(s)
                rec = {
                    "mtime_ns": mtime_ns,
                    "size": size,
                    "lines": lines_cnt,
                    "ext": ext,
                    "syms": uniq[:10],
                }
            except OSError:
                continue
        new_cache[rel] = rec
        if rec.get("syms"):
            records.append((rel, rec["lines"], rec["syms"], rec.get("ext") or ext))

    if dirty or len(new_cache) != len(cached):
        try:
            tmp = cache_path + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"v": CACHE_VERSION, "root": root_abs, "files": new_cache}, f, ensure_ascii=False)
            os.replace(tmp, cache_path)
        except OSError:
            pass

    if not records:
        return ""

    selected = _select_balanced(records, max_files_shown)
    base = os.path.basename(root_abs)
    header = f"[Repository Symbol Map · {base} ({len(records)} source files indexed — check existing modules before writing new code)]"
    out_lines = [header]
    used = len(header)
    shown = 0
    for rel, lcnt, syms, _ in selected:
        sym_str = ", ".join(syms[:8])
        if len(syms) > 8:
            sym_str += ", ..."
        row = f"- {rel} ({lcnt}L): {sym_str}"
        if used + len(row) + 1 > max_chars:
            break
        out_lines.append(row)
        used += len(row) + 1
        shown += 1

    if len(records) > shown:
        out_lines.append(f"... ({len(records) - shown} more source files omitted; use batch_search before adding shared helpers)")
    return "\n".join(out_lines)
