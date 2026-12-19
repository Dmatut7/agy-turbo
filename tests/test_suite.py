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
MCP_DIR = os.path.join(ROOT, "mcp")
if MCP_DIR not in sys.path:
    sys.path.insert(0, MCP_DIR)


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


class TestUTF8OutputClamp(unittest.TestCase):
    def test_clip_utf8_bytes_ascii_cjk_emoji_and_small_budgets(self):
        import agy_batch_mcp as mcp

        self.assertEqual(mcp.DEFAULT_MAX_OUTPUT_BYTES, 8800)
        self.assertEqual(mcp.clip_utf8_bytes("hello", 100), "hello")
        self.assertEqual(mcp.clip_utf8_bytes("hello", 0), "")

        ascii_txt = "a" * 5000
        cjk_txt = "中文测试" * 800
        emoji_txt = "😀🚀🎯" * 600
        for orig in (ascii_txt, cjk_txt, emoji_txt):
            orig_set = set(orig)
            for budget in (128, 256, 1024, 8800):
                out = mcp.clip_utf8_bytes(orig, budget)
                self.assertLessEqual(len(out.encode("utf-8")), budget, f"budget={budget}")
                self.assertNotIn("\ufffd", out)
                if len(orig.encode("utf-8")) > budget:
                    self.assertIn("bytes omitted", out)
                    stripped = re.sub(r"\n\.\.\. \[\d+ bytes omitted\] \.\.\.\n", "", out)
                    self.assertTrue(all(ch in orig_set for ch in stripped), f"budget={budget}")
                else:
                    self.assertEqual(out, orig)

    def test_effective_max_bytes_env_bounds(self):
        import agy_batch_mcp as mcp

        old = os.environ.get(mcp.MAX_OUTPUT_BYTES_ENV)
        try:
            os.environ.pop(mcp.MAX_OUTPUT_BYTES_ENV, None)
            self.assertEqual(mcp.effective_max_bytes(), 8800)
            os.environ[mcp.MAX_OUTPUT_BYTES_ENV] = "16000"
            self.assertEqual(mcp.effective_max_bytes(), 16000)
            os.environ[mcp.MAX_OUTPUT_BYTES_ENV] = "10"
            self.assertEqual(mcp.effective_max_bytes(), 1024)
            os.environ[mcp.MAX_OUTPUT_BYTES_ENV] = "999999"
            self.assertEqual(mcp.effective_max_bytes(), 36000)
            os.environ[mcp.MAX_OUTPUT_BYTES_ENV] = "not-a-number"
            self.assertEqual(mcp.effective_max_bytes(), 8800)
        finally:
            if old is None:
                os.environ.pop(mcp.MAX_OUTPUT_BYTES_ENV, None)
            else:
                os.environ[mcp.MAX_OUTPUT_BYTES_ENV] = old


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
        self.assertEqual(init["result"]["serverInfo"]["version"], "1.2.0")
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

    def test_utf8_output_hard_cap_all_tools(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_cap_") as td:
            big = os.path.join(td, "big.txt")
            line = "NEEDLE " + ("中文数据" * 20)
            with open(big, "w", encoding="utf-8") as f:
                for _ in range(600):
                    f.write(line + "\n")

            res_s = self.rpc("tools/call", {
                "name": "batch_search",
                "arguments": {"cwd": td, "queries": [{"type": "text", "pattern": "NEEDLE", "maxResults": 150}]},
            })
            txt_s = res_s["result"]["content"][0]["text"]
            self.assertLessEqual(len(txt_s.encode("utf-8")), 8800)
            self.assertIn("bytes omitted", txt_s)

            # Explicit large maxChars still clamped to the default 8800 UTF-8 byte cap
            res_s2 = self.rpc("tools/call", {
                "name": "batch_search",
                "arguments": {
                    "cwd": td,
                    "maxChars": 36000,
                    "queries": [{"type": "text", "pattern": "NEEDLE", "maxResults": 150}],
                },
            })
            txt_s2 = res_s2["result"]["content"][0]["text"]
            self.assertLessEqual(len(txt_s2.encode("utf-8")), 8800)

            noisy = f"{sys.executable} -c \"print('中' * 6000)\""
            res_e = self.rpc("tools/call", {
                "name": "batch_exec",
                "arguments": {"cwd": td, "commands": [{"name": "noisy", "command": noisy}]},
            })
            txt_e = res_e["result"]["content"][0]["text"]
            self.assertLessEqual(len(txt_e.encode("utf-8")), 8800)
            self.assertIn("bytes omitted", txt_e)

            fp = os.path.join(td, "mod.py")
            with open(fp, "w", encoding="utf-8") as f:
                f.write("def a():\n    return 1\n")
            res_ed = self.rpc("tools/call", {
                "name": "batch_edit",
                "arguments": {
                    "edits": [{"path": fp, "target": "return 1", "replacement": "return 2"}],
                    "verifyCmd": noisy,
                    "verifyCwd": td,
                },
            })
            txt_ed = res_ed["result"]["content"][0]["text"]
            self.assertLessEqual(len(txt_ed.encode("utf-8")), 8800)
            self.assertIn("[batch_edit: 1/1 files updated", txt_ed)
            self.assertEqual(txt_ed.count("bytes omitted"), 1)

    def test_batch_exec_pipefail(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_pipe_") as td:
            res = self.rpc("tools/call", {
                "name": "batch_exec",
                "arguments": {
                    "cwd": td,
                    "commands": [
                        {"name": "pipe_fail", "command": "false | true"},
                        {"name": "pipe_fail_guarded", "command": "false | true || true"},
                        {"name": "pipe_ok", "command": "echo hi | cat"},
                        {"name": "pipe_sigpipe_head", "command": f"{sys.executable} -c 'print(\"x\\n\" * 20000)' | head -n 3"},
                        {"name": "pipe_sigpipe_downstream_fail", "command": f"{sys.executable} -c 'print(\"x\\n\" * 20000)' | false"},
                    ],
                },
            })
            txt = res["result"]["content"][0]["text"]
            self.assertIn("## [pipe_fail] (FAIL exit=1", txt)
            self.assertIn("## [pipe_fail_guarded] (PASS", txt)
            self.assertIn("## [pipe_ok] (PASS", txt)
            self.assertIn("## [pipe_sigpipe_head] (PASS", txt)
            self.assertIn("## [pipe_sigpipe_downstream_fail] (FAIL exit=1", txt)
            self.assertIn("3/5 passed", txt)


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

    def test_outline_injector_cross_turn_dedup_and_corrupt_state(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_outline_") as td:
            art = os.path.join(td, "art")
            pend = os.path.join(art, "scratch", ".agy_outlines_pending")
            os.makedirs(pend)
            sent_file = os.path.join(art, "scratch", ".agy_outlines_sent.json")

            txt_a = "=== /demo/a.py (900 lines, 3 symbols) ===\n" + "\n".join(
                f"def f{i}(): pass" for i in range(40)
            )
            txt_b = "=== /demo/b.py (1200 lines, 2 symbols) ===\n" + "\n".join(
                f"def g{i}(): pass" for i in range(40)
            )

            def queue(name, txt):
                with open(os.path.join(pend, name), "w", encoding="utf-8") as f:
                    f.write(txt)

            queue("a1.txt", txt_a)
            inj1 = run_hook("outline_injector.py", {"artifactDirectoryPath": art, "invocationNum": 1})
            self.assertIn("a.py", json.dumps(inj1))
            self.assertTrue(os.path.isfile(sent_file))

            # Same outline content re-queued -> consumed & deleted, but not re-injected
            queue("a2.txt", txt_a)
            inj2 = run_hook("outline_injector.py", {"artifactDirectoryPath": art, "invocationNum": 2})
            self.assertEqual(inj2, {})
            self.assertEqual(os.listdir(pend), [])

            # Different outline content still delivered
            queue("b1.txt", txt_b)
            inj3 = run_hook("outline_injector.py", {"artifactDirectoryPath": art, "invocationNum": 3})
            self.assertIn("b.py", json.dumps(inj3))

            # Corrupted sent-state file -> fail-open (no crash, still injects, original file intact)
            with open(sent_file, "w", encoding="utf-8") as f:
                f.write("{corrupted json")
            queue("c1.txt", txt_a)
            inj4 = run_hook("outline_injector.py", {"artifactDirectoryPath": art, "invocationNum": 4})
            self.assertIn("a.py", json.dumps(inj4))
            with open(sent_file, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "{corrupted json")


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

    def test_stop_hook_external_wake_allow_and_completed_block(self):
        def write_transcript(tdir, rows):
            os.makedirs(tdir, exist_ok=True)
            tp = os.path.join(tdir, "transcript.jsonl")
            tpf = os.path.join(tdir, "transcript_full.jsonl")
            with open(tpf, "w", encoding="utf-8") as f:
                for row in rows:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
            with open(tp, "w", encoding="utf-8") as f:
                f.write("{}\n")
            return tp

        base_rows = [
            {"type": "USER_INPUT", "content": "Build feature A and B"},
            {
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {
                        "name": "update_steps",
                        "args": {
                            "steps": [
                                {"title": "A", "status": "done"},
                                {"title": "B", "status": "pending"},
                            ]
                        },
                    }
                ],
            },
        ]

        def stop_with(rows):
            with tempfile.TemporaryDirectory(prefix="agy_turbo_wake_") as td:
                art = os.path.join(td, "art")
                os.makedirs(art)
                tp = write_transcript(os.path.join(td, "logs"), rows)
                return run_hook("syntax_gate.py", {
                    "hookEventName": "Stop",
                    "artifactDirectoryPath": art,
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                    "transcriptPath": tp,
                    "lastUserInput": "Build feature A and B",
                })

        # Pending external push wake -> allow
        out_wake = stop_with(base_rows + [
            {"type": "TOOL_OUTPUT", "content": json.dumps({"wakeArmed": True, "pendingCount": 1, "ready": False})},
            {"type": "PLANNER_RESPONSE", "content": "Background push pending."},
        ])
        self.assertEqual(out_wake["decision"], "allow")

        # Nested dict result field also recognized
        out_nested = stop_with(base_rows + [
            {"type": "TOOL_RESULT", "result": {"wakeArmed": True, "pendingCount": 1}},
            {"type": "PLANNER_RESPONSE", "content": "Background push pending."},
        ])
        self.assertEqual(out_nested["decision"], "allow")

        # Partially completed batch JSON (1 completed in results[], 1 still pending at top level) -> allow
        out_partial_batch = stop_with(base_rows + [
            {
                "type": "TOOL_OUTPUT",
                "content": json.dumps({
                    "ok": True,
                    "ready": False,
                    "pendingCount": 1,
                    "completedCount": 1,
                    "results": [{"status": "completed"}],
                    "pending": [{"status": "running"}],
                    "wakeArmed": True,
                }),
            },
            {"type": "PLANNER_RESPONSE", "content": "Waiting for remaining worker."},
        ])
        self.assertEqual(out_partial_batch["decision"], "allow")

        # Same-batch mixed outputs: one tool completed, another still awaiting wake -> allow
        out_mixed = stop_with(base_rows + [
            {"type": "TOOL_OUTPUT", "content": "{\"status\":\"completed\"}"},
            {"type": "TOOL_OUTPUT", "content": "{\"wakeArmed\":true,\"pendingCount\":2,\"ready\":false}"},
            {"type": "PLANNER_RESPONSE", "content": "Background push pending."},
        ])
        self.assertEqual(out_mixed["decision"], "allow")

        # Completed outputs must still block (continue)
        for completed_payload in (
            {"wakeArmed": True, "ready": True, "pendingCount": 1},
            {"wakeArmed": True, "pendingCount": 0},
            {"wakeArmed": True, "ready": True},
            {"wakeArmed": True, "status": "completed"},
        ):
            out_done = stop_with(base_rows + [
                {"type": "TOOL_OUTPUT", "content": json.dumps(completed_payload)},
                {"type": "PLANNER_RESPONSE", "content": "Background push pending."},
            ])
            self.assertEqual(out_done["decision"], "continue", f"payload={completed_payload}")

        # Syntax errors still take precedence over wakeArmed
        with tempfile.TemporaryDirectory(prefix="agy_turbo_wake_syn_") as td:
            art = os.path.join(td, "art")
            os.makedirs(art)
            bad = os.path.join(td, "broken.py")
            with open(bad, "w", encoding="utf-8") as f:
                f.write("def oops(:\n")
            run_hook("syntax_gate.py", {
                "hookEventName": "PostToolUse",
                "artifactDirectoryPath": art,
                "toolCall": {"name": "write_file", "args": {"Path": bad}},
            })
            tp = write_transcript(os.path.join(td, "logs"), base_rows + [
                {"type": "TOOL_OUTPUT", "content": json.dumps({"wakeArmed": True, "pendingCount": 1})},
                {"type": "PLANNER_RESPONSE", "content": "Background push pending."},
            ])
            out_syn = run_hook("syntax_gate.py", {
                "hookEventName": "Stop",
                "artifactDirectoryPath": art,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "transcriptPath": tp,
                "lastUserInput": "Build feature A and B",
            })
            self.assertEqual(out_syn["decision"], "continue")
            self.assertIn("syntax", out_syn["reason"].lower())


class TestSafetyAndSessionContext(unittest.TestCase):
    def test_safety_guard_generic_and_custom_rules(self):
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "killall chrome"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "rm -rf ~"}}})["decision"], "deny")
        self.assertEqual(run_hook("safety_guard.py", {"toolCall": {"args": {"CommandLine": "git push -f origin main"}}})["decision"], "ask")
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

    def test_session_context_and_repo_index(self):
        with tempfile.TemporaryDirectory(prefix="agy_turbo_ctx_") as td:
            os.makedirs(os.path.join(td, "src"))
            with open(os.path.join(td, "pyproject.toml"), "w", encoding="utf-8") as f:
                f.write("[project]\nname='demo'\n")
            with open(os.path.join(td, "CLAUDE.md"), "w", encoding="utf-8") as f:
                f.write("# Demo\n")
            with open(os.path.join(td, "src", "service.py"), "w", encoding="utf-8") as f:
                f.write("class OrderService:\n    def create_order(self): pass\n")
            out = run_hook("session_context.py", {"workspacePaths": [td], "transcriptPath": "/tmp/antigravity-cli/t.jsonl"}, env_extra={"PLUGIN_DATA": os.path.join(td, "pdata")})
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("CLAUDE.md", msg)
            self.assertIn("CLI terminal mode", msg)
            self.assertIn("OrderService", msg)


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
                # In git worktrees `.git` is a pointer file holding the external gitdir path.
                if fn == ".git" or fn.endswith(".pyc"):
                    continue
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
