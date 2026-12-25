"""Zero-dependency unittest suite for AGY Turbo plugin (MCP, hooks, concurrency, privacy)."""

import concurrent.futures
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS_DIR = os.path.join(ROOT, "hooks")
MCP_SCRIPT = os.path.join(ROOT, "mcp", "agy_batch_mcp.py")


def run_hook(script_name: str, payload: dict, env_extra: dict = None) -> dict:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    r = subprocess.run(
        [sys.executable, os.path.join(HOOKS_DIR, script_name)],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        timeout=8,
        env=env,
    )
    assert r.returncode == 0, f"{script_name} failed: {r.stderr}"
    return json.loads(r.stdout)


class TestMCPServer(unittest.TestCase):
    def setUp(self):
        self.proc = subprocess.Popen(
            [sys.executable, MCP_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.req_id = 0

    def tearDown(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=2)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream:
                stream.close()

    def rpc(self, method: str, params: dict = None) -> dict:
        self.req_id += 1
        msg = {"jsonrpc": "2.0", "id": self.req_id, "method": method, "params": params or {}}
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def test_initialize_and_tools_list(self):
        init = self.rpc("initialize", {"protocolVersion": "2024-11-05"})
        self.assertEqual(init["result"]["serverInfo"]["name"], "agy-turbo")
        self.assertEqual(init["result"]["serverInfo"]["version"], "1.7.1")
        names = [t["name"] for t in self.rpc("tools/list")["result"]["tools"]]
        self.assertEqual(names, ["batch_search", "batch_exec", "batch_edit"])

    def test_batch_search_parallel(self):
        res = self.rpc("tools/call", {
            "name": "batch_search",
            "arguments": {
                "cwd": ROOT,
                "queries": [
                    {"type": "text", "pattern": "SERVER_NAME"},
                    {"type": "glob", "pattern": "*.json"},
                ],
            },
        })
        txt = res["result"]["content"][0]["text"]
        self.assertIn("agy_batch_mcp.py", txt)
        self.assertIn("plugin.json", txt)

    def test_batch_exec_parallel_safety_and_timeout_cleanup(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_exec_") as td:
            pid_file = os.path.join(td, "child.pid")
            res = self.rpc("tools/call", {
                "name": "batch_exec",
                "arguments": {
                    "cwd": td,
                    "commands": [
                        {"name": "ok", "command": "echo HELLO_TURBO"},
                        {"name": "blocked", "command": "killall python3"},
                        {"name": "orphan", "command": f"sleep 30 & echo $! > {pid_file}; wait", "timeoutSec": 1},
                    ],
                },
            })
            txt = res["result"]["content"][0]["text"]
            self.assertIn("HELLO_TURBO", txt)
            self.assertIn("[BLOCKED:deny]", txt)
            self.assertIn("TIMEOUT 1s; process group cleaned", txt)
            if os.path.isfile(pid_file):
                with open(pid_file, encoding="utf-8") as pf:
                    child_pid = int(pf.read().strip())
                time.sleep(0.1)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)

    def test_batch_edit_line_range_verify_and_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_edit_") as td:
            fp = os.path.join(td, "mod.py")
            with open(fp, "w", encoding="utf-8") as f:
                f.write("def a(x):\n    return x + 1\n\ndef b(x):\n    return x * 2\n")

            # Line-range anchor edit + verifyCmd
            res = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {
                    "edits": [{
                        "path": fp,
                        "replacements": [
                            {"startLine": 1, "endLine": 2, "anchor": "def a", "replacement": "def a(x):\n    return x + 10"},
                            {"startLine": 4, "endLine": 5, "anchor": "def b", "endAnchor": "x * 2", "replacement": "def b(x):\n    return x * 5"},
                        ],
                    }],
                    "verifyCmd": f"{sys.executable} -c 'import sys; sys.path.insert(0, {td!r}); import mod; assert mod.a(1)==11 and mod.b(3)==15; print(\"OK\")'",
                    "verifyCwd": td,
                },
            })
            txt = res["result"]["content"][0]["text"]
            self.assertIn("1/1 files updated", txt)
            self.assertIn("syntax OK", txt)
            self.assertIn("OK", txt)

            # Anchor drift fail-closed (multi-line without endAnchor) + nearby hint + verifyCmd skipped
            with open(fp, encoding="utf-8") as fh:
                snapshot = fh.read()
            res_bad = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {
                    "edits": [{"path": fp, "startLine": 3, "endLine": 5, "anchor": "def b", "replacement": "broken"}],
                    "verifyCmd": "echo SHOULD_NOT_RUN",
                },
            })
            txt_bad = res_bad["result"]["content"][0]["text"]
            self.assertIn("found at line(s) [4]", txt_bad)
            self.assertIn("verifyCmd skipped", txt_bad)
            with open(fp, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), snapshot)

            # v1.2.0: dual-anchored drift (+2 lines and endLine past EOF) auto-snaps uniquely & safely
            res_snap = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {
                    "edits": [{
                        "path": fp,
                        "startLine": 6,
                        "endLine": 7,
                        "anchor": "def b",
                        "endAnchor": "x * 5",
                        "replacement": "def b(x):\n    return x * 9",
                    }],
                },
            })
            txt_snap = res_snap["result"]["content"][0]["text"]
            self.assertIn("1/1 files updated", txt_snap)
            self.assertIn("[snapped L6->4,L7->5]", txt_snap)
            with open(fp, encoding="utf-8") as fh:
                self.assertIn("return x * 9", fh.read())

            # v1.2.0: single-line edit with drifted anchor auto-snaps uniquely
            res_s1 = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {
                    "edits": [{
                        "path": fp,
                        "startLine": 3,
                        "endLine": 3,
                        "anchor": "x + 10",
                        "replacement": "    return x + 42",
                    }],
                },
            })
            self.assertIn("[snapped L3->2]", res_s1["result"]["content"][0]["text"])

            # v1.2.0: ambiguous anchor within +-15 lines fails closed; missing endAnchor prints full-file line hint
            fp2 = os.path.join(td, "ambig.py")
            with open(fp2, "w", encoding="utf-8") as f:
                f.write("x = 1\n" + "\n".join(f"v_{i} = {i}" for i in range(25)) + "\nTAG_DUP = 1\nTAG_DUP = 2\nEND_FAR = 99\n")
            res_amb = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {
                    "edits": [{
                        "path": fp2,
                        "startLine": 25,
                        "endLine": 28,
                        "anchor": "TAG_DUP",
                        "endAnchor": "END_FAR",
                        "replacement": "replaced",
                    }],
                },
            })
            self.assertIn("found at line(s) [27, 28]", res_amb["result"]["content"][0]["text"])
            res_far = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {
                    "edits": [{
                        "path": fp2,
                        "startLine": 1,
                        "endLine": 5,
                        "anchor": "x = 1",
                        "endAnchor": "END_FAR",
                        "replacement": "replaced",
                    }],
                },
            })
            self.assertIn("endAnchor 'END_FAR' not on line 5", res_far["result"]["content"][0]["text"])
            self.assertIn("found at line(s) [29]", res_far["result"]["content"][0]["text"])

            # v1.3.0: target_not_found includes closest-line diagnostic hint & executable mode preserved
            os.chmod(fp, 0o755)
            res_hint = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {"edits": [{"path": fp, "target": "return x + 49", "replacement": "return x"}]},
            })
            self.assertIn("closest: L2 'return x + 42'", res_hint["result"]["content"][0]["text"])
            res_mode = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {"edits": [{"path": fp, "target": "return x + 42", "replacement": "return x + 43"}]},
            })
            self.assertIn("1/1 files updated", res_mode["result"]["content"][0]["text"])
            self.assertEqual(os.stat(fp).st_mode & 0o777, 0o755)

    def test_v130_concurrent_rpc_dispatch_and_same_file_edit_lock(self):
        # Out-of-order NDJSON concurrency: fast call jumps ahead of slow 0.9s call
        t0 = time.perf_counter()
        self.req_id += 1
        slow_id = self.req_id
        self.proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": slow_id, "method": "tools/call",
            "params": {"name": "batch_exec", "arguments": {"cwd": ROOT, "commands": [{"name": "slow", "command": "sleep 0.9 && echo SLOW_OK"}]}},
        }) + "\n")
        self.req_id += 1
        fast_id = self.req_id
        self.proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": fast_id, "method": "tools/call",
            "params": {"name": "batch_exec", "arguments": {"cwd": ROOT, "commands": [{"name": "fast", "command": "echo FAST_OK"}]}},
        }) + "\n")
        self.proc.stdin.flush()

        r1 = json.loads(self.proc.stdout.readline())
        t_fast = time.perf_counter() - t0
        r2 = json.loads(self.proc.stdout.readline())
        self.assertEqual(r1["id"], fast_id)
        self.assertIn("FAST_OK", r1["result"]["content"][0]["text"])
        self.assertLess(t_fast, 0.5)
        self.assertEqual(r2["id"], slow_id)
        self.assertIn("SLOW_OK", r2["result"]["content"][0]["text"])

        # Concurrent batch_edit on the same file preserves both edits cleanly
        with tempfile.TemporaryDirectory(prefix="agy_turbo_cedit_") as td:
            fp = os.path.join(td, "shared.py")
            with open(fp, "w", encoding="utf-8") as f:
                f.write("a = 1\nb = 2\nc = 3\n")
            self.req_id += 1
            id1 = self.req_id
            self.req_id += 1
            id2 = self.req_id
            self.proc.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": id1, "method": "tools/call",
                "params": {"name": "batch_edit", "arguments": {"edits": [{"path": fp, "target": "a = 1", "replacement": "a = 10"}]}},
            }) + "\n")
            self.proc.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": id2, "method": "tools/call",
                "params": {"name": "batch_edit", "arguments": {"edits": [{"path": fp, "target": "c = 3", "replacement": "c = 30"}]}},
            }) + "\n")
            self.proc.stdin.flush()
            _ = json.loads(self.proc.stdout.readline())
            _ = json.loads(self.proc.stdout.readline())
            with open(fp, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "a = 10\nb = 2\nc = 30\n")

    def test_v160_multiline_indented_drift_anchors_and_stdin_isolation(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_v160_") as td:
            # 1. stdin=DEVNULL isolation: child reading sys.stdin gets immediate EOF (0 bytes) and heredocs still work
            exec_res = self.rpc("tools/call", {
                "name": "batch_exec",
                "arguments": {
                    "cwd": td,
                    "commands": [
                        {"name": "stdin_eof", "command": f"{sys.executable} -c 'import sys; print(\"STDIN_BYTES=\" + str(len(sys.stdin.read())))'"},
                        {"name": "heredoc_ok", "command": f"{sys.executable} - <<'PY'\nprint('HEREDOC_OK')\nPY"},
                    ],
                },
            })
            exec_txt = exec_res["result"]["content"][0]["text"]
            self.assertIn("STDIN_BYTES=0", exec_txt)
            self.assertIn("HEREDOC_OK", exec_txt)

            # 2. Multi-line anchor + multi-line endAnchor + indentation/drift endAnchor disambiguation
            fp = os.path.join(td, "worker.py")
            with open(fp, "w", encoding="utf-8") as f:
                f.write(
                    "import dataclasses\n\n"
                    "@dataclasses.dataclass\n"
                    "class SessionSummary:\n"
                    "    total: int = 0\n"
                    "    closed: bool = False\n\n"
                    "def check_ready(flag: int) -> bool:\n"
                    "    if flag < 0:\n"
                    "        return False\n"
                    "    for step in range(3):\n"
                    "        if step == flag:\n"
                    "            return True\n"
                    "    if flag == 0:\n"
                    "        return False\n\n"
                    "    # trailing check\n"
                    "    if flag > 99:\n"
                    "        return False\n"
                    "    return True\n"
                )
            res_ml = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {
                    "edits": [{
                        "path": fp,
                        "replacements": [
                            {
                                "startLine": 3,
                                "endLine": 6,
                                "anchor": "@dataclasses.dataclass\nclass SessionSummary:",
                                "endAnchor": "    total: int = 0\n    closed: bool = False",
                                "replacement": "@dataclasses.dataclass\nclass SessionSummary:\n    total: int = 1\n    closed: bool = True",
                            },
                            {
                                # Off-by-1 endLine=16 (blank line after line 15 `        return False`), multiple `return False` at [10, 15, 19]
                                "startLine": 8,
                                "endLine": 16,
                                "anchor": "def check_ready(",
                                "endAnchor": "        return False",
                                "replacement": "def check_ready(flag: int) -> bool:\n    if flag <= 0:\n        return False",
                            },
                        ],
                    }],
                },
            })
            ml_txt = res_ml["result"]["content"][0]["text"]
            self.assertIn("1/1 files updated", ml_txt, ml_txt)
            self.assertIn("[snapped L16->15]", ml_txt, ml_txt)
            self.assertIn("syntax OK", ml_txt, ml_txt)
            with open(fp, "r", encoding="utf-8") as fh:
                updated = fh.read()
            self.assertIn("total: int = 1", updated)
            self.assertIn("if flag <= 0:", updated)
            self.assertIn("if flag > 99:", updated)

            # 3. Adjacent identical unindented closing braces STILL fail closed when ambiguous (never corrupts nested blocks)
            fp_brace = os.path.join(td, "nested.js")
            with open(fp_brace, "w", encoding="utf-8") as f:
                f.write("function demo() {\n  if (a) {\n    if (b) {\n      work();\n}\n}\n}\n")
            res_brace = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {
                    "edits": [{
                        "path": fp_brace,
                        "startLine": 2,
                        "endLine": 6,
                        "anchor": "function demo()",
                        "endAnchor": "}",
                        "replacement": "function demo() {}",
                    }],
                },
            })
            self.assertIn("FAIL", res_brace["result"]["content"][0]["text"])

            # 4. Exact-indent narrowing: 4-space endAnchor NEVER gets fooled by inner 16-space substring line
            fp_ind = os.path.join(td, "indent_guard.py")
            with open(fp_ind, "w", encoding="utf-8") as f:
                f.write(
                    "def outer(flag):\n"
                    "    if flag:\n"
                    "        if True:\n"
                    "            if True:\n"
                    "                return False\n"
                    "    work = 1\n"
                    "    work += 2\n"
                    "    work += 3\n"
                    "    return False\n"
                )
            res_ind = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {
                    "edits": [{
                        "path": fp_ind,
                        "startLine": 1,
                        "endLine": 6,
                        "anchor": "def outer(",
                        "endAnchor": "    return False",
                        "replacement": "def outer(flag):\n    return bool(flag)",
                    }],
                },
            })
            self.assertIn("[snapped L6->9]", res_ind["result"]["content"][0]["text"])
            with open(fp_ind, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "def outer(flag):\n    return bool(flag)\n")

            # 5. Multi-line anchor span guard: startLine==endLine without endAnchor rejects 2-line anchor;
            #    and endAnchor=")" ignores ")" on line 1 of a 2-line anchor
            fp_span = os.path.join(td, "span_guard.py")
            with open(fp_span, "w", encoding="utf-8") as f:
                f.write("@dec\ndef build(a: int):\n    return (\n        a + 1\n    )\n")
            res_short = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {
                    "edits": [{
                        "path": fp_span,
                        "startLine": 1,
                        "endLine": 1,
                        "anchor": "@dec\ndef build(",
                        "replacement": "def build(a: int): return a",
                    }],
                },
            })
            self.assertIn("multi-line anchor spans 2 lines", res_short["result"]["content"][0]["text"])
            res_paren = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {
                    "edits": [{
                        "path": fp_span,
                        "startLine": 2,
                        "endLine": 5,
                        "anchor": "def build(a: int):\n    return (",
                        "endAnchor": ")",
                        "replacement": "def build(a: int):\n    return a + 2",
                    }],
                },
            })
            self.assertIn("1/1 files updated", res_paren["result"]["content"][0]["text"])
            with open(fp_span, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "@dec\ndef build(a: int):\n    return a + 2\n")


