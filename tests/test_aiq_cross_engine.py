"""Exact task and CLI evidence regressions. All engines here are local fakes."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1]
FAKE = r'''
import json, os, pathlib, re, sys, time
engine, args = sys.argv[1], sys.argv[2:]
if args == ["--version"]:
    print("2.1.321" if engine == "claude" else "codex-cli 0.99.0")
    sys.exit(0)
if args in (["auth", "status"], ["login", "status"]):
    if engine == "claude":
        print(json.dumps({"loggedIn": True, "authMethod": "claude.ai",
                          "accessToken": "DO-NOT-ECHO", "email": "private@example.invalid"}))
    else:
        print("Logged in using ChatGPT", file=sys.stderr)
    sys.exit(0)
root = pathlib.Path.cwd()
match = re.search(r"t-\d{8}-[0-9a-f]{4}", " ".join(args))
if not match:
    sys.exit(91)
task = match.group(0)
folder = root / ".aiq" / "tasks" / task
(folder / "seen_args.json").write_text(json.dumps(args), encoding="utf-8")
prompt = (folder / "prompt.md").read_text(encoding="utf-8")
mode = os.environ.get("WC_FAKE_MODE", "success")
flag = "--model" if engine == "claude" else "-m"
model = args[args.index(flag) + 1] if flag in args else "fake-default"
if mode == "mismatch":
    model = "different-model"
session = "12345678-1234-1234-1234-123456789abc"
if mode != "unstructured":
    if engine == "claude":
        print(json.dumps({"type": "system", "subtype": "init", "session_id": session, "model": model}), flush=True)
    else:
        print("OpenAI Codex v0.99.0 (research preview)\n--------\nworkdir: " + str(root)
              + "\nmodel: " + model + "\nprovider: openai\nsession id: " + session
              + "\n--------", file=sys.stderr, flush=True)
if mode == "sleep":
    while True:
        (folder / "beat").write_text("alive", encoding="utf-8")
        time.sleep(0.2)
if mode == "mutate":
    (root / os.environ["WC_MUTATE"]).write_text("changed by fake", encoding="utf-8")
text = "Independent review"
material = re.search(r"稿件：([^\n]+)", prompt)
if material:
    text += ": " + (root / material.group(1)).read_text(encoding="utf-8")
    text = json.dumps({"status": "blocked" if mode == "blocked" else "succeeded",
                       "review_text": text, "error": "permission denied" if mode == "blocked" else None})
if mode != "noresult":
    (folder / "result.md").write_text("  " if mode == "empty" else text, encoding="utf-8")
if engine == "claude" and mode != "unstructured":
    print(json.dumps({"type": "result", "subtype": "success", "is_error": mode == "reported_error",
                      "session_id": session}), flush=True)
if mode == "unstructured":
    print('I am the requested model. {"model": "' + model + '"}')
sys.exit(7 if mode == "nonzero" else 0)
'''


def load_module(path, name):
    module = types.ModuleType(name)
    module.__file__ = str(path)
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), module.__dict__)
    return module


class SandboxCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="whitecoat-test-")
        self.root = Path(self.temp.name) / "工作室 space"
        self.root.mkdir()
        self.root = self.root.resolve(strict=True)
        shutil.copy2(SOURCE / "aiq.py", self.root / "aiq.py")
        self.module = load_module(self.root / "aiq.py", "test_aiq")
        fakebin = self.root / "fakebin"
        fakebin.mkdir()
        script = fakebin / "engine.py"
        script.write_text(FAKE, encoding="utf-8")
        self.env = dict(os.environ)
        for key in list(self.env):
            if key.startswith("WC_"):
                self.env.pop(key)
        self.env.update(WC_PYTHON=sys.executable, WC_SCRIPT=str(script))
        self.env["PATH"] = str(fakebin) + os.pathsep + (
            str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32")
            if os.name == "nt" else "/usr/bin:/bin")
        for name in ("claude", "codex"):
            if os.name == "nt":
                (fakebin / (name + ".cmd")).write_text(
                    '@echo off\r\n"%WC_PYTHON%" -B "%WC_SCRIPT%" ' + name + ' %*\r\n', encoding="ascii")
            else:
                executable = fakebin / name
                executable.write_text('#!/bin/sh\nexec "$WC_PYTHON" -B "$WC_SCRIPT" ' + name + ' "$@"\n', encoding="utf-8")
                executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
        self.aiq("status")  # Create only this fixture's database.

    def tearDown(self):
        self.temp.cleanup()

    def aiq(self, *args, env=None):
        result = subprocess.run([sys.executable, "-B", str(self.root / "aiq.py"), *args, "--json"],
                                cwd=self.root, env=env or self.env, capture_output=True, timeout=60)
        stdout = result.stdout.decode("utf-8", "replace")
        self.assertTrue(stdout.strip(), result.stderr.decode("utf-8", "replace"))
        return result.returncode, json.loads(stdout)

    def add(self, title, engine="claude", **extra):
        args = ["add", title, "--engine", engine, "--write", title + ".txt"]
        if extra.get("depends"):
            args += ["--depends-on", extra["depends"]]
        rc, result = self.aiq(*args)
        self.assertEqual(rc, 0, result)
        return result["id"]

    def row(self, task):
        con = sqlite3.connect(self.root / ".aiq" / "tasks.db")
        con.row_factory = sqlite3.Row
        try:
            return dict(con.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone())
        finally:
            con.close()

    def run_task(self, task, mode="success", engine="claude"):
        env = dict(self.env, WC_FAKE_MODE=mode)
        return self.aiq("run", "--id", task, "--engine", engine, "--model", "fixture-model",
                        "--capture-metadata", "--timeout-seconds", "10", env=env)


class ExactRunTests(SandboxCase):
    def test_exact_id_never_claims_earlier_runnable_peer(self):
        earlier = self.add("earlier")
        target = self.add("target", engine="codex")
        rc, result = self.run_task(target, engine="codex")
        self.assertEqual(rc, 0, result)
        self.assertEqual((result["id"], result["engine"], result["status"]), (target, "codex", "done"))
        self.assertTrue(result["model_verified"])
        self.assertEqual(self.row(earlier)["attempt"], 0)
        self.assertEqual(self.row(earlier)["status"], "queued")
        self.assertFalse((self.root / ".aiq/tasks" / earlier / "seen_args.json").exists())

    def test_unavailable_id_dependency_and_loop_do_not_claim_peer(self):
        peer = self.add("peer")
        dependent = self.add("dependent", depends=peer)
        for task in ("t-20000101-ffff", dependent):
            rc, result = self.run_task(task)
            self.assertEqual(rc, 2)
            self.assertEqual(result["error"], "not_claimable")
        rc, _ = self.aiq("run", "--id", peer, "--loop")
        self.assertEqual(rc, 2)
        self.assertEqual(self.row(peer)["attempt"], 0)

    def test_two_engines_record_actual_model_and_attempt(self):
        for engine in ("claude", "codex"):
            with self.subTest(engine=engine):
                task = self.add(engine, engine=engine)
                _, result = self.run_task(task, engine=engine)
                self.assertEqual(result["status"], "done", result)
                self.assertEqual(result["actual_model"], "fixture-model")
                self.assertTrue(result["model_verified"])
                record = json.loads((self.root / result["metadata_file"]).read_text(encoding="utf-8"))
                self.assertEqual((record["task_id"], record["attempt"], record["engine"]), (task, 1, engine))
                self.assertTrue(record["process_stopped"])
                args = json.loads((self.root / ".aiq/tasks" / task / "seen_args.json").read_text(encoding="utf-8"))
                self.assertFalse(any("dangerously" in arg for arg in args))

    def test_unverified_mismatch_error_and_empty_results_never_done(self):
        for mode in ("unstructured", "mismatch", "reported_error", "empty", "nonzero"):
            with self.subTest(mode=mode):
                task = self.add(mode)
                _, result = self.run_task(task, mode)
                self.assertEqual(result["status"], "needs_decision")
                if mode == "unstructured":
                    self.assertIsNone(result["actual_model"])
                if mode == "mismatch":
                    self.assertEqual(result["actual_model"], "different-model")
                    self.assertFalse(result["model_verified"])

    def test_previous_result_and_metadata_cannot_satisfy_new_attempt(self):
        task = self.add("stale")
        self.run_task(task, "nonzero")
        self.assertEqual(self.aiq("requeue", task)[0], 0)
        _, result = self.run_task(task, "noresult")
        self.assertEqual(result["status"], "needs_decision")
        self.assertEqual(result["attempt"], 2)
        self.assertIn("attempt-2", result["metadata_file"])
        self.assertFalse((self.root / ".aiq/tasks" / task / "result.md").exists())

    def test_timeout_stop_uncertainty_retains_owner(self):
        task = self.add("uncertain")
        args = self.module.build_parser().parse_args(["run", "--id", task, "--model", "fixture-model",
                                                      "--capture-metadata", "--json"])
        process = unittest.mock.Mock()
        process.wait.side_effect = subprocess.TimeoutExpired("fake", 1)
        with patch.object(self.module, "find_engines", return_value={"claude": "fake", "codex": "fake"}), \
                patch.object(self.module.subprocess, "Popen", return_value=process), \
                patch.object(self.module, "git_status", return_value=None), \
                patch.object(self.module, "kill_tree", side_effect=self.module.Usage("stop unknown")), \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(self.module.Usage):
                self.module.run_once(args)
        row = self.row(task)
        self.assertEqual(row["status"], "running")
        self.assertTrue(row["claim_token"])
        record = json.loads((self.root / ".aiq/tasks" / task / "attempt-1.execution.json").read_text(encoding="utf-8"))
        self.assertFalse(record["process_stopped"])

    def test_confirmed_timeout_releases_only_its_claim(self):
        task = self.add("confirmed")
        peer = self.add("waiting")
        args = self.module.build_parser().parse_args(["run", "--id", task, "--model", "fixture-model",
                                                      "--capture-metadata", "--json"])
        process = unittest.mock.Mock(returncode=-9)
        process.wait.side_effect = subprocess.TimeoutExpired("fake", 1)
        with patch.object(self.module, "find_engines", return_value={"claude": "fake", "codex": "fake"}), \
                patch.object(self.module.subprocess, "Popen", return_value=process), \
                patch.object(self.module, "git_status", return_value=None), \
                patch.object(self.module, "kill_tree") as stop, redirect_stdout(io.StringIO()):
            self.assertEqual(self.module.run_once(args), "timeout")
            stop.assert_called_once_with(process)
        self.assertEqual(self.row(task)["status"], "needs_decision")
        self.assertIsNone(self.row(task)["claim_token"])
        self.assertEqual(self.row(peer)["attempt"], 0)


class MetadataUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.aiq = load_module(SOURCE / "aiq.py", "metadata_aiq")

    def test_model_prose_and_nested_json_are_not_identity(self):
        for text in ('{"model":"wanted"}', '{"type":"assistant","message":{"content":"model: wanted"}}',
                     '{"type":"result","result":"{\\"model\\":\\"wanted\\"}"}'):
            self.assertIsNone(self.aiq.execution_metadata("claude", "wanted", text, "")["actual_model"])
            self.assertIsNone(self.aiq.execution_metadata("codex", "wanted", text, "")["actual_model"])

    def test_codex_only_accepts_initial_stderr_header_for_this_workspace(self):
        header = ("OpenAI Codex v1.2.3\n--------\nworkdir: " + str(self.aiq.ROOT)
                  + "\nmodel: wanted\nprovider: openai\nsession id: abcdef123456\n--------\n")
        self.assertTrue(self.aiq.execution_metadata("codex", "wanted", "", header)["model_verified"])
        startup = ("Reading additional input from stdin...\n"
                   "2026-11-26T12:54:53.530194Z ERROR codex_models_manager::cache: failed to load models cache: missing field\n")
        self.assertTrue(self.aiq.execution_metadata("codex", "wanted", "", startup + header)["model_verified"])
        for out, err in ((header, ""), ("", "model says:\n" + header),
                         ("", header.replace("provider: openai", "provider: thirdparty")),
                         ("", header.replace(str(self.aiq.ROOT), str(self.aiq.ROOT / "other")))):
            self.assertIsNone(self.aiq.execution_metadata("codex", "wanted", out, err)["actual_model"])

    def test_conflicting_claude_message_model_is_unverified(self):
        data = "\n".join(json.dumps(e) for e in (
            {"type": "system", "subtype": "init", "session_id": "s", "model": "wanted"},
            {"type": "assistant", "message": {"model": "other"}},
            {"type": "result", "session_id": "s", "subtype": "success", "is_error": False}))
        self.assertFalse(self.aiq.execution_metadata("claude", "wanted", data, "")["model_verified"])

    def test_capture_argv_and_environment_do_not_bypass_permissions(self):
        for engine in ("claude", "codex"):
            args = self.aiq.build_argv(engine, engine, "t-1", "private\ncontent", False, "wanted", True)
            self.assertFalse(any("dangerously" in arg for arg in args))
            self.assertNotIn("private\ncontent", args)
        with patch.dict(os.environ, {"CODEX_API_KEY": "secret", "OPENAI_API_KEY": "secret",
                                     "CLAUDE_CODE_OAUTH_TOKEN": "retained"}, clear=True):
            env, removed = self.aiq.child_env()
            self.assertNotIn("CODEX_API_KEY", env)
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "retained")


if __name__ == "__main__":
    unittest.main()
