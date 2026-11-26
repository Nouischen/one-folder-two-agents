"""Course installer/review behavior, using disposable files and fake CLIs only."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import unittest
from unittest.mock import patch

try:
    from .test_aiq_cross_engine import SandboxCase, SOURCE, load_module
except ImportError:
    from test_aiq_cross_engine import SandboxCase, SOURCE, load_module


class WhitecoatCase(SandboxCase):
    def setUp(self):
        super().setUp()
        shutil.copy2(SOURCE / "whitecoat.py", self.root / "whitecoat.py")
        self.wc = load_module(self.root / "whitecoat.py", "test_whitecoat")
        self.platform = patch.object(self.wc, "windows_supported", return_value=True)
        self.platform.start()
        self.addCleanup(self.platform.stop)

    def args(self, article="article.md", engine="claude", request=None, timeout=900, model="fixture-model"):
        return argparse.Namespace(engine=engine, model=model, article=article,
                                  request_file=request, timeout_seconds=timeout)

    def review(self, **kwargs):
        mode = kwargs.pop("mode", "success")
        with patch.dict(os.environ, dict(self.env, WC_FAKE_MODE=mode), clear=True):
            return self.wc.review(self.args(**kwargs), self.root)

    def package(self):
        package = self.root / "download"
        package.mkdir()
        for name in ("aiq.py", "whitecoat.py"):
            shutil.copy2(SOURCE / name, package / name)
        (package / "whitecoat").mkdir()
        (package / "whitecoat/METHOD.md").write_text(
            "先獨立保存意見，再呼叫另一家；只審原稿，等醫師裁決。\n", encoding="utf-8")
        return package


class InstallerTests(WhitecoatCase):
    def test_preserves_course_rules_tasks_and_earliest_backup_on_reinstall(self):
        package = self.package()
        task = self.add("pending")
        originals = {
            "CLAUDE.md": b"owner rules\r\n",
            "AGENTS.md": b"agent personal rules\n",
            "開始這裡.md": "前六課入口\r\n".encode("utf-8"),
            "課程進度.md": "已核准的進度\n".encode("utf-8"),
            "工作模板/文獻版.md": "既有方法\n".encode("utf-8"),
            "工作模板/跨引擎協作.md": "使用者自己留下的註解\n".encode("utf-8"),
        }
        for name, data in originals.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (self.root / "aiq.py").write_bytes(b"# earlier installation\n")
        before_db = self.row(task)
        installed = self.wc.install(str(self.root), package)
        self.assertEqual(installed["status"], "succeeded", installed)
        self.assertEqual(self.row(task), before_db)
        backup = Path(installed["backup"])
        self.assertEqual((backup / "aiq.py").read_bytes(), b"# earlier installation\n")
        self.assertEqual((backup / "CLAUDE.md").read_bytes(), originals["CLAUDE.md"])
        with closing(sqlite3.connect(backup / ".aiq/tasks.db")) as con:
            self.assertEqual(con.execute("SELECT status FROM tasks WHERE id=?", (task,)).fetchone()[0], "queued")
        for name in ("課程進度.md", "工作模板/文獻版.md"):
            self.assertEqual((self.root / name).read_bytes(), originals[name])
        snapshots = {}
        for name in ("CLAUDE.md", "AGENTS.md", "開始這裡.md"):
            data = (self.root / name).read_bytes()
            self.assertTrue(data.startswith(originals[name]))
            self.assertEqual(data.count(self.wc.ENTRY_START.encode()), 1)
            self.assertNotIn(b"<!-- AIQ:BEGIN -->", data)
            snapshots[name] = data
        result = self.wc.install(str(self.root), package)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(result["updated"], [])
        self.assertIsNone(result["backup"])
        for name, data in snapshots.items():
            self.assertEqual((self.root / name).read_bytes(), data)
        self.assertTrue(backup.is_dir())
        self.assertEqual((backup / "aiq.py").read_bytes(), b"# earlier installation\n")

    def test_running_and_corrupt_database_refuse_before_overwrite(self):
        package = self.package()
        task = self.add("running")
        self.aiq("claim", "--id", task)
        before = (self.root / "whitecoat.py").read_bytes()
        result = self.wc.install(str(self.root), package)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("running", result["error"])
        self.assertEqual((self.root / "whitecoat.py").read_bytes(), before)
        self.assertEqual(self.row(task)["status"], "running")
        self.assertFalse((self.root / ".whitecoat-install.lock").exists())
        # A separate database path avoids damaging an active test connection.
        other = self.root / "corrupt studio"
        (other / ".aiq").mkdir(parents=True)
        (other / ".aiq/tasks.db").write_bytes(b"not sqlite")
        result = self.wc.install(str(other), package)
        self.assertEqual(result["status"], "blocked")
        self.assertFalse((other / "aiq.py").exists())

    def test_legacy_queue_is_backed_up_without_migration_or_reset(self):
        package = self.package()
        task = self.add("legacy")
        with closing(sqlite3.connect(self.root / ".aiq/tasks.db")) as con:
            for column in ("claim_token", "started_at", "before_state"):
                con.execute("ALTER TABLE tasks DROP COLUMN " + column)
            columns = list(con.execute("PRAGMA table_info(tasks)"))
        result = self.wc.install(str(self.root), package)
        self.assertEqual(result["status"], "succeeded", result)
        with closing(sqlite3.connect(self.root / ".aiq/tasks.db")) as con:
            self.assertEqual(list(con.execute("PRAGMA table_info(tasks)")), columns)
            self.assertEqual(con.execute("SELECT status FROM tasks WHERE id=?", (task,)).fetchone()[0], "queued")

    def test_bad_marker_and_existing_lock_preserve_all_files(self):
        package = self.package()
        original = b"owner\n<!-- WHITECOAT:BEGIN -->\nincomplete"
        (self.root / "CLAUDE.md").write_bytes(original)
        result = self.wc.install(str(self.root), package)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual((self.root / "CLAUDE.md").read_bytes(), original)
        self.assertFalse((self.root / ".whitecoat-backups").exists())
        lock = self.root / ".whitecoat-install.lock"
        lock.write_bytes(b"another installer")
        result = self.wc.install(str(self.root), package)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(lock.read_bytes(), b"another installer")

    def test_install_rejects_home_parent_and_traversal(self):
        for target in (Path.home(), Path.home().parent, self.root / ".."):
            result = self.wc.install(str(target), self.package() if not (self.root / "download").exists()
                                     else self.root / "download")
            self.assertEqual(result["status"], "blocked", result)


class ReviewTests(WhitecoatCase):
    def setUp(self):
        super().setUp()
        self.article = "這是作者核定的原稿。\n".encode("utf-8")
        (self.root / "article.md").write_bytes(self.article)

    def test_both_directions_return_this_review_and_leave_peer_and_source(self):
        peer = self.add("unrelated")
        (self.root / "入口自己的答案.md").write_text("SECRET ENTRY ANSWER", encoding="utf-8")
        for engine in ("claude", "codex"):
            with self.subTest(engine=engine):
                result = self.review(engine=engine)
                self.assertEqual(result["status"], "succeeded", result)
                self.assertTrue(result["source_unchanged"])
                self.assertTrue(result["model_verified"])
                self.assertEqual(result["actual_model"], "fixture-model")
                self.assertIn(self.article.decode().strip(), result["review_text"])
                self.assertEqual(Path(result["review_file"]).read_text(encoding="utf-8"), result["review_text"])
                self.assertEqual(self.row(result["task_id"])["engine_used"], engine)
                folder = self.root / ".aiq/tasks" / result["task_id"]
                prompt = (folder / "prompt.md").read_text(encoding="utf-8")
                self.assertNotIn("SECRET ENTRY ANSWER", prompt)
                self.assertNotIn("入口自己的答案", prompt)
        self.assertEqual((self.root / "article.md").read_bytes(), self.article)
        self.assertEqual(self.row(peer)["attempt"], 0)

    def test_request_is_frozen_and_original_files_are_declared_reads(self):
        (self.root / "request.txt").write_text("請看句子的可讀性", encoding="utf-8")
        result = self.review(request="request.txt")
        self.assertEqual(result["status"], "succeeded", result)
        row = self.row(result["task_id"])
        reads = json.loads(row["read_scope"])
        self.assertIn("article.md", reads)
        self.assertIn("request.txt", reads)
        frozen = Path(result["record_dir"]) / "request.md"
        self.assertEqual(frozen.read_text(encoding="utf-8"), "請看句子的可讀性")

    def test_active_writer_conflict_never_calls_model(self):
        rc, added = self.aiq("add", "writer", "--write", "article.md", "--engine", "claude")
        self.assertEqual(rc, 0)
        self.aiq("claim", "--id", added["id"])
        result = self.review()
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["task_id"])
        self.assertEqual(self.row(added["id"])["status"], "running")
        self.assertFalse(list((self.root / ".aiq/tasks").glob("*/seen_args.json")))

    def test_explicit_exchange_material_is_frozen_without_reading_unlisted_opinion(self):
        exchange = "第一輪搭檔：請調整順序。入口回應：採納。修訂稿：先列問題，再整理報告。\n"
        (self.root / "exchange.md").write_text(exchange, encoding="utf-8")
        (self.root / "request.txt").write_text("請核對本輪交換內容與修訂稿，不要再做首輪獨立挑句。", encoding="utf-8")
        (self.root / "unlisted-opinion.md").write_text("UNLISTED SECRET", encoding="utf-8")
        result = self.review(article="exchange.md", request="request.txt")
        self.assertEqual(result["status"], "succeeded", result)
        self.assertTrue(result["inputs_unchanged"])
        self.assertIn(exchange.strip(), result["review_text"])
        row = self.row(result["task_id"])
        self.assertNotIn("unlisted-opinion.md", json.loads(row["read_scope"]))
        prompt = (self.root / ".aiq/tasks" / result["task_id"] / "prompt.md").read_text(encoding="utf-8")
        self.assertNotIn("不讀入口自己的意見", prompt)
        self.assertIn("不另讀未列為本輪素材", prompt)
        self.assertEqual((self.root / "exchange.md").read_text(encoding="utf-8"), exchange)

    def test_invalid_inputs_block_before_any_cli_probe(self):
        (self.root / "bad.md").write_bytes(b"\xff\x00")
        (self.root / "empty.txt").write_text("  ", encoding="utf-8")
        (self.root / "directory.md").mkdir()
        outside = self.root.parent / "outside.md"
        outside.write_text("outside", encoding="utf-8")
        for article in ("../outside.md", str(outside), "bad.md", "empty.txt", "directory.md",
                        ".aiq/tasks.db", "article.docx", "missing.md"):
            with self.subTest(article=article), patch.object(self.wc, "cli_status") as probe:
                result = self.wc.review(self.args(article=article), self.root)
                self.assertNotEqual(result["status"], "succeeded")
                self.assertIsNone(result["task_id"])
                probe.assert_not_called()
        for timeout in (0, -1, 3601):
            self.assertEqual(self.wc.review(self.args(timeout=timeout), self.root)["status"], "blocked")
        self.assertEqual(self.wc.review(self.args(model="x & injected"), self.root)["status"], "blocked")

    def test_symlink_source_or_output_parent_is_refused(self):
        link = self.root / "link.md"
        try:
            link.symlink_to(self.root / "article.md")
        except OSError:
            self.skipTest("symlink privilege unavailable")
        result = self.review(article="link.md")
        self.assertEqual(result["status"], "blocked")
        outside = self.root.parent / "external-output"
        outside.mkdir()
        (self.root / ".whitecoat").symlink_to(outside, target_is_directory=True)
        result = self.review()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(list(outside.iterdir()), [])

    def test_unknown_model_is_not_success_but_keeps_review(self):
        result = self.review(mode="unstructured")
        self.assertEqual(result["status"], "blocked", result)
        self.assertIsNone(result["actual_model"])
        self.assertFalse(result["model_verified"])
        self.assertTrue(result["review_text"])
        self.assertEqual(self.row(result["task_id"])["status"], "needs_decision")

    def test_nonzero_empty_and_changed_source_do_not_succeed(self):
        for mode in ("nonzero", "empty", "blocked"):
            with self.subTest(mode=mode):
                result = self.review(mode=mode)
                self.assertNotEqual(result["status"], "succeeded")
                self.assertTrue(result["source_unchanged"])
        with patch.dict(os.environ, dict(self.env, WC_FAKE_MODE="mutate", WC_MUTATE="article.md"), clear=True):
            result = self.wc.review(self.args(), self.root)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["source_unchanged"])
        self.assertEqual((Path(result["record_dir"]) / "article.md").read_bytes(), self.article)
        self.assertEqual((self.root / "article.md").read_text(encoding="utf-8"), "changed by fake")
        self.assertEqual(self.row(result["task_id"])["status"], "needs_decision")

    def test_doctor_redacts_account_fields_and_never_calls_model(self):
        with patch.dict(os.environ, self.env, clear=True):
            result = self.wc.doctor(self.root)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertFalse(result["model_called"])
        rendered = json.dumps(result)
        self.assertNotIn("DO-NOT-ECHO", rendered)
        self.assertNotIn("private@example.invalid", rendered)
        self.assertTrue(all(engine["path"] and engine["version"] for engine in result["engines"].values()))
        self.assertFalse(list((self.root / ".aiq/tasks").glob("*/seen_args.json")))

    def test_api_or_unknown_auth_blocks_before_task_creation(self):
        aiq = self.wc.load_aiq(self.root)
        with patch.object(aiq, "find_engines", return_value={"claude": "fake", "codex": "fake"}), \
                patch.object(self.wc, "probe", side_effect=[
                    (0, "2.1.321", ""),
                    (0, json.dumps({"loggedIn": True, "authMethod": "api_key", "token": "SECRET"}), "")]):
            state = self.wc.cli_status("claude", aiq, self.root)
        self.assertFalse(state["ready"])
        self.assertEqual(state["login_mode"], "api_or_third_party")
        self.assertNotIn("SECRET", json.dumps(state))
        with patch.object(self.wc, "cli_status", return_value=state):
            result = self.wc.review(self.args(), self.root)
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["task_id"])

    def test_probe_timeout_does_not_claim_completion(self):
        aiq = self.wc.load_aiq(self.root)
        process = unittest.mock.Mock()
        process.communicate.side_effect = subprocess.TimeoutExpired("fake", 1)
        with patch.object(self.wc.subprocess, "Popen", return_value=process), \
                patch.object(aiq, "kill_tree", side_effect=aiq.Usage("stop unknown")), \
                patch.object(aiq, "find_engines", return_value={"claude": "fake", "codex": "fake"}):
            result = self.wc.cli_status("claude", aiq, self.root)
        self.assertFalse(result["ready"])
        self.assertIn("停止未確認", result["error"])


if __name__ == "__main__":
    unittest.main()