class TestReadExpanderAndOutline(unittest.TestCase):
    def test_concurrent_same_batch_dedup_and_non_overlapping_large_file(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_read_") as td:
            art = os.path.join(td, "art")
            os.makedirs(art)
            f_small = os.path.join(td, "sample.py")
            with open(f_small, "w", encoding="utf-8") as f:
                for i in range(1, 351):
                    f.write(f"def fn_{i}(): return {i}\n")

            p1 = {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "toolCall": {"id": "c1", "name": "read_file", "args": {"Path": f_small, "StartLine": 1, "EndLine": 100}}}
            p2 = {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "toolCall": {"id": "c2", "name": "read_file", "args": {"Path": f_small, "StartLine": 250, "EndLine": 350}}}
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                list(ex.map(lambda p: run_hook("read_expander.py", p), [p1, p2]))
            post1 = run_hook("read_expander.py", {"hookEventName": "PostToolUse", "artifactDirectoryPath": art, "toolCall": {"id": "c1", "name": "read_file"}})
            post2 = run_hook("read_expander.py", {"hookEventName": "PostToolUse", "artifactDirectoryPath": art, "toolCall": {"id": "c2", "name": "read_file"}})
            dedups = [p for p in (post1, post2) if "[read-dedup]" in p.get("overwriteResult", "")]
            self.assertEqual(len(dedups), 1)

            # Large >800-line file queues one-shot outline & enforces non-overlapping expansion
            f_big = os.path.join(td, "big.py")
            with open(f_big, "w", encoding="utf-8") as f:
                for i in range(1, 3001):
                    f.write(f"def func_{i}(x):\n    return x + {i}\n")
            ranges = [(100, 150), (300, 350), (600, 660), (950, 1020)]
            served = []
            for idx, (s, e) in enumerate(ranges):
                tid = f"b{idx}"
                pre = run_hook("read_expander.py", {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "toolCall": {"id": tid, "name": "read_file", "args": {"Path": f_big, "StartLine": s, "EndLine": e}}})
                post = run_hook("read_expander.py", {"hookEventName": "PostToolUse", "artifactDirectoryPath": art, "toolCall": {"id": tid, "name": "read_file"}})
                if "[read-dedup]" not in post.get("overwriteResult", ""):
                    ov = pre.get("overwrite") or {"StartLine": s, "EndLine": e}
                    served.append((ov["StartLine"], ov["EndLine"]))
            served.sort()
            for a, b in zip(served, served[1:]):
                self.assertLess(a[1], b[0])

            # PreInvocation delivers outline once, then exits empty
            inj1 = run_hook("outline_injector.py", {"artifactDirectoryPath": art, "invocationNum": 1})
            self.assertIn("big.py", json.dumps(inj1))
            inj2 = run_hook("outline_injector.py", {"artifactDirectoryPath": art, "invocationNum": 2})
            self.assertEqual(inj2, {})

    def test_v120_cooldown_and_large_file_500_cap(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_v120_read_") as td:
            art = os.path.join(td, "art")
            os.makedirs(art)
            # 650-line medium file (<=800L) STILL widens to full 1-650 on first read
            f_med = os.path.join(td, "med.py")
            with open(f_med, "w", encoding="utf-8") as f:
                for i in range(1, 651):
                    f.write(f"x_{i} = {i}\n")
            pre1 = run_hook("read_expander.py", {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "toolCall": {"id": "m1", "name": "read_file", "args": {"Path": f_med, "StartLine": 10, "EndLine": 40}}})
            self.assertEqual(pre1["overwrite"], {"StartLine": 1, "EndLine": 650})

            # Backdate batch + widened timestamps by 30s (past 10s batch window, inside 20m cooldown)
            cache_p = os.path.join(art, "scratch", ".agy_read_batch.json")
            with open(cache_p, "r", encoding="utf-8") as fh:
                st = json.load(fh)
            for v in st.get("files", {}).values():
                v["ts"] -= 30
            for v in st.get("widened", {}).values():
                v["ts"] -= 30
            with open(cache_p, "w", encoding="utf-8") as fh:
                json.dump(st, fh)

            # Spot-check on recently widened file honors exact requested lines (no repeat widen)
            pre2 = run_hook("read_expander.py", {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "toolCall": {"id": "m2", "name": "read_file", "args": {"Path": f_med, "StartLine": 200, "EndLine": 230}}})
            self.assertEqual(pre2, {})

            # >800-line large file caps widened span at <=500 lines
            f_huge = os.path.join(td, "huge.py")
            with open(f_huge, "w", encoding="utf-8") as f:
                for i in range(1, 2001):
                    f.write(f"val_{i} = {i}\n")
            pre_h = run_hook("read_expander.py", {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "toolCall": {"id": "h1", "name": "read_file", "args": {"Path": f_huge, "StartLine": 800, "EndLine": 820}}})
            ov = pre_h["overwrite"]
            self.assertLessEqual(ov["EndLine"] - ov["StartLine"] + 1, 500)
            self.assertGreaterEqual(ov["EndLine"] - ov["StartLine"] + 1, 450)

            # v1.3.0: inverted StartLine > EndLine inside 20m cooldown is swapped and forced to overwrite
            pre_inv = run_hook("read_expander.py", {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "toolCall": {"id": "m3", "name": "read_file", "args": {"Path": f_med, "StartLine": 150, "EndLine": 100}}})
            self.assertEqual(pre_inv["overwrite"], {"StartLine": 100, "EndLine": 150})

    def test_v150_cross_turn_unchanged_reread_dedup_and_invalidation(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_v150_dedup_") as td:
            art = os.path.join(td, "art")
            os.makedirs(art)
            doc = os.path.join(td, "review.md")
            with open(doc, "w", encoding="utf-8") as f:
                for i in range(1, 221):
                    f.write(f"Review item #{i}: detailed finding text for audit\n")
            tp = os.path.join(td, "transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "USER_INPUT", "content": "read doc"}) + "\n")

            # 1. First read of .md is untouched (never blindly widens docs)
            pre1 = run_hook("read_expander.py", {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "transcriptPath": tp, "toolCall": {"id": "d1", "name": "read_file", "args": {"Path": doc, "StartLine": 1, "EndLine": 200}}})
            self.assertEqual(pre1, {})

            # Expire 10s same-batch window (push back 60s, still well inside 30m session dedup TTL)
            cache_p = os.path.join(art, "scratch", ".agy_read_batch.json")
            with open(cache_p, "r", encoding="utf-8") as fh:
                st = json.load(fh)
            for v in st.get("files", {}).values():
                v["ts"] -= 60
            for v in st.get("session_reads", {}).values():
                v["ts"] -= 60
            with open(cache_p, "w", encoding="utf-8") as fh:
                json.dump(st, fh)

            # 2. Cross-turn repeat of >=120 lines on unchanged >=180L .md doc is deduped cleanly
            pre2 = run_hook("read_expander.py", {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "transcriptPath": tp, "toolCall": {"id": "d2", "name": "read_file", "args": {"Path": doc, "StartLine": 10, "EndLine": 180}}})
            self.assertEqual(pre2["overwrite"], {"StartLine": 10, "EndLine": 10})
            post2 = run_hook("read_expander.py", {"hookEventName": "PostToolUse", "artifactDirectoryPath": art, "toolCall": {"id": "d2", "name": "read_file"}})
            self.assertIn("Unchanged large doc re-read skipped", post2.get("overwriteResult", ""))

            # 2b. Source code (.py) cross-turn re-read is NEVER blocked (eliminates 61.5% slice-retry backfire & supports verification)
            code_fp = os.path.join(td, "verify_me.py")
            with open(code_fp, "w", encoding="utf-8") as f:
                for i in range(1, 221):
                    f.write(f"def helper_{i}(): return {i}\n")
            pre_c1 = run_hook("read_expander.py", {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "transcriptPath": tp, "toolCall": {"id": "c_t1", "name": "read_file", "args": {"Path": code_fp, "StartLine": 1, "EndLine": 220}}})
            self.assertEqual(pre_c1, {})
            with open(cache_p, "r", encoding="utf-8") as fh:
                st_c = json.load(fh)
            for v in st_c.get("files", {}).values():
                v["ts"] -= 60
            with open(cache_p, "w", encoding="utf-8") as fh:
                json.dump(st_c, fh)
            pre_c2 = run_hook("read_expander.py", {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "transcriptPath": tp, "toolCall": {"id": "c_t2", "name": "read_file", "args": {"Path": code_fp, "StartLine": 1, "EndLine": 220}}})
            self.assertEqual(pre_c2, {})

            # 3. Narrow <60-line (<3KB) spot-check is allowed freely (zero friction before edits)
            pre_small = run_hook("read_expander.py", {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "transcriptPath": tp, "toolCall": {"id": "d3", "name": "read_file", "args": {"Path": doc, "StartLine": 20, "EndLine": 50}}})
            self.assertEqual(pre_small, {})

            # 4. After CHECKPOINT compaction, cross-turn dedup auto-clears and allows full re-read
            with open(tp, "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "CHECKPOINT", "step_index": 77, "created_at": "2026-12-20T04:00:00Z"}) + "\n")
            pre_after_ckpt = run_hook("read_expander.py", {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "transcriptPath": tp, "toolCall": {"id": "d4", "name": "read_file", "args": {"Path": doc, "StartLine": 1, "EndLine": 200}}})
            self.assertEqual(pre_after_ckpt, {})

            # 5. After editing file (size/mtime changes), dedup auto-invalidates even without compaction
            with open(cache_p, "r", encoding="utf-8") as fh:
                st = json.load(fh)
            for v in st.get("files", {}).values():
                v["ts"] -= 60
            with open(cache_p, "w", encoding="utf-8") as fh:
                json.dump(st, fh)
            with open(doc, "a", encoding="utf-8") as f:
                f.write("New finding added\n")
            pre_after_edit = run_hook("read_expander.py", {"hookEventName": "PreToolUse", "artifactDirectoryPath": art, "transcriptPath": tp, "toolCall": {"id": "d5", "name": "read_file", "args": {"Path": doc, "StartLine": 1, "EndLine": 200}}})
            self.assertEqual(pre_after_edit, {})


class TestSyntaxGateAndStopGuard(unittest.TestCase):
    def test_syntax_and_premature_stop_guards(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_stop_") as td:
            art = os.path.join(td, "art")
            bad = os.path.join(td, "broken.py")
            with open(bad, "w", encoding="utf-8") as f:
                f.write("def oops(:\n")

            post = run_hook("syntax_gate.py", {"hookEventName": "PostToolUse", "artifactDirectoryPath": art, "toolCall": {"name": "write_file", "args": {"Path": bad}}})
            self.assertIn("SyntaxError", post.get("overwriteResult", ""))
            stop_syn = run_hook("syntax_gate.py", {"hookEventName": "Stop", "artifactDirectoryPath": art, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False})
            self.assertEqual(stop_syn["decision"], "continue")

            # Fix syntax -> syntax gate clears
            with open(bad, "w", encoding="utf-8") as f:
                f.write("def ok():\n    return 1\n")
            run_hook("syntax_gate.py", {"hookEventName": "PostToolUse", "artifactDirectoryPath": art, "toolCall": {"name": "write_file", "args": {"Path": bad}}})

            # Unfinished update_steps while fullyIdle=True -> continue
            tdir = os.path.join(td, "logs")
            os.makedirs(tdir)
            tp = os.path.join(tdir, "transcript.jsonl")
            tpf = os.path.join(tdir, "transcript_full.jsonl")
            with open(tpf, "w", encoding="utf-8") as f:
                for row in [
                    {"type": "USER_INPUT", "content": "Build feature A and B"},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "update_steps", "args": {"steps": [{"title": "A", "status": "done"}, {"title": "B", "status": "pending"}]}}]},
                    {"type": "PLANNER_RESPONSE", "content": "Finished A."},
                ]:
                    f.write(json.dumps(row) + "\n")
            with open(tp, "w", encoding="utf-8") as f:
                f.write("{}\n")

            out = run_hook("syntax_gate.py", {"hookEventName": "Stop", "artifactDirectoryPath": art, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": tp, "lastUserInput": "Build feature A and B"})
            self.assertEqual(out["decision"], "continue")
            # v1.2.0: repeating exact same stop signature allows on 2nd attempt (prevents cross-window nag loops)
            out_repeat = run_hook("syntax_gate.py", {"hookEventName": "Stop", "artifactDirectoryPath": art, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": tp, "lastUserInput": "Build feature A and B"})
            self.assertEqual(out_repeat["decision"], "allow")
            # Different unfinished step still blocks
            with open(tpf, "w", encoding="utf-8") as f:
                for row in [
                    {"type": "USER_INPUT", "content": "Build feature C"},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "update_steps", "args": {"steps": [{"title": "C", "status": "in_progress"}]}}]},
                    {"type": "PLANNER_RESPONSE", "content": "Stopping."},
                ]:
                    f.write(json.dumps(row) + "\n")
            out_new = run_hook("syntax_gate.py", {"hookEventName": "Stop", "artifactDirectoryPath": art, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": tp, "lastUserInput": "Build feature C"})
            self.assertEqual(out_new["decision"], "continue")
            # Background running -> allow
            out_bg = run_hook("syntax_gate.py", {"hookEventName": "Stop", "artifactDirectoryPath": art, "terminationReason": "NO_TOOL_CALL", "fullyIdle": False, "continuationActive": False, "transcriptPath": tp})
            self.assertEqual(out_bg["decision"], "allow")
            # Anti-loop continuationActive -> allow
            out_loop = run_hook("syntax_gate.py", {"hookEventName": "Stop", "artifactDirectoryPath": art, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": True, "transcriptPath": tp})
            self.assertEqual(out_loop["decision"], "allow")

            # Legitimate question -> allow (zero false positive)
            with open(tpf, "w", encoding="utf-8") as f:
                for row in [
                    {"type": "USER_INPUT", "content": "Refactor billing"},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "update_steps", "args": {"steps": [{"title": "Research", "status": "done"}, {"title": "Edit", "status": "pending"}]}}]},
                    {"type": "PLANNER_RESPONSE", "content": "Should I proceed with Option A?"},
                ]:
                    f.write(json.dumps(row) + "\n")
            out_q = run_hook("syntax_gate.py", {"hookEventName": "Stop", "artifactDirectoryPath": art, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False, "transcriptPath": tp, "lastUserInput": "Refactor billing"})
            self.assertEqual(out_q["decision"], "allow")

    def test_v170_trailing_unverified_code_edit_stop_gate(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_v170_ver_") as td:
            art = os.path.join(td, "art")
            tdir = os.path.join(td, "logs")
            os.makedirs(tdir)
            tp = os.path.join(tdir, "transcript.jsonl")
            tpf = os.path.join(tdir, "transcript_full.jsonl")
            # Resolve realpath on code_p while passing symlinked `td` as cwd to verify macOS /var/folders <-> /private/var/folders handling
            code_p = os.path.realpath(os.path.join(td, "service.py"))
            code_p2 = os.path.realpath(os.path.join(td, "helper.py"))
            doc_p = os.path.join(td, "NOTES.md")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "fix bug"}) + "\n")

            def call_stop(user_txt="Fix login handler"):
                return run_hook("syntax_gate.py", {
                    "hookEventName": "Stop",
                    "artifactDirectoryPath": art,
                    "cwd": td,
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                    "transcriptPath": tp,
                    "lastUserInput": user_txt,
                })

            # 1. Pure Q&A, Markdown-only edit, ad-hoc /tmp scratch script, OR parallel failed code edit -> allow (0 extra turns)
            with open(tpf, "w", encoding="utf-8") as f:
                for row in [
                    {"type": "USER_INPUT", "step_index": 10, "content": "<USER_REQUEST>\nUpdate docs\n</USER_REQUEST>"},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [
                        {"name": "write_file", "args": {"Path": doc_p}},
                        {"name": "write_file", "args": {"Path": "/tmp/ad_hoc_probe.py"}},
                        {"name": "edit_file", "args": {"Path": code_p}},
                    ]},
                    {"type": "GENERIC", "status": "DONE", "content": "Created file."},
                    {"type": "GENERIC", "status": "DONE", "content": "Created file."},
                    {"type": "GENERIC", "status": "ERROR", "content": "Encountered error in step execution: target content not found"},
                    {"type": "PLANNER_RESPONSE", "content": "Updated docs."},
                ]:
                    f.write(json.dumps(row) + "\n")
            self.assertEqual(call_stop("Update docs")["decision"], "allow")

            # 2. Authentic single-replacement edit_file + parallel read_file error, followed only by housekeeping (git/ps/lsof/gh/subshell)
            #    AND reply containing negated '不需要你' + user prompt containing '只读接口' + read-only research subagent -> STILL BLOCKED!
            rows_unver = [
                {"type": "USER_INPUT", "step_index": 20, "content": "<USER_REQUEST>\n实现一个只读报表导出接口\n</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [
                    {"name": "edit_file", "args": {"Path": code_p}},
                    {"name": "read_file", "args": {"Path": os.path.join(td, "missing.py")}},
                ]},
                {"type": "GENERIC", "status": "DONE", "content": f"Made 1 replacement in {code_p} starting at line 1 (+2/-1 lines)."},
                {"type": "GENERIC", "status": "ERROR", "content": "Encountered error in tool execution: file not found"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": '(cd /tmp && FOO="a b" git status) && diff -u <(sort a.txt) <(sort b.txt) && ps aux | grep py && gh pr status && git commit -m "fix; run pytest && deploy"'}},
                    {"name": "invoke_subagent", "args": {"TypeName": "research", "Role": "Diff Reviewer", "Prompt": "Review diff"}},
                ]},
                {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n[main abc1234] fix"},
                {"type": "GENERIC", "status": "DONE", "content": 'Created the following subagent:\n{"conversationId": "sub-1"}'},
                {"type": "PLANNER_RESPONSE", "content": "已完成开发并提交，不需要你手动修改任何配置。"},
            ]
            with open(tpf, "w", encoding="utf-8") as f:
                for row in rows_unver:
                    f.write(json.dumps(row) + "\n")
            res_block = call_stop("实现一个只读报表导出接口")
            self.assertEqual(res_block["decision"], "continue")
            self.assertIn("service.py", res_block["reason"])

            # 3. Repeating exact same turn signature (even if leading lines shift in >512KB tail) -> 1-shot dedup allows
            with open(tpf, "w", encoding="utf-8") as f:
                for row in [{"type": "GENERIC", "content": "older"}] * 3 + rows_unver:
                    f.write(json.dumps(row) + "\n")
            self.assertEqual(call_stop("实现一个只读报表导出接口")["decision"], "allow")

            # 4. Async background run_command (`status="RUNNING"`) whose SYSTEM_MESSAGE later reports `exit 1` -> BLOCKED!
            #    Then when background task finishes with `exit 0` -> ALLOWED!
            bg_rows_fail = [
                {"type": "USER_INPUT", "step_index": 30, "content": "Run full suite"},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": code_p}}]},
                {"type": "GENERIC", "status": "DONE", "content": f"Made 1 replacement in {code_p} starting at line 3 (+1/-1 lines)."},
                {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -n auto"}}]},
                {"type": "GENERIC", "status": "RUNNING", "content": "Tool is running as a background task with task id: conv/task-743\nTask Description: pytest"},
                {"type": "SYSTEM_MESSAGE", "content": 'Task id "conv/task-743" finished with result:\nDuration: 32s\nCommand exited with code 1.\n\nCommand output:\n1 failed'},
                {"type": "PLANNER_RESPONSE", "content": "Background tests ran."},
            ]
            with open(tpf, "w", encoding="utf-8") as f:
                for row in bg_rows_fail:
                    f.write(json.dumps(row) + "\n")
            self.assertEqual(call_stop("Run full suite")["decision"], "continue")

            bg_rows_ok = list(bg_rows_fail)
            bg_rows_ok[0] = {"type": "USER_INPUT", "step_index": 31, "content": "Run full suite pass"}
            bg_rows_ok[5] = {"type": "SYSTEM_MESSAGE", "content": 'Task id "conv/task-743" finished with result:\nDuration: 28s\nCommand exited with code 0.\n\nCommand output:\n42 passed'}
            with open(tpf, "w", encoding="utf-8") as f:
                for row in bg_rows_ok:
                    f.write(json.dumps(row) + "\n")
            self.assertEqual(call_stop("Run full suite pass")["decision"], "allow")

            # 5. Earlier edit_file(service.py) followed by batch_edit(helper.py, verifyCmd="pytest -q") PASS clears BOTH;
            #    and batch_exec with `[BLOCKED:deny]` inside test stdout STILL counts as PASS when header says `1/1 passed`!
            with open(tpf, "w", encoding="utf-8") as f:
                for row in [
                    {"type": "USER_INPUT", "step_index": 40, "content": "Fast multi-step edit"},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": code_p}}]},
                    {"type": "GENERIC", "status": "DONE", "content": f"Made 1 replacement in {code_p} starting at line 1 (+1/-1 lines)."},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "mcp_agy-batch_batch_edit", "args": {"edits": [{"path": code_p2}], "verifyCmd": "pytest -q"}}]},
                    {"type": "GENERIC", "status": "DONE", "content": f"[batch_edit: 1/1 files updated in 14ms]\n[1] OK {code_p2} (1 edit(s), lines +1) | syntax OK\n\n## [verify] (PASS, 18ms)\n2 passed"},
                    {"type": "PLANNER_RESPONSE", "content": "Verified."},
                ]:
                    f.write(json.dumps(row) + "\n")
            self.assertEqual(call_stop("Fast multi-step edit")["decision"], "allow")

            with open(tpf, "w", encoding="utf-8") as f:
                for row in [
                    {"type": "USER_INPUT", "step_index": 45, "content": "Test guard stdout"},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": code_p}}]},
                    {"type": "GENERIC", "status": "DONE", "content": f"Made 1 replacement in {code_p} starting at line 1 (+1/-1 lines)."},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [
                        {"name": "mcp_agy-batch_batch_exec", "args": {"cwd": td, "commands": [{"name": "t", "command": "pytest -q"}]}},
                        {"name": "read_file", "args": {"Path": os.path.join(td, "nope.txt")}},
                    ]},
                    {"type": "GENERIC", "status": "DONE", "content": "[batch_exec: 1/1 passed in 50ms wall-time (parallel=1)]\n\n## [t] (PASS, 49ms)\nassert '[BLOCKED:deny]' in out -> OK"},
                    {"type": "GENERIC", "status": "ERROR", "content": "Encountered error in tool execution: file not found"},
                    {"type": "PLANNER_RESPONSE", "content": "Verified."},
                ]:
                    f.write(json.dumps(row) + "\n")
            self.assertEqual(call_stop("Test guard stdout")["decision"], "allow")

            # 6. Passing pytest BEFORE a trailing "last 2-line tweak" edit -> blocked until re-verified!
            with open(tpf, "w", encoding="utf-8") as f:
                for row in [
                    {"type": "USER_INPUT", "step_index": 50, "content": "Polish edge case"},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": code_p}}]},
                    {"type": "GENERIC", "status": "DONE", "content": f"Made 1 replacement in {code_p} starting at line 2 (+1/-1 lines)."},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}]},
                    {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n4 passed in 0.12s"},
                    {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "edit_file", "args": {"Path": code_p}}]},
                    {"type": "GENERIC", "status": "DONE", "content": f"Made 1 replacement in {code_p} starting at line 5 (+1/-1 lines)."},
                    {"type": "PLANNER_RESPONSE", "content": "Tweaked one last line, all done."},
                ]:
                    f.write(json.dumps(row) + "\n")
            self.assertEqual(call_stop("Polish edge case")["decision"], "continue")


