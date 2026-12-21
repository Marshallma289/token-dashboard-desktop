import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import DashboardDB
from desktop import DesktopBridge, DesktopRuntime, _configured_skills_data_dir
from skills_core import SkillLibrary, link_directory, linked
from skills_service import SkillsService
from skills_shared import SharedLibrary


class SkillsRelocateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.fake_home = self.root / "home"
        self.fake_home.mkdir()
        self.enterContext(patch.object(Path, "home", return_value=self.fake_home))
        self.enterContext(
            patch.dict(
                os.environ,
                CODEX_HOME=str(self.root / "codex"),
                HERMES_HOME=str(self.root / "hermes"),
                ANTIGRAVITY_SKILLS_HOME=str(self.root / "agy"),
                CLAUDE_CONFIG_DIR=str(self.root / "claude"),
                XDG_CONFIG_HOME=str(self.root / "config"),
            )
        )
        self.old_data = self.root / "old-data"
        self.old_data.mkdir()
        self.new_data = self.root / "new-data"
        self.new_data.mkdir()

        # Bootstrap files in old_data must NOT be deleted during relocation.
        (self.old_data / "preferences.json").write_text('{"theme":"dark"}', encoding="utf-8")
        (self.old_data / "skills-endpoint.json").write_text('{"port":12345}', encoding="utf-8")

        # Existing unrelated usage.sqlite3 in new_data must be allowed and preserved.
        self.usage_db = self.new_data / "usage.sqlite3"
        conn = sqlite3.connect(str(self.usage_db))
        try:
            conn.execute("CREATE TABLE keep_me (v TEXT)")
            conn.execute("INSERT INTO keep_me VALUES ('ok')")
            conn.commit()
        finally:
            conn.close()

        # Populate shared library with a skill deployed via link (codex) and copy (antigravity).
        self.src_skill = self.root / "src" / "alpha"
        self.src_skill.mkdir(parents=True)
        (self.src_skill / "SKILL.md").write_text("---\nname: alpha\ndescription: test\n---\nbody\n", encoding="utf-8")
        shared = SharedLibrary(self.old_data)
        shared.import_path(self.src_skill)
        row = shared.state()["skills"][0]
        res = shared.action(
            "distribute",
            {"changes": [{"id": row["id"], "revision": row["revision"], "targets": {"codex": "link", "antigravity": "copy"}}], "confirm": True},
        )
        self.assertTrue(res["ok"], res)

        # Populate legacy codex library with a copy skill and a link skill.
        self.legacy_src = self.root / "src" / "beta"
        self.legacy_src.mkdir(parents=True)
        (self.legacy_src / "SKILL.md").write_text("---\nname: beta\ndescription: legacy\n---\nbody\n", encoding="utf-8")
        codex_lib = SkillLibrary(self.old_data, "codex")
        codex_lib.import_path(self.legacy_src)
        install_res = codex_lib.action("install", {"id": "beta", "mode": "link"})
        self.assertTrue(install_res["ok"], install_res)

        # Populate auxiliary storage entries.
        (self.old_data / "skills-backup" / "shared").mkdir(parents=True)
        (self.old_data / "skills-backup" / "shared" / "dummy.txt").write_text("backup", encoding="utf-8")
        (self.old_data / "skills-autosync").mkdir(parents=True)
        (self.old_data / "skills-autosync" / "state.json").write_text("{}", encoding="utf-8")
        (self.old_data / "skill_data" / "activity").mkdir(parents=True)
        (self.old_data / "skill_data" / "activity" / "shared.jsonl").write_text("", encoding="utf-8")
        tconn = sqlite3.connect(str(self.old_data / "skill-translations.sqlite3"))
        try:
            tconn.execute("CREATE TABLE translation (digest TEXT UNIQUE, text TEXT NOT NULL)")
            tconn.execute("INSERT INTO translation VALUES ('abc', '测试')")
            tconn.commit()
        finally:
            tconn.close()

    def test_relocate_moves_all_managed_entries_and_relinks_cleanly(self):
        service = SkillsService(self.old_data)
        before = service.storage_settings()
        self.assertEqual(before["shared_skill_count"], 1)
        self.assertEqual(before["linked_deployments"], 2)
        self.assertGreater(before["storage_bytes"], 0)

        persisted = []
        result = service.relocate(self.new_data, persist=lambda path: persisted.append(path), remove_old=True)
        self.assertTrue(result["ok"])
        self.assertEqual(persisted, [str(self.new_data)])
        self.assertEqual(result["relinked"], 2)
        self.assertEqual(result["skipped_links"], [])
        self.assertTrue(result["old_removed"])
        self.assertEqual(result["cleanup_warning"], "")
        self.assertEqual(service.data_dir, self.new_data)

        # Verify unrelated usage.sqlite3 is untouched.
        conn = sqlite3.connect(str(self.usage_db))
        try:
            self.assertEqual(conn.execute("SELECT v FROM keep_me").fetchone(), ("ok",))
        finally:
            conn.close()

        # Verify bootstrap files in old_data preserved while managed entries removed.
        self.assertTrue((self.old_data / "preferences.json").is_file())
        self.assertTrue((self.old_data / "skills-endpoint.json").is_file())
        for name in ("skills-library", "skills-backup", "skills-autosync", "skill_data", "skill-translations.sqlite3"):
            self.assertFalse((self.old_data / name).exists(), f"should be removed: {name}")
            self.assertTrue((self.new_data / name).exists(), f"should exist in new_data: {name}")

        # Verify shared library state shows no modifications and codex link points to new_data.
        shared_state = SharedLibrary(self.new_data).state()
        alpha = next(item for item in shared_state["skills"] if item["id"] == "alpha")
        self.assertFalse(alpha["modified"])
        self.assertEqual(alpha["targets"]["codex"]["status"], "link")
        self.assertEqual(alpha["targets"]["antigravity"]["status"], "copy")
        codex_alpha = self.root / "codex" / "skills" / "alpha"
        self.assertTrue(linked(codex_alpha.lstat()))
        target = os.readlink(codex_alpha)
        if os.name == "nt":
            target = target.removeprefix("\\\\?\\")
        self.assertEqual(Path(target).resolve(), (self.new_data / "skills-library" / "shared" / "files" / "alpha").resolve())

        # Verify legacy codex link also re-pointed and clean.
        codex_state = SkillLibrary(self.new_data, "codex").state()
        beta = next(item for item in codex_state["skills"] if item["id"] == "beta")
        self.assertTrue(beta["installed"])
        self.assertFalse(beta["modified"])
        self.assertEqual(beta["mode"], "link")

        # Verify translations DB survived intact.
        tconn = sqlite3.connect(str(self.new_data / "skill-translations.sqlite3"))
        try:
            self.assertEqual(tconn.execute("SELECT text FROM translation WHERE digest='abc'").fetchone(), ("测试",))
        finally:
            tconn.close()

    def test_relocate_rejects_invalid_targets(self):
        service = SkillsService(self.old_data)

        # Overlapping subdirectory inside old_data
        nested = self.old_data / "nested"
        nested.mkdir()
        with self.assertRaises(ValueError):
            service.relocate(nested)

        # Destination containing existing skills-library
        occupied = self.root / "occupied"
        (occupied / "skills-library").mkdir(parents=True)
        with self.assertRaises(ValueError):
            service.relocate(occupied)

        # Symlink / junction destination
        real_dst = self.root / "real-dst"
        real_dst.mkdir()
        link_dst = self.root / "link-dst"
        link_directory(real_dst, link_dst)
        try:
            with self.assertRaises(ValueError):
                service.relocate(link_dst)
        finally:
            if os.name == "nt":
                link_dst.rmdir()
            else:
                link_dst.unlink()

        # Interrupted pending.jsonl transaction
        marker = self.old_data / "skills-library" / "shared" / "pending.jsonl"
        marker.write_text("{}\n", encoding="utf-8")
        try:
            with self.assertRaises(ValueError):
                service.relocate(self.new_data)
        finally:
            marker.unlink()

    def test_relocate_rolls_back_on_persist_failure(self):
        service = SkillsService(self.old_data)
        codex_alpha = self.root / "codex" / "skills" / "alpha"
        original_target = os.readlink(codex_alpha)

        def fail_persist(_path):
            raise RuntimeError("disk full")

        with self.assertRaisesRegex(RuntimeError, "disk full"):
            service.relocate(self.new_data, persist=fail_persist, remove_old=True)

        self.assertEqual(service.data_dir, self.old_data)
        self.assertEqual(os.readlink(codex_alpha), original_target)
        self.assertTrue((self.old_data / "skills-library").is_dir())
        for name in ("skills-library", "skills-backup", "skills-autosync", "skill_data", "skill-translations.sqlite3"):
            self.assertFalse((self.new_data / name).exists(), f"rolled-back entry remained: {name}")
        self.assertTrue(self.usage_db.is_file())

    def test_desktop_bridge_and_startup_configuration(self):
        logs = self.root / "logs"
        logs.mkdir()
        db = DashboardDB(self.root / "dash.sqlite3", roots=[logs])
        custom_skills = self.root / "custom-skills-home"
        custom_skills.mkdir()

        with patch("desktop.local_data_dir", return_value=self.old_data):
            self.assertEqual(_configured_skills_data_dir(), self.old_data)

            runtime = DesktopRuntime(db, interval=60)
            bridge = DesktopBridge(runtime)
            try:
                settings_resp = bridge.get_data_settings()
                self.assertTrue(settings_resp["ok"])
                self.assertEqual(settings_resp["skills"]["directory"], str(self.old_data))
                self.assertEqual(settings_resp["skills"]["shared_skill_count"], 1)

                # Reject application installation directory
                with patch("desktop.application_dir", return_value=self.root / "app"):
                    (self.root / "app").mkdir(exist_ok=True)
                    bad_resp = bridge.set_skills_storage_directory(str(self.root / "app" / "sub"))
                    self.assertFalse(bad_resp["ok"])

                # Valid relocation via bridge
                move_resp = bridge.set_skills_storage_directory(str(custom_skills), remove_old=True)
                self.assertTrue(move_resp["ok"], move_resp)
                self.assertEqual(runtime.server.skills_service.data_dir, custom_skills)
                prefs = json.loads((self.old_data / "preferences.json").read_text(encoding="utf-8"))
                self.assertEqual(prefs["skills_data_dir"], str(custom_skills))
                self.assertEqual(_configured_skills_data_dir(), custom_skills)
            finally:
                runtime.stop()
                db.close()

            # Missing configured skills directory must fail cleanly on startup.
            missing_dir = self.root / "disconnected-drive"
            (self.old_data / "preferences.json").write_text(
                json.dumps({"skills_data_dir": str(missing_dir)}), encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "技能库目录暂时不可用"):
                _configured_skills_data_dir()


if __name__ == "__main__":
    unittest.main()
