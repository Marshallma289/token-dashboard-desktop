import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import publish_update
import skills_github as github
import skills_service
import skills_sources as sources
from skills_shared import SharedLibrary


class _FakeResponse(io.BytesIO):
    def __init__(self, status: int, data: bytes = b"", **headers):
        super().__init__(data)
        self.status = status
        self.headers = headers

    def getcode(self) -> int:
        return self.status


class GitHubOAuthAndQuotaTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data_dir = self.root / "data"
        self.data_dir.mkdir()
        self.enterContext(patch.object(skills_service, "local_data_dir", return_value=self.data_dir))
        github.clear_oauth_cache()
        sources._clear_caches()
        self.addCleanup(github.clear_oauth_cache)
        self.addCleanup(sources._clear_caches)

    def test_token_storage_roundtrip_and_no_plaintext_on_windows(self):
        token = "gho_test_secret_token_value_123456"
        github._save_oauth_record("octocat", token)
        oauth_file = self.data_dir / github._OAUTH_FILE
        self.assertTrue(oauth_file.is_file())
        raw_text = oauth_file.read_text(encoding="utf-8")
        if sys.platform == "win32":
            self.assertNotIn(token, raw_text)
            self.assertEqual(json.loads(raw_text)["scheme"], "dpapi")
        # Clear memory cache and verify reload from disk
        github.clear_oauth_cache()
        self.assertEqual(github.get_api_token(), token)
        status = github.oauth_status({})
        self.assertTrue(status["authenticated"])
        self.assertEqual(status["login"], "octocat")
        self.assertNotIn(token, json.dumps(status))
        github.oauth_logout()
        self.assertFalse(oauth_file.exists())
        self.assertIsNone(github.get_api_token())

    def test_device_flow_lifecycle_via_skills_service(self):
        service = skills_service.SkillsService(self.data_dir)
        responses = [
            # start
            (200, {"device_code": "dev-123", "user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device", "expires_in": 900, "interval": 1}, {}),
            # poll -> pending
            (200, {"error": "authorization_pending"}, {}),
            # poll -> slow_down
            (200, {"error": "slow_down", "interval": 10}, {}),
            # poll -> authorized token
            (200, {"access_token": "gho_device_flow_token"}, {}),
            # GET /user
            (200, {"login": "Marshallma289"}, {"X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "4999", "X-RateLimit-Reset": "1800000000"}),
            # GET /rate_limit (refresh)
            (200, {"resources": {"core": {"limit": 5000, "remaining": 4998, "reset": 1800000000}}}, {}),
        ]
        with patch.object(github, "_oauth_http", side_effect=responses):
            started = service.dispatch({"agent": "shared", "op": "github_auth_start", "payload": {}})
            self.assertTrue(started["ok"])
            self.assertEqual(started["user_code"], "ABCD-1234")
            self.assertNotIn("device_code", started)
            flow_id = started["flow_id"]

            # Allow immediate polling in test
            github._oauth_flows[flow_id]["next_poll_at"] = 0
            p1 = service.dispatch({"agent": "shared", "op": "github_auth_poll", "payload": {"flow_id": flow_id}})
            self.assertEqual(p1["status"], "pending")

            github._oauth_flows[flow_id]["next_poll_at"] = 0
            p2 = service.dispatch({"agent": "shared", "op": "github_auth_poll", "payload": {"flow_id": flow_id}})
            self.assertEqual(p2["status"], "slow_down")
            self.assertGreaterEqual(p2["interval"], 10)

            github._oauth_flows[flow_id]["next_poll_at"] = 0
            p3 = service.dispatch({"agent": "shared", "op": "github_auth_poll", "payload": {"flow_id": flow_id}})
            self.assertEqual(p3["status"], "authorized")
            self.assertEqual(p3["login"], "Marshallma289")
            self.assertEqual(p3["rate_limit"]["limit"], 5000)

            st = service.dispatch({"agent": "shared", "op": "github_auth_status", "payload": {"refresh": True}})
            self.assertTrue(st["authenticated"])
            self.assertEqual(st["login"], "Marshallma289")
            self.assertEqual(st["rate_limit"]["remaining"], 4998)

            lo = service.dispatch({"agent": "shared", "op": "github_auth_logout", "payload": {}})
            self.assertFalse(lo["authenticated"])

        # Denied & expired flows
        with patch.object(github, "_oauth_http", side_effect=[
            (200, {"device_code": "d2", "user_code": "WXYZ-5678", "verification_uri": "https://github.com/login/device", "expires_in": 900, "interval": 1}, {}),
            (200, {"error": "access_denied"}, {}),
        ]):
            s2 = service.dispatch({"agent": "shared", "op": "github_auth_start", "payload": {}})
            github._oauth_flows[s2["flow_id"]]["next_poll_at"] = 0
            denied = service.dispatch({"agent": "shared", "op": "github_auth_poll", "payload": {"flow_id": s2["flow_id"]}})
            self.assertEqual(denied["status"], "denied")

        expired = service.dispatch({"agent": "shared", "op": "github_auth_poll", "payload": {"flow_id": "missing"}})
        self.assertEqual(expired["status"], "expired")

    def test_auth_header_strictly_scoped_and_etag_304_cached(self):
        token = "gho_scoped_token_xyz"
        github._save_oauth_record("octocat", token)
        seen_headers = []

        def fake_open(req, timeout=8):
            seen_headers.append((req.full_url, dict(req.header_items())))
            if req.full_url.startswith("https://api.github.com/"):
                if req.get_header("If-none-match") == '"etag-1"':
                    return _FakeResponse(304, b"", **{"X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "4997"})
                return _FakeResponse(
                    200,
                    b'[{"sha":"' + b"a" * 40 + b'"}]',
                    ETag='"etag-1"',
                    **{"X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "4997"},
                )
            return _FakeResponse(200, b"ok")

        with patch.object(sources, "build_opener") as build:
            build.return_value.open.side_effect = fake_open
            url = "https://api.github.com/repos/owner/repo/commits?per_page=1"
            first = sources._fetch_network(url, 65536)
            second = sources._fetch_network(url, 65536)
            self.assertEqual(first, second)
            self.assertEqual(seen_headers[0][1].get("Authorization"), f"Bearer {token}")
            self.assertEqual(seen_headers[1][1].get("If-none-match"), '"etag-1"')
            self.assertEqual(github._oauth_rate_limit["remaining"], 4997)

            # Non-api.github.com hosts must NEVER receive Authorization header
            sources._fetch_network("https://skills.sh/", 65536)
            sources._fetch_network("https://codeload.github.com/owner/repo/zip/" + "a" * 40, 65536, io.BytesIO())
            for req_url, hdrs in seen_headers[2:]:
                self.assertNotIn("Authorization", hdrs, f"token leaked to {req_url}")

    def test_http_401_invalidates_token_and_retries_anonymously(self):
        token = "gho_expired_token"
        github._save_oauth_record("octocat", token)
        calls = []

        def fake_open(req, timeout=8):
            auth = req.get_header("Authorization")
            calls.append(auth)
            if auth:
                return _FakeResponse(401, b'{"message":"Bad credentials"}')
            return _FakeResponse(200, b'[{"sha":"' + b"b" * 40 + b'"}]')

        with patch.object(sources, "build_opener") as build:
            build.return_value.open.side_effect = fake_open
            body = sources._fetch_network("https://api.github.com/repos/owner/repo/commits?per_page=1", 65536)
            self.assertIn(b"b" * 40, body)
            self.assertEqual(calls, [f"Bearer {token}", None])
            self.assertIsNone(github.get_api_token())

    def test_check_updates_skips_zip_when_commit_unchanged(self):
        rev = "c" * 40
        skill_dir = self.root / "src" / "demo"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: demo\ndescription: hi\n---\nbody\n", encoding="utf-8")
        normalized = {}
        manifest = sources._manifest(skill_dir, normalized=normalized)
        src_meta = {
            "kind": "github",
            "url": "https://github.com/owner/repo",
            "ref": "main",
            "subdir": "demo",
            "revision": rev,
            "digest": sources._digest(manifest),
            "content_digest": sources._digest(normalized),
        }
        lib = SharedLibrary(self.data_dir)
        lib.import_path(skill_dir, source=src_meta)

        with patch.object(sources, "_github_head", return_value=rev) as head_mock, patch.object(
            sources, "_checkout", side_effect=AssertionError("should not download ZIP when SHA matches")
        ):
            res = sources.handle(lib, "check_updates", {})
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["updates"]), 1)
            self.assertEqual(res["updates"][0]["status"], "unchanged")
            self.assertFalse(res["updates"][0]["local_modified"])
            self.assertEqual(res["updates"][0]["revision"], rev)
            head_mock.assert_called_once()

        # Modify local file -> still skips ZIP download, reports local_modified=True
        local_skill = lib.skill_path("demo") / "SKILL.md"
        local_skill.write_text("---\nname: demo\ndescription: edited\n---\nchanged\n", encoding="utf-8")
        with patch.object(sources, "_github_head", return_value=rev), patch.object(
            sources, "_checkout", side_effect=AssertionError("should not download ZIP when SHA matches")
        ):
            res = sources.handle(lib, "check_updates", {})
            self.assertEqual(res["updates"][0]["status"], "unchanged")
            self.assertTrue(res["updates"][0]["local_modified"])

    def test_release_notes_extracts_1_11_0(self):
        notes = publish_update.release_notes("1.11.0")
        self.assertIn("技能库自定义保存位置", notes)
        self.assertIn("GitHub 账号绑定", notes)
        self.assertIn("ETag", notes)


if __name__ == "__main__":
    unittest.main()