class TestSafetyAndSessionContext(unittest.TestCase):
    def test_safety_guard_generic_hardened_and_custom_rules(self):
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "killall chrome"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "(killall python3)"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "(rm -rf ~)"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "rm -rf $(pwd)/tmp_build ~"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "rm -rf $(mktemp -d) ~/Desktop/*"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": 'echo "$(killall python3)"'}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "python3 -c 'print(\"$(killall python3)\")'"}}}), {})
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git commit -m $(cat /tmp/msg) --no-verify"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git push $(echo origin) main --force"}}})["decision"], "force_ask")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": 'bash -c "pkill -f python"'}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "rm -rf ~"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "rm -rf ~/Desktop/"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "rm -rf ~/Desktop/*"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "rm -rf ~/Desktop/tmp_sandbox_dir"}}}), {})
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": 'git commit --no-verify -m "skip"'}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": 'git commit -anm "skip hooks"'}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": 'git --no-pager commit --no-verify -m "bypass1"'}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": 'git --git-dir=.git commit -n -m "bypass2"'}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": 'git -C. commit --no-verify -m "bypass3"'}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": 'git -c core.hooksPath=/dev/null commit -m "bypass4"'}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": '(git commit --no-verify -m "bypass5")'}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git push --no-verify origin feat"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git merge --no-verify feat"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": 'git commit -am "clean nav"'}}}), {})
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": 'git commit -m "--no-verify"'}}}), {})
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": 'git commit --message "-n note"'}}}), {})
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git --no-pager push -f origin main"}}})["decision"], "force_ask")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git push -f origin main"}}})["decision"], "force_ask")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git push --force-with-lease origin main"}}})["decision"], "force_ask")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git add config/prod.env.production"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git add .env.example"}}}), {})
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git add ~/.ssh/id_ed25519"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git clean -fdx"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git clean -nd"}}}), {})
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "pytest tests/ -q"}}}), {})

        with tempfile.TemporaryDirectory(prefix="agy_turbo_guard_") as td:
            with open(os.path.join(td, ".agy-turbo-guard.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "blockedGitAddSuffixes": ["secret_state.json"],
                    "denyPatterns": [{"pattern": "localhost:9999", "decision": "deny", "reason": "Protected test port"}],
                }, f)
            r1 = run_hook("safety_guard.py", {"cwd": td, "toolCall": {"args": {"CommandLine": "git add data/secret_state.json"}}})
            self.assertEqual(r1["decision"], "deny")
            r2 = run_hook("safety_guard.py", {"cwd": td, "toolCall": {"args": {"CommandLine": "curl http://localhost:9999/reset"}}})
            self.assertEqual(r2["decision"], "deny")

    def test_session_context_memory_recovery_and_progress_visibility(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_ctx_") as td:
            mem_root = os.path.join(td, "mem_root")
            repo = os.path.join(td, "demo_repo")
            os.makedirs(os.path.join(repo, "src"))
            os.makedirs(os.path.join(repo, "docs"))
            env_mem = {"PLUGIN_DATA": os.path.join(td, "pdata"), "AGY_TURBO_MEMORY_DIR": mem_root}

            with open(os.path.join(repo, "pyproject.toml"), "w", encoding="utf-8") as f:
                f.write("[project]\nname='demo'\n")
            with open(os.path.join(repo, "CLAUDE.md"), "w", encoding="utf-8") as f:
                f.write("# Demo\n")
            with open(os.path.join(repo, "docs", "DECISIONS.md"), "w", encoding="utf-8") as f:
                f.write("HEAD_DECISION_001\n" + ("history line\n" * 400) + "TAIL_LATEST_DECISION_999\n")
            with open(os.path.join(repo, "src", "service.py"), "w", encoding="utf-8") as f:
                f.write("class OrderService:\n    def create_order(self): pass\n")

            art = os.path.join(td, "art")
            os.makedirs(art)

            # 1. SessionStart injects exact two-tier dir hint + CLAUDE.md + symbol map
            out = run_hook("session_context.py", {"workspacePaths": [repo], "artifactDirectoryPath": art, "transcriptPath": "/tmp/antigravity-cli/t.jsonl"}, env_extra=env_mem)
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("CLAUDE.md", msg)
            self.assertIn("CLI terminal mode", msg)
            self.assertIn("OrderService", msg)
            self.assertIn("_global", msg)
            self.assertIn("HEAD_DECISION_001", msg)
            self.assertIn("TAIL_LATEST_DECISION_999", msg)

            # Extract exact project memory dir and write two-tier MEMORY.md + listed & unlisted topics
            m = re.search(r"two-tier memory directory: `([^`]+)`", msg)
            self.assertIsNotNone(m, msg)
            proj_dir = m.group(1)
            os.makedirs(proj_dir, exist_ok=True)
            with open(os.path.join(proj_dir, "MEMORY.md"), "w", encoding="utf-8") as f:
                f.write("- [Alpha Topic](alpha-topic.md) — PROJECT_FACT_ALPHA\n")
            with open(os.path.join(proj_dir, "alpha-topic.md"), "w", encoding="utf-8") as f:
                f.write("---\ndescription: Alpha topic details\n---\nFull alpha details.\n")
            with open(os.path.join(proj_dir, "orphan-gotcha.md"), "w", encoding="utf-8") as f:
                f.write("---\ndescription: UNLISTED_ORPHAN_SUMMARY\n---\nDetailed orphan gotcha.\n")
            os.makedirs(os.path.join(mem_root, "_global"), exist_ok=True)
            with open(os.path.join(mem_root, "_global", "MEMORY.md"), "w", encoding="utf-8") as f:
                f.write("- [2026-12-20] GLOBAL_PREF_BETA\n")

            # 2. Fresh SessionStart loads _global + MEMORY.md + auto-discovers unlisted orphan topic
            art2 = os.path.join(td, "art2")
            os.makedirs(art2)
            out2 = run_hook("session_context.py", {"workspacePaths": [repo], "artifactDirectoryPath": art2}, env_extra=env_mem)
            msg2 = out2["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("PROJECT_FACT_ALPHA", msg2)
            self.assertIn("GLOBAL_PREF_BETA", msg2)
            self.assertIn("orphan-gotcha.md", msg2)
            self.assertIn("UNLISTED_ORPHAN_SUMMARY", msg2)
            self.assertIn("[mem-ver:", msg2)

            # 2b. Turn-0 after SessionStart skips duplicate injection (same fingerprint)
            tp2 = os.path.join(td, "t2.jsonl")
            with open(tp2, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "SYSTEM_MESSAGE", "content": msg2}) + "\n")
            self.assertEqual(
                run_hook("outline_injector.py", {"artifactDirectoryPath": art2, "workspacePaths": [repo], "transcriptPath": tp2, "invocationNum": 0}, env_extra=env_mem),
                {},
            )

            # 2c. Subagent without SessionStart gets instant Memory Index Sync on invocationNum=0, silent when unchanged
            art_sub = os.path.join(td, "art_sub")
            os.makedirs(art_sub)
            sub_sync = run_hook("outline_injector.py", {"artifactDirectoryPath": art_sub, "workspacePaths": [repo], "invocationNum": 0}, env_extra=env_mem)
            sub_txt = sub_sync["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[Memory Index Sync", sub_txt)
            self.assertIn("alpha-topic.md", sub_txt)
            self.assertEqual(
                run_hook("outline_injector.py", {"artifactDirectoryPath": art_sub, "workspacePaths": [repo], "invocationNum": 0}, env_extra=env_mem),
                {},
            )

            # 2d. Cross-window hot-sync: adding a new topic triggers turn-0 sync in already-open session
            with open(os.path.join(proj_dir, "new-rule.md"), "w", encoding="utf-8") as f:
                f.write("---\ndescription: FRESH_CROSS_WINDOW_RULE\n---\nDetails.\n")
            hot = run_hook("outline_injector.py", {"artifactDirectoryPath": art_sub, "workspacePaths": [repo], "invocationNum": 0}, env_extra=env_mem)
            self.assertIn("FRESH_CROSS_WINDOW_RULE", hot["injectSteps"][0]["systemMessage"]["systemMessage"])

            # 3. Post-compaction recovery injects once per CHECKPOINT (and skips duplicate CHECKPOINT)
            tp = os.path.join(td, "transcript.jsonl")
            with open(tp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "continue"}) + "\n")
                f.write(json.dumps({"type": "CHECKPOINT", "step_index": 50, "created_at": "2026-12-20T01:00:00Z"}) + "\n")
            rec1 = run_hook("outline_injector.py", {"artifactDirectoryPath": art, "workspacePaths": [repo], "transcriptPath": tp, "invocationNum": 1}, env_extra=env_mem)
            rec_txt = rec1["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[Post-Compaction Memory Recovery", rec_txt)
            self.assertIn("GLOBAL_PREF_BETA", rec_txt)
            self.assertIn("PROJECT_FACT_ALPHA", rec_txt)
            self.assertIn("TAIL_LATEST_DECISION_999", rec_txt)
            rec2 = run_hook("outline_injector.py", {"artifactDirectoryPath": art, "workspacePaths": [repo], "transcriptPath": tp, "invocationNum": 2}, env_extra=env_mem)
            self.assertEqual(rec2, {})

            # 4. 4-round silent progress nudge emits human-readable user_markdown (no raw tool names)
            with open(tp, "a", encoding="utf-8") as f:
                for _ in range(4):
                    f.write(json.dumps({
                        "type": "PLANNER_RESPONSE",
                        "content": "",
                        "tool_calls": [
                            {"name": "update_focus", "args": {"focus": "Auditing checkout flow"}},
                            {"name": "read_file", "args": {"Path": "/tmp/checkout.py"}},
                        ],
                    }) + "\n")
            prog = run_hook("outline_injector.py", {"artifactDirectoryPath": art, "workspacePaths": [repo], "transcriptPath": tp, "invocationNum": 4}, env_extra=env_mem)
            sm = prog["injectSteps"][0]["systemMessage"]
            self.assertIn("[Progress Visibility]", sm["systemMessage"])
            self.assertEqual(sm["metadata"]["user_markdown"], "> Working on: Auditing checkout flow · files: checkout.py")

            # 5. Background /swarm worker AND normal invoke_subagent (no USER_EXPLICIT/USER_INPUT) skip progress nudge
            tp_worker = os.path.join(td, "worker.jsonl")
            with open(tp_worker, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "SYSTEM_MESSAGE", "content": "Assigned by swarm"}) + "\n")
                for _ in range(4):
                    f.write(json.dumps({
                        "type": "PLANNER_RESPONSE",
                        "content": "",
                        "tool_calls": [{"name": "read_board", "args": {}}],
                    }) + "\n")
            prog_w = run_hook("outline_injector.py", {"artifactDirectoryPath": art, "workspacePaths": [repo], "transcriptPath": tp_worker, "invocationNum": 4}, env_extra=env_mem)
            self.assertEqual(prog_w, {})

            tp_sub = os.path.join(td, "subagent.jsonl")
            with open(tp_sub, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "Audit codebase"}) + "\n")
                for _ in range(4):
                    f.write(json.dumps({
                        "type": "PLANNER_RESPONSE",
                        "content": "",
                        "tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/app.py"}}],
                    }) + "\n")
            prog_sub = run_hook("outline_injector.py", {"artifactDirectoryPath": art, "workspacePaths": [repo], "transcriptPath": tp_sub, "invocationNum": 4}, env_extra=env_mem)
            self.assertEqual(prog_sub, {})

            # 6. Pre-existing long-lived window on a repo WITHOUT MEMORY.md yet receives exact directory hint on turn-0 / compaction
            repo_fresh = os.path.join(td, "legacy_open_repo")
            os.makedirs(repo_fresh)
            art_legacy = os.path.join(td, "art_legacy")
            os.makedirs(art_legacy)
            legacy_sync = run_hook("outline_injector.py", {"artifactDirectoryPath": art_legacy, "workspacePaths": [repo_fresh], "invocationNum": 0}, env_extra=env_mem)
            legacy_txt = legacy_sync["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("two-tier memory directory:", legacy_txt)
            self.assertIn("legacy_open_repo-", legacy_txt)


class TestOpenSourcePrivacyAudit(unittest.TestCase):
    FORBIDDEN = (
        "/Users/" + "tutu",
        "jd" + ".com",
        "jzt." + "jd",
        "9221-" + "9240",
        "panel_" + "state.json",
        "auth_" + "chain.json",
        "jd_" + "v2",
        "jing" + "faka",
        "kuai" + "che",
    )

    def test_no_private_paths_or_business_leaks(self):
        self_path = os.path.abspath(__file__)
        for cur, dirs, files in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            for fn in files:
                fp = os.path.join(cur, fn)
                if os.path.abspath(fp) == self_path:
                    continue
                with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
                for token in self.FORBIDDEN:
                    self.assertNotIn(token, content, f"Private token {token!r} leaked in {fp}")
                self.assertIsNone(re.search(r"/Users/[A-Za-z0-9._-]+/", content), f"Hardcoded macOS user path in {fp}")


if __name__ == "__main__":
    unittest.main()
