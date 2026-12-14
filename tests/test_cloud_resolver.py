import importlib.util
import io
import json
import tempfile
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock, patch
from pathlib import Path


ROOT = Path(__file__).parents[1]
APP_PATH = ROOT / "src" / "ToolboxAdminApi-oneclick" / "app.py"
SPEC = importlib.util.spec_from_file_location("toolbox_cloud_resolver_app", APP_PATH)
APP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(APP)
RESOLVER_SPEC = importlib.util.spec_from_file_location("toolbox_cloud_resolver_module", APP_PATH.parent / "cloud_resolver.py")
RESOLVER = importlib.util.module_from_spec(RESOLVER_SPEC)
RESOLVER_SPEC.loader.exec_module(RESOLVER)
APP.cloud_resolver = RESOLVER


class FakeHandler:
    def __init__(self, body=None):
        self.body = body or {}
        self.responses = []
        self.client_address = ("127.0.0.1", 12345)
        self.headers = {}

    def read_body(self):
        return self.body

    def base_url(self):
        return "http://127.0.0.1:5088"

    def send_json(self, value, status=200):
        self.responses.append((status, value))
        return value


class InlineExecutor:
    def submit(self, function, *args):
        return function(*args)


class CloudResolverTests(unittest.TestCase):
    def test_order_dates_parse_without_native_fromisoformat(self):
        class LegacyDateTime:
            now = staticmethod(datetime.now)
            strptime = staticmethod(datetime.strptime)

        original_app_datetime = APP.datetime
        original_resolver_datetime = RESOLVER.datetime
        APP.datetime = LegacyDateTime
        RESOLVER.datetime = LegacyDateTime
        try:
            order = APP.public_order({
                "id": "order_legacy_time", "userId": "user_1", "status": "pending",
                "action": "cloud_resolver_plan_purchase",
                "createdAt": "2026-10-22T10:00:00+00:00",
            })
            expiry = RESOLVER._parse_time("2026-10-22T10:30:00+00:00")
            self.assertTrue(order["pendingExpiresAt"].startswith("2026-10-22T10:30:00"))
            self.assertEqual(expiry.tzinfo, timezone.utc)
        finally:
            APP.datetime = original_app_datetime
            RESOLVER.datetime = original_resolver_datetime

    def test_public_order_calculates_remaining_time_from_saved_deadline(self):
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=20)
        order = APP.public_order({
            "id": "order_active_time", "userId": "alice", "status": "pending",
            "action": "cloud_resolver_plan_purchase", "createdAt": datetime.now(timezone.utc).isoformat(),
            "pendingExpiresAt": expires_at.isoformat(),
        })
        self.assertGreater(order["remainingSeconds"], 1100)
        self.assertLessEqual(order["remainingSeconds"], 1200)
        self.assertFalse(order["isExpired"])
        self.assertEqual(order["status"], "pending")

    def test_public_order_includes_expiry_for_agent_code_generation(self):
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=20)
        order = APP.public_order({
            "id": "order_agent_codes", "userId": "agent", "status": "pending",
            "action": "cloud_resolver_code_generate", "createdAt": datetime.now(timezone.utc).isoformat(),
            "pendingExpiresAt": expires_at.isoformat(),
        })
        self.assertGreater(order["remainingSeconds"], 1100)
        self.assertFalse(order["isExpired"])

    def test_cloud_order_expiry_uses_system_management_setting(self):
        created_at = datetime.now(timezone.utc)
        with patch.object(APP, "read_system_settings", return_value={"cloudResolverOrderExpiryMinutes": 45}):
            expiry = RESOLVER._order_expiry(APP, {"createdAt": created_at.isoformat()})
        self.assertEqual(int((expiry - created_at).total_seconds()), 45 * 60)

    def test_backend_reports_missing_resolver_module_instead_of_unknown_route(self):
        source = APP_PATH.read_text(encoding="utf-8")
        self.assertIn('cloud_resolver_path and not cloud_resolver', source)
        self.assertIn('服务端网盘解析模块未部署或加载失败', source)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_parse_executor = RESOLVER.PARSE_EXECUTOR
        self.original_system_path = APP.SYSTEM_PATH
        self.original_orders_path = APP.ORDERS_PATH
        self.original_diagnostic_log_path = APP.CLOUD_RESOLVER_DIAGNOSTIC_LOG_PATH
        RESOLVER.PARSE_EXECUTOR = InlineExecutor()
        RESOLVER.ACTIVE_PARSE_TASKS.clear()
        data = Path(self.temp.name)
        APP.DATA = data
        APP.SYSTEM_PATH = data / "system.json"
        APP.ORDERS_PATH = data / "orders.json"
        APP.CLOUD_RESOLVER_DIAGNOSTIC_LOG_PATH = data / "cloud-resolver-diagnostics.jsonl"
        APP.USERS_PATH = data / "users.json"
        APP.USER_TEMPLATE_PATH = data / "user-template.json"
        APP.USER_DATA = data / "users"
        APP.CLOUD_RESOLVER_PATH = data / "cloud-resolver.json"
        APP.AUDIT_LOG_PATH = data / "audit.jsonl"
        APP.SESSIONS.clear()
        APP.CLOUD_RESOLVER_MOCK_ENABLED = True
        users = {
            "users": [
                {"id": "admin", "username": "admin", "role": "super", "active": True},
                {"id": "alice", "username": "alice", "role": "user", "active": True},
                {"id": "bob", "username": "bob", "role": "user", "active": True},
                {"id": "agent", "username": "agent", "role": "agent", "active": True},
            ],
            "inviteCodes": [],
            "settings": {},
        }
        APP.write_json(APP.USERS_PATH, users)
        self.qaiu_key = "test-qaiu-api-key"
        resolver_store = RESOLVER.defaults()
        resolver_store["qaiuApiKeyEncrypted"] = RESOLVER._protect(APP, self.qaiu_key)
        RESOLVER._save(APP, resolver_store)

    def tearDown(self):
        RESOLVER.PARSE_EXECUTOR = self.original_parse_executor
        APP.SYSTEM_PATH = self.original_system_path
        APP.ORDERS_PATH = self.original_orders_path
        APP.CLOUD_RESOLVER_DIAGNOSTIC_LOG_PATH = self.original_diagnostic_log_path
        APP.CLOUD_RESOLVER_MOCK_ENABLED = False
        self.temp.cleanup()

    def auth(self, user_id):
        return {"user": next(x for x in APP.read_users()["users"] if x["id"] == user_id)}

    def call(self, user_id, path, method, body=None):
        handler = FakeHandler(body)
        result = RESOLVER.route(handler, APP, path, method, self.auth(user_id))
        return handler.responses[-1] if handler.responses else (200, result)

    def grant(self, user_id, providers=None):
        status, payload = self.call("admin", f"/api/admin/cloud-resolver/users/{user_id}/grant", "POST", {
            "durationDays": 30, "parseQuota": 5, "dailyParseLimit": 5,
            "allowedProviders": providers or ["mock"],
        })
        self.assertEqual(status, 201)
        return payload

    def parse(self, user_id, name="tool.exe", access_code="secret"):
        status, payload = self.call("alice", "/api/cloud-resolver/parse", "POST", {
            "url": "mock://fixture/share-1", "provider": "mock", "accessCode": access_code,
            "mockFiles": [{"name": name, "path": "/" + name, "size": 12}],
        })
        self.assertEqual(status, 201)
        return payload["tasks"][0]

    def test_entitlement_and_mock_parse_are_owner_scoped_and_redacted(self):
        self.grant("alice")
        task = self.parse("alice")
        self.assertEqual(task["status"], "parsed")
        self.assertNotIn("accessCode", json.dumps(task))
        status, tasks = self.call("alice", "/api/cloud-resolver/parse-tasks", "GET")
        self.assertEqual(status, 200)
        self.assertEqual(len(tasks["tasks"]), 1)
        with self.assertRaises(PermissionError):
            self.call("bob", f"/api/cloud-resolver/parse-tasks/{task['id']}", "GET")

    def test_agent_member_selector_uses_authoritative_direct_members(self):
        users = APP.read_users()
        users["users"].extend([
            {"id": "direct", "username": "direct", "role": "user", "active": True, "parentAgentId": "agent"},
            {"id": "disabled", "username": "disabled", "role": "user", "active": False, "parentAgentId": "agent"},
            {"id": "other", "username": "other", "role": "user", "active": True, "parentAgentId": "other-agent"},
            {"id": "child-agent", "username": "child-agent", "role": "agent", "active": True, "parentAgentId": "agent"},
        ])
        APP.write_users(users)
        status, payload = self.call("agent", "/api/agent/cloud-resolver/members", "GET")
        self.assertEqual(status, 200)
        self.assertEqual([row["id"] for row in payload["members"]], ["direct"])

    def test_button_download_allows_legacy_provider_entitlement_through_qaiu(self):
        self.grant("alice", providers=["123pan"])
        button = APP.new_button({"name": "resolver button", "action": "download", "target": "https://example.test/file"})
        button["action"] = "cloud_resolve_download"
        button["cloudResolverLines"] = [{
            "shareUrl": "https://1831129056.share.123pan.cn/s/demo",
            "provider": "qaiu", "accessCodeEncrypted": "", "sort": 0, "enabled": True,
        }]
        APP.write_config({
            "pages": {"p1": {"title": "page", "sections": [{"title": "downloads", "buttons": [button]}]}},
            "toolbox_tabs": [],
        }, "alice")
        with patch.object(RESOLVER, "_provider_parse_configured", return_value=[{
            "id": "file-1", "name": "demo.exe", "size": 12,
            "downloadUrl": "https://download.example/demo.exe",
            "downloadHeaders": {"Referer": "https://share.example/", "X-Download-Token": "fixture"},
        }]) as parse_mock:
            status, payload = self.call("alice", "/api/cloud-resolver/button-download", "POST", {
                "buttonId": button["id"],
            })
        self.assertEqual(status, 200)
        self.assertEqual(payload["files"][0]["name"], "demo.exe")
        self.assertEqual(payload["files"][0]["url"], "https://download.example/demo.exe")
        self.assertEqual(payload["files"][0]["headers"], {"Referer": "https://share.example/", "X-Download-Token": "fixture"})
        self.assertNotIn("backup_url", payload["files"][0])
        self.assertNotIn("download-file", payload["files"][0]["url"])
        self.assertEqual(parse_mock.call_args.args[0], "qaiu")
        self.assertEqual(parse_mock.call_args.args[3], self.qaiu_key)

    def test_button_download_without_entitlement_does_not_call_provider(self):
        button = APP.new_button({"name": "unentitled", "action": "download", "target": "https://example.test/file"})
        button["action"] = "cloud_resolve_download"
        button["cloudResolverLines"] = [{
            "shareUrl": "https://1831129056.share.123pan.cn/s/demo",
            "provider": "qaiu", "sort": 0, "enabled": True,
        }]
        APP.write_config({
            "pages": {"p1": {"title": "page", "sections": [{"title": "downloads", "buttons": [button]}]}},
            "toolbox_tabs": [],
        }, "bob")
        with patch.object(RESOLVER, "_provider_parse_configured") as parse_mock:
            with self.assertRaises(PermissionError):
                self.call("bob", "/api/cloud-resolver/button-download", "POST", {"buttonId": button["id"]})
        parse_mock.assert_not_called()
    def test_cloud_resolver_diagnostics_default_off_and_redact_credentials(self):
        self.assertFalse(APP.cloud_resolver_diagnostic_enabled())
        self.assertFalse(APP.cloud_resolver_diagnostic_log("must_not_write", {"value": "ignored"}))
        self.assertFalse(APP.CLOUD_RESOLVER_DIAGNOSTIC_LOG_PATH.exists())

        APP.write_system_settings({"cloudResolverDiagnosticsEnabled": True})
        self.assertTrue(APP.cloud_resolver_diagnostic_log("redaction_test", {
            "accessCode": "share-secret-123", "apiKey": "upstream-api-secret", "cookie": "session-cookie-secret",
            "downloadUrl": "https://download.example/file.exe?token=signed-download-secret",
            "shareUrl": "https://share.example/s/private-share-id?code=share-secret-123",
            "message": "request failed with upstream-api-secret and share-secret-123; link https://cdn.example/private/path?authToken=embedded-secret",
            "nested": {"resource": "https://cdn.example/another/private/path?session_id=session-secret"},
        }, redact_values=["share-secret-123", "upstream-api-secret"]))
        content = APP.CLOUD_RESOLVER_DIAGNOSTIC_LOG_PATH.read_text(encoding="utf-8")
        for secret in ("share-secret-123", "upstream-api-secret", "session-cookie-secret", "signed-download-secret",
                       "private-share-id", "embedded-secret", "another/private/path", "session-secret"):
            self.assertNotIn(secret, content)
        self.assertIn("request failed", content)
        self.assertIn("download.example", content)
        safe_url = APP._cloud_diagnostic_safe_url(
            "https://resolver.example/api?offset=1&limit=110&accessCode=share-secret-123&k=signature-secret&t=token-secret",
            hide_path=True,
        )
        self.assertIn("offset=1", safe_url)
        self.assertIn("limit=110", safe_url)
        self.assertNotIn("signature-secret", safe_url)
        self.assertNotIn("token-secret", safe_url)

    def test_upstream_request_and_full_response_are_diagnostic_events(self):
        APP.write_system_settings({"cloudResolverDiagnosticsEnabled": True})
        RESOLVER._set_diagnostic_context(APP, taskId="task-diagnostic", provider="tianyi")
        body = {
            "code": 200, "success": True,
            "data": {
                "fileInfo": {"fileName": "demo.zip", "size": 12},
                "downloadUrl": "https://download.example/demo.zip?token=signed-download-secret",
                "cookie": "response-cookie-secret",
            },
        }
        response = MagicMock()
        response.status = 200
        response.getcode.return_value = 200
        response.read.return_value = json.dumps(body).encode("utf-8")
        response.headers = {"Content-Type": "application/json", "Set-Cookie": "response-cookie-secret"}
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        with patch.object(RESOLVER, "_qaiu_urlopen", return_value=response):
            payload = RESOLVER._qaiu_request("/v2/getFileList", {
                "url": "https://cloud.189.cn/t/private-share-id", "pwd": "share-access-secret",
            }, api_key="upstream-api-secret", api_base="https://resolver.example")
        self.assertEqual(payload["data"]["fileInfo"]["fileName"], "demo.zip")
        content = APP.CLOUD_RESOLVER_DIAGNOSTIC_LOG_PATH.read_text(encoding="utf-8")
        rows = [json.loads(line) for line in content.splitlines()]
        self.assertEqual([row["event"] for row in rows], ["upstream_request_started", "upstream_response_received"])
        self.assertEqual(rows[-1]["details"]["httpStatus"], 200)
        self.assertEqual(rows[0]["details"]["endpointPath"], "/v2/getFileList")
        self.assertEqual(rows[-1]["details"]["responseBody"]["data"]["fileInfo"]["fileName"], "demo.zip")
        for secret in ("upstream-api-secret", "share-access-secret", "response-cookie-secret", "signed-download-secret", "private-share-id"):
            self.assertNotIn(secret, content)

    def test_direct_provider_http_diagnostics_capture_request_and_response_safely(self):
        APP.write_system_settings({"cloudResolverDiagnosticsEnabled": True})
        RESOLVER._set_diagnostic_context(APP, taskId="task-direct", provider="tianyi")
        response_body = {"res_code": "0", "shareId": "private-share-id", "fileId": "private-file-id"}
        response = MagicMock()
        response.status = 200
        response.getcode.return_value = 200
        response.geturl.return_value = "https://cloud.189.cn/api/open/share/checkAccessCode.action"
        response.read.return_value = json.dumps(response_body).encode("utf-8")
        response.headers = {"Content-Type": "application/json", "Set-Cookie": "provider-session-secret"}
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        opener = Mock()
        opener.open.return_value = response

        payload = RESOLVER._tianyi_json(opener, "/open/share/checkAccessCode.action", {
            "shareCode": "private-share-code", "accessCode": "share-access-secret",
        })
        self.assertEqual(payload["res_code"], "0")
        content = APP.CLOUD_RESOLVER_DIAGNOSTIC_LOG_PATH.read_text(encoding="utf-8")
        rows = [json.loads(line) for line in content.splitlines()]
        self.assertEqual([row["event"] for row in rows], [
            "provider_http_request_started", "provider_http_response_received",
        ])
        self.assertEqual(rows[0]["details"]["endpointPath"], "/open/share/checkAccessCode.action")
        self.assertEqual(rows[1]["details"]["httpStatus"], 200)
        self.assertEqual(rows[1]["details"]["responseBody"]["res_code"], "0")
        for secret in ("private-share-code", "share-access-secret", "private-share-id", "private-file-id", "provider-session-secret"):
            self.assertNotIn(secret, content)

    def test_direct_provider_connection_failure_is_diagnostic(self):
        APP.write_system_settings({"cloudResolverDiagnosticsEnabled": True})
        RESOLVER._set_diagnostic_context(APP, taskId="task-timeout", provider="tianyi")
        opener = Mock()
        opener.open.side_effect = urllib.error.URLError("connection timed out")
        with self.assertRaises(RESOLVER.ProviderError):
            RESOLVER._tianyi_json(opener, "/open/share/getShareInfoByCodeV2.action", {"shareCode": "private-share-code"})

        rows = [json.loads(line) for line in APP.CLOUD_RESOLVER_DIAGNOSTIC_LOG_PATH.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["event"] for row in rows], [
            "provider_http_request_started", "provider_http_request_failed",
        ])
        self.assertEqual(rows[-1]["details"]["errorType"], "URLError")
        self.assertIn("timed out", rows[-1]["details"]["error"])
        self.assertNotIn("private-share-code", json.dumps(rows, ensure_ascii=False))

    def test_cloud_diagnostic_endpoint_is_super_admin_only(self):
        handler = FakeHandler()
        result = APP.Handler.handle_super(handler, "/api/super/cloud-resolver-diagnostics", "GET", self.auth("agent"))
        self.assertEqual(handler.responses[-1][0], 403)
        self.assertEqual(result["error"], "只有总管理员可以查看网盘解析诊断日志。")
        handler = FakeHandler()
        APP.Handler.handle_super(handler, "/api/super/cloud-resolver-diagnostics/export", "GET", self.auth("agent"))
        self.assertEqual(handler.responses[-1][0], 403)

        APP.write_system_settings({"cloudResolverDiagnosticsEnabled": True})
        handler = FakeHandler()
        APP.Handler.handle_super(handler, "/api/super/cloud-resolver-diagnostics", "GET", self.auth("admin"))
        self.assertEqual(handler.responses[-1][0], 200)
        self.assertTrue(handler.responses[-1][1]["enabled"])

    def test_cloud_diagnostic_toggle_and_clear_require_super_admin_session(self):
        handler = FakeHandler({"enabled": True})
        APP.Handler.handle_super(handler, "/api/super/cloud-resolver-diagnostics", "PATCH", self.auth("admin"))
        self.assertEqual(handler.responses[-1], (200, {"enabled": True}))
        self.assertTrue(APP.cloud_resolver_diagnostic_enabled())

        APP.cloud_resolver_diagnostic_log("clear_without_password", {"result": "example"})
        handler = FakeHandler({})
        APP.Handler.handle_super(handler, "/api/super/cloud-resolver-diagnostics", "DELETE", self.auth("admin"))
        self.assertEqual(handler.responses[-1], (200, {"ok": True}))
        self.assertTrue(APP.CLOUD_RESOLVER_DIAGNOSTIC_LOG_PATH.exists())
        self.assertEqual(APP.CLOUD_RESOLVER_DIAGNOSTIC_LOG_PATH.read_text(encoding="utf-8"), "")

        APP.write_system_settings({"cloudResolverDiagnosticsEnabled": False})
        self.assertFalse(APP.cloud_resolver_diagnostic_enabled())

    def test_diagnostic_management_responses_are_not_written_back_into_log(self):
        APP.write_system_settings({"cloudResolverDiagnosticsEnabled": True})
        handler = object.__new__(APP.Handler)
        handler.route = "/api/super/cloud-resolver-diagnostics"
        handler.command = "GET"
        handler.wfile = io.BytesIO()
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        with patch.object(APP, "cloud_resolver_diagnostic_log") as log:
            handler.send_json({"content": "existing diagnostic events"})
        log.assert_not_called()

    def test_provider_recognition_and_tianyi_uses_aggregate_parser(self):
        self.assertEqual(RESOLVER._provider_for("https://cloud.189.cn/t/6VvEryMnyYZz")[0], "tianyi")
        self.assertEqual(RESOLVER._provider_for("https://www.lanzout.com/b00uzq6ra")[0], "lanzou")
        self.assertEqual(RESOLVER._provider_for("https://www.ilanzou.com/s/qCpyZNfbU")[0], "lanzou")
        self.assertTrue(RESOLVER._allowed_lanzou_host("https://www.ilanzou.com/s/qCpyZNfbU"))
        self.grant("alice", ["tianyi"])
        def qaiu_reply(path, params=None, api_key="", require_api_key=True):
            if path == "/json/parser":
                self.assertEqual(api_key, self.qaiu_key)
                return {"data": {"directLink": "https://download.example/demo.zip",
                                  "fileInfo": {"fileId": "f1", "fileName": "demo.zip", "size": 10}}}
            self.fail(f"Unexpected aggregate API path: {path}")

        with patch.object(RESOLVER, "_qaiu_request", side_effect=qaiu_reply) as parser:
            status, payload = self.call("alice", "/api/cloud-resolver/parse", "POST", {
                "url": "https://cloud.189.cn/t/6VvEryMnyYZz", "accessCode": "secret",
            })
        self.assertEqual(status, 201)
        self.assertEqual(payload["tasks"][0]["status"], "parsed", payload["tasks"][0])
        self.assertEqual(payload["tasks"][0]["files"][0]["resolvedUrl"], "https://download.example/demo.zip")
        saved_task = RESOLVER._load(APP)["tasks"][0]
        self.assertEqual(saved_task["files"][0]["downloadUrl"], "https://download.example/demo.zip")
        self.assertEqual(saved_task["files"][0]["resolverType"], "qaiu")
        self.assertEqual(parser.call_count, 1)
        self.assertEqual([call.args[0] for call in parser.call_args_list], ["/json/parser"])

    def test_parse_endpoint_returns_before_upstream_work_finishes(self):
        self.grant("alice", ["tianyi"])

        class DeferredExecutor:
            def __init__(self):
                self.jobs = []

            def submit(self, function, *args):
                self.jobs.append((function, args))

        executor = DeferredExecutor()
        RESOLVER.PARSE_EXECUTOR = executor
        files = [{"id": "f1", "name": "demo.zip", "path": "/demo.zip", "size": 10,
                  "type": "file", "downloadUrl": "https://download.example/demo.zip"}]
        with patch.object(RESOLVER, "_provider_parse", return_value=files) as parser:
            status, payload = self.call("alice", "/api/cloud-resolver/parse", "POST", {
                "url": "https://cloud.189.cn/t/6VvEryMnyYZz", "accessCode": "secret",
            })
            self.assertEqual(status, 201)
            task = payload["tasks"][0]
            self.assertEqual(task["status"], "processing")
            parser.assert_not_called()
            self.assertEqual(len(executor.jobs), 1)

            function, args = executor.jobs.pop()
            function(*args)
            parser.assert_called_once()

        status, payload = self.call("alice", f"/api/cloud-resolver/parse-tasks/{task['id']}", "GET")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "parsed")
        self.assertEqual(payload["files"][0]["resolvedUrl"], "https://download.example/demo.zip")

    def test_parse_task_list_resumes_orphaned_processing_jobs(self):
        self.grant("alice", ["tianyi"])

        class DeferredExecutor:
            def __init__(self):
                self.jobs = []

            def submit(self, function, *args):
                self.jobs.append((function, args))

        task = {"id": "orphaned-task", "ownerUserId": "alice", "provider": "tianyi",
                "shareUrl": "https://cloud.189.cn/t/6VvEryMnyYZz", "status": "processing", "files": []}
        store = RESOLVER._load(APP)
        store["tasks"].append(task)
        RESOLVER._save(APP, store)
        executor = DeferredExecutor()
        RESOLVER.PARSE_EXECUTOR = executor
        RESOLVER.ACTIVE_PARSE_TASKS.clear()

        status, payload = self.call("alice", "/api/cloud-resolver/parse-tasks", "GET")

        self.assertEqual(status, 200)
        self.assertEqual(payload["tasks"][0]["status"], "processing")
        self.assertEqual(len(executor.jobs), 1)
        self.assertIn(task["id"], RESOLVER.ACTIVE_PARSE_TASKS)

    def test_qaiu_xiaofeiji_parser_uses_code_query_as_password(self):
        calls = []

        def qaiu_reply(path, params=None, api_key="", require_api_key=True):
            calls.append((path, params or {}))
            if path == "/v2/linkInfo":
                return {"data": {"shareLinkInfo": {"panName": "小飞机网盘"}}}
            if path == "/json/parser":
                return {"data": {"directLink": "https://download.example/file.exe",
                                  "fileInfo": {"fileName": "file.exe", "size": 42}}}
            self.fail(f"Unexpected aggregate API path: {path}")

        with patch.object(RESOLVER, "_qaiu_folder_files", return_value=[]), \
                patch.object(RESOLVER, "_qaiu_request", side_effect=qaiu_reply):
            files = RESOLVER._qaiu_parse(
                "https://share.feijipan.com/s/GNwKM9Qs?code=abat",
                api_key=self.qaiu_key,
                provider="xiaofeiji",
            )
        self.assertEqual(files[0]["name"], "file.exe")
        self.assertEqual(calls[0][1]["pwd"], "abat")
        self.assertEqual(len(calls), 1)

    def test_xiaofeiji_failure_stays_explicit_without_browser_listing_fallback(self):
        with patch.object(RESOLVER, "_qaiu_parse", side_effect=RESOLVER.ProviderError("QAIU_PARSE_FAILED")), \
                patch.object(RESOLVER, "_feiji_parse") as official:
            with self.assertRaisesRegex(RESOLVER.ProviderError, "QAIU_PARSE_FAILED"):
                RESOLVER._provider_parse("xiaofeiji", "https://share.feijipan.com/s/demo", "", self.qaiu_key)
        official.assert_not_called()

    def test_xiaofeiji_metadata_without_direct_url_is_not_assignable(self):
        self.grant("alice", ["xiaofeiji"])
        with patch.object(RESOLVER, "_provider_parse", return_value=[{
            "id": "file-feiji", "name": "video.exe", "path": "/video.exe", "size": 10,
            "type": "file", "downloadUrl": "", "browserUrl": "https://share.feijipan.com/s/demo",
        }]):
            status, payload = self.call("alice", "/api/cloud-resolver/parse", "POST", {
                "url": "https://share.feijipan.com/s/demo", "provider": "xiaofeiji",
            })
        self.assertEqual(status, 201)
        task = payload["tasks"][0]
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["errorCode"], "DOWNLOAD_URL_UNAVAILABLE")
        body = {"taskId": task["id"], "fileIds": ["file-feiji"], "scopeType": "page", "scopeId": "p1", "sectionIndex": 0}
        status, result = self.call("alice", "/api/cloud-resolver/assign/preview", "POST", body)
        self.assertEqual(status, 409)
        self.assertEqual(result["error"], "DOWNLOAD_URL_UNAVAILABLE")

    def test_xiaofeiji_retry_keeps_task_failed_without_direct_url(self):
        self.grant("alice", ["xiaofeiji"])
        task = {"id": "feiji-retry", "ownerUserId": "alice", "provider": "xiaofeiji",
                "shareUrl": "https://share.feijipan.com/s/demo", "status": "failed", "files": []}
        store = RESOLVER._load(APP)
        store["tasks"].append(task)
        RESOLVER._save(APP, store)
        with patch.object(RESOLVER, "_provider_parse", return_value=[{"id": "f1", "type": "file", "downloadUrl": ""}]):
            status, result = self.call("alice", f"/api/cloud-resolver/parse-tasks/{task['id']}/retry", "POST")
        self.assertEqual(status, 200)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "DOWNLOAD_URL_UNAVAILABLE")

    def test_xiaofeiji_redirect_matches_share_page_download_mode(self):
        opener = Mock()
        response = Mock()
        response.headers.get.return_value = "application/octet-stream"
        response.geturl.return_value = "https://download.example/file.exe"
        opener.open.return_value = MagicMock()
        opener.open.return_value.__enter__.return_value = response
        result = RESOLVER._feiji_file_redirect(
            opener, "GNwKM9Qs", "45494044021", "https://share.feijipan.com/s/GNwKM9Qs",
        )
        self.assertEqual(result, "https://download.example/file.exe")
        request = opener.open.call_args.args[0]
        query = RESOLVER.urllib.parse.parse_qs(RESOLVER.urlparse(request.full_url).query)
        self.assertEqual(query["enable"], ["1"])
        self.assertEqual(query["shareId"], ["GNwKM9Qs"])

    def test_unsupported_share_uses_aggregate_error_without_legacy_fallback(self):
        self.grant("alice", ["xiaofeiji"])
        with patch.object(RESOLVER, "_qaiu_parse", side_effect=RESOLVER.ProviderError("QAIU_LINK_UNSUPPORTED")) as parser, \
             patch.object(RESOLVER, "_feiji_parse") as legacy_parser:
            status, payload = self.call("alice", "/api/cloud-resolver/parse", "POST", {
                "url": "https://share.feijipan.com/s/GNwKM9Qs",
            })
        self.assertEqual(status, 201)
        task = payload["tasks"][0]
        self.assertEqual(task["errorCode"], "QAIU_LINK_UNSUPPORTED")
        self.assertEqual(task["status"], "failed")
        parser.assert_called_once()
        legacy_parser.assert_not_called()

    def test_feiji_retry_reuses_encrypted_access_code(self):
        self.grant("alice", ["xiaofeiji"])
        store = RESOLVER._load(APP)
        store["tasks"].append({
            "id": "protected-retry", "ownerUserId": "alice", "provider": "xiaofeiji",
            "shareUrl": "https://share.feijipan.com/s/zowKQTyT", "status": "failed",
            "accessCodeEncrypted": RESOLVER._protect(APP, "a1vs"), "files": [],
        })
        RESOLVER._save(APP, store)
        with patch.object(RESOLVER, "_provider_parse", return_value=[{
            "id": "f1", "type": "file", "downloadUrl": "https://cdn.example/file.exe",
        }]) as parser:
            status, task = self.call("alice", "/api/cloud-resolver/parse-tasks/protected-retry/retry", "POST")
        self.assertEqual(status, 200)
        self.assertEqual(task["status"], "parsed")
        parser.assert_called_once_with("xiaofeiji", "https://share.feijipan.com/s/zowKQTyT", "a1vs", self.qaiu_key)

    def test_same_name_reuses_button_and_repeated_assignment_is_duplicate(self):
        self.grant("alice")
        existing = APP.new_button({"name": "tool.exe", "action": "link", "url": "https://old.example/tool.exe"})
        APP.write_config({"pages": {"p1": {"title": "个人页", "sections": [{"title": "下载", "buttons": [existing]}]}}, "toolbox_tabs": []}, "alice")
        task = self.parse("alice")
        request = {"taskId": task["id"], "fileIds": [task["files"][0]["id"]], "scopeType": "page", "scopeId": "p1", "sectionIndex": 0}
        status, preview = self.call("alice", "/api/cloud-resolver/assign/preview", "POST", request)
        self.assertEqual(status, 200)
        self.assertEqual(preview["preview"][0]["action"], "reuse")
        status, result = self.call("alice", "/api/cloud-resolver/assign/commit", "POST", request)
        self.assertEqual(status, 200)
        self.assertEqual(result["results"][0]["status"], "added_backup_source")
        # Repair configurations written by an earlier version that registered
        # the source but did not persist it into the editable button fields.
        config = APP.read_config("alice")
        config["pages"]["p1"]["sections"][0]["buttons"][0].pop("backup_urls", None)
        config["pages"]["p1"]["sections"][0]["buttons"][0].pop("backup_url", None)
        APP.write_config(config, "alice")
        status, second = self.call("alice", "/api/cloud-resolver/assign/commit", "POST", request)
        self.assertEqual(second["results"][0]["status"], "duplicate")
        store = RESOLVER._load(APP)
        self.assertEqual(len(store["resources"]), 1)
        self.assertEqual(len(store["sources"]), 1)
        config = APP.read_config("alice")
        self.assertEqual(config["pages"]["p1"]["sections"][0]["buttons"][0]["id"], existing["id"])
        self.assertEqual(config["pages"]["p1"]["sections"][0]["buttons"][0]["backup_urls"], ["mock://fixture/share-1"])

    def test_new_button_uses_per_file_custom_name_and_blank_falls_back(self):
        self.grant("alice")
        APP.write_config({"pages": {"p1": {"title": "个人页", "sections": [{"title": "下载", "buttons": []}]}}, "toolbox_tabs": []}, "alice")
        task = self.parse("alice", name="原始.exe")
        request = {"taskId": task["id"], "fileIds": [task["files"][0]["id"]], "scopeType": "page", "scopeId": "p1", "sectionIndex": 0,
                   "createNewButton": True, "buttonNames": {task["files"][0]["id"]: "自定义显示名"}}
        status, result = self.call("alice", "/api/cloud-resolver/assign/commit", "POST", request)
        self.assertEqual(status, 200)
        saved = APP.read_config("alice")["pages"]["p1"]["sections"][0]["buttons"]
        self.assertEqual(saved[0]["name"], "自定义显示名")

        task = self.parse("alice", name="默认.bin")
        request["taskId"] = task["id"]
        request["fileIds"] = [task["files"][0]["id"]]
        request["buttonNames"] = {task["files"][0]["id"]: "   "}
        status, result = self.call("alice", "/api/cloud-resolver/assign/commit", "POST", request)
        self.assertEqual(status, 200)
        saved = APP.read_config("alice")["pages"]["p1"]["sections"][0]["buttons"]
        self.assertEqual(saved[-1]["name"], "默认.bin")

    def test_existing_button_ignores_custom_name(self):
        self.grant("alice")
        existing = APP.new_button({"name": "已有按钮", "action": "download", "target": "https://old.example/main.exe"})
        APP.write_config({"pages": {"p1": {"title": "个人页", "sections": [{"title": "下载", "buttons": [existing]}]}}, "toolbox_tabs": []}, "alice")
        task = self.parse("alice", name="new-mirror.exe")
        request = {"taskId": task["id"], "fileIds": [task["files"][0]["id"]], "scopeType": "page", "scopeId": "p1", "sectionIndex": 0,
                   "buttonTargets": {task["files"][0]["id"]: existing["id"]}, "buttonNames": {task["files"][0]["id"]: "不要改名"}}
        status, result = self.call("alice", "/api/cloud-resolver/assign/commit", "POST", request)
        self.assertEqual(status, 200)
        saved = APP.read_config("alice")["pages"]["p1"]["sections"][0]["buttons"]
        self.assertEqual(saved[0]["name"], "已有按钮")

    def test_selected_existing_button_accepts_differently_named_parse_result_as_backup(self):
        self.grant("alice")
        existing = APP.new_button({"name": "我的下载入口", "action": "download", "target": "https://old.example/main.exe"})
        APP.write_config({"pages": {"p1": {"title": "个人页", "sections": [{"title": "下载", "buttons": [existing]}]}}, "toolbox_tabs": []}, "alice")
        task = self.parse("alice", name="new-mirror.exe")
        request = {"taskId": task["id"], "fileIds": [task["files"][0]["id"]], "scopeType": "page", "scopeId": "p1", "sectionIndex": 0, "buttonTargets": {task["files"][0]["id"]: existing["id"]}}
        status, preview = self.call("alice", "/api/cloud-resolver/assign/preview", "POST", request)
        self.assertEqual(status, 200)
        self.assertEqual(preview["preview"][0]["action"], "reuse")
        status, result = self.call("alice", "/api/cloud-resolver/assign/commit", "POST", request)
        self.assertEqual(status, 200)
        self.assertEqual(result["results"][0]["status"], "added_backup_source")
        saved = APP.read_config("alice")["pages"]["p1"]["sections"][0]["buttons"]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["id"], existing["id"])
        self.assertEqual(saved[0]["backup_urls"], ["mock://fixture/share-1"])

    def test_missing_existing_button_target_never_silently_creates_button(self):
        self.grant("alice")
        existing = APP.new_button({"name": "chag", "action": "download", "target": "https://old.example/chag.exe"})
        APP.write_config({"pages": {"p1": {"title": "个人页", "sections": [{"title": "下载", "buttons": [existing]}]}}, "toolbox_tabs": []}, "alice")
        task = self.parse("alice", name="7.27g调音师插件包.exe")
        request = {"taskId": task["id"], "fileIds": [task["files"][0]["id"]], "scopeType": "page", "scopeId": "p1", "sectionIndex": 0}
        status, preview = self.call("alice", "/api/cloud-resolver/assign/preview", "POST", request)
        self.assertEqual(status, 200)
        self.assertEqual(preview["preview"][0]["action"], "target_required")
        status, result = self.call("alice", "/api/cloud-resolver/assign/commit", "POST", request)
        self.assertEqual(status, 200)
        self.assertEqual(result["results"][0]["status"], "target_required")
        buttons = APP.read_config("alice")["pages"]["p1"]["sections"][0]["buttons"]
        self.assertEqual([button["id"] for button in buttons], [existing["id"]])

    def test_owner_can_delete_parse_record_and_admin_audit_endpoint_is_filtered(self):
        self.grant("alice")
        task = self.parse("alice")
        status, payload = self.call("alice", f"/api/cloud-resolver/parse-tasks/{task['id']}", "DELETE")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(RESOLVER._load(APP)["tasks"], [])
        status, logs = self.call("admin", "/api/admin/cloud-resolver/audit-logs", "GET")
        self.assertEqual(status, 200)
        self.assertTrue(all(str(row.get("action", "")).startswith("cloud_resolver_") for row in logs["items"]))

    def test_plan_promo_price_is_applied_to_member_order_and_agent_price_stays_private(self):
        status, plan = self.call("admin", "/api/admin/cloud-resolver/plans", "POST", {
            "name": "限时套餐", "memberPrice": 20, "promoPrice": 12.5,
            "agentWholesalePrice": 8, "agentPromoPrice": 6.5, "sortOrder": 4, "durationDays": 30,
            "promoExpiresAt": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
            "agentPromoExpiresAt": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            "allowedProviders": ["mock"],
        })
        self.assertEqual(status, 201)
        self.assertEqual(plan["promoPrice"], 12.5)
        self.assertEqual(plan["agentWholesalePrice"], 8)
        self.assertEqual(plan["agentPromoPrice"], 6.5)
        self.assertEqual(plan["sortOrder"], 4)

        status, public = self.call("alice", "/api/cloud-resolver/plans", "GET")
        self.assertEqual(status, 200)
        self.assertEqual(public["plans"][0]["promoPrice"], 12.5)
        self.assertNotIn("agentWholesalePrice", public["plans"][0])
        self.assertNotIn("agentPromoPrice", public["plans"][0])
        self.assertNotIn("agentPromoExpiresAt", public["plans"][0])

        with patch.object(APP, "public_payment_channels", return_value=[
            {"key": "easypay", "paymentType": "alipay", "label": "支付宝"},
        ]), patch.object(APP, "build_payment_url", return_value="https://pay.example/fixture"):
            status, result = self.call("alice", "/api/cloud-resolver/orders", "POST", {
                "planId": plan["id"], "paymentChannel": "easypay", "paymentType": "alipay",
            })
        self.assertEqual(status, 201)
        order = next(row for row in APP.read_orders()["orders"] if row["id"] == result["order"]["id"])
        self.assertEqual(order["amount"], 12.5)

        status, updated = self.call("admin", f"/api/admin/cloud-resolver/plans/{plan['id']}", "PATCH", {
            "promoPrice": 0, "sortOrder": 2, "agentWholesalePrice": 7.5,
        })
        self.assertEqual(status, 200)
        self.assertEqual(updated["promoPrice"], 0)
        self.assertEqual(updated["sortOrder"], 2)
        self.assertEqual(updated["agentWholesalePrice"], 7.5)

        with patch.object(APP, "public_payment_channels", return_value=[
            {"key": "easypay", "paymentType": "alipay", "label": "支付宝"},
        ]), patch.object(APP, "build_payment_url", return_value="https://pay.example/fixture"):
            status, repriced = self.call("alice", "/api/cloud-resolver/orders", "POST", {
                "planId": plan["id"], "paymentChannel": "easypay", "paymentType": "alipay",
            })
        self.assertEqual(status, 201)
        self.assertNotEqual(repriced["order"]["id"], order["id"])
        self.assertEqual(repriced["order"]["amount"], 20)

    def test_plan_promo_price_order_amount_falls_back_for_invalid_promo_and_legacy_plan(self):
        self.assertEqual(RESOLVER._effective_member_price({"memberPrice": 9}), 9)
        status, plan = self.call("admin", "/api/admin/cloud-resolver/plans", "POST", {
            "name": "无效活动价回退", "memberPrice": 11, "promoPrice": 18,
            "allowedProviders": ["mock"],
        })
        self.assertEqual(status, 201)
        with patch.object(APP, "public_payment_channels", return_value=[
            {"key": "easypay", "paymentType": "alipay", "label": "支付宝"},
        ]), patch.object(APP, "build_payment_url", return_value="https://pay.example/fixture"):
            status, result = self.call("alice", "/api/cloud-resolver/orders", "POST", {
                "planId": plan["id"], "paymentChannel": "easypay", "paymentType": "alipay",
            })
        self.assertEqual(status, 201)
        order = next(row for row in APP.read_orders()["orders"] if row["id"] == result["order"]["id"])
        self.assertEqual(order["amount"], 11)

    def test_member_and_agent_promo_prices_expire_independently(self):
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        plan = {"memberPrice": 20, "promoPrice": 12, "promoExpiresAt": future,
                "agentWholesalePrice": 8, "agentPromoPrice": 5, "agentPromoExpiresAt": past}
        self.assertEqual(RESOLVER._effective_member_price(plan), 12)
        self.assertEqual(RESOLVER._effective_agent_price(plan), 8)
        plan["promoExpiresAt"] = past
        plan["agentPromoExpiresAt"] = future
        self.assertEqual(RESOLVER._effective_member_price(plan), 20)
        self.assertEqual(RESOLVER._effective_agent_price(plan), 5)

    def test_plan_create_and_update_require_deadline_for_active_promo_prices(self):
        status, error = self.call("admin", "/api/admin/cloud-resolver/plans", "POST", {
            "name": "缺少会员截止", "memberPrice": 20, "promoPrice": 12,
        })
        self.assertEqual(status, 400)
        self.assertIn("活动截止时间", error["error"])
        status, error = self.call("admin", "/api/admin/cloud-resolver/plans", "POST", {
            "name": "缺少代理截止", "agentWholesalePrice": 10, "agentPromoPrice": 8,
        })
        self.assertEqual(status, 400)
        self.assertIn("活动截止时间", error["error"])
        status, plan = self.call("admin", "/api/admin/cloud-resolver/plans", "POST", {
            "name": "套餐", "memberPrice": 20, "agentWholesalePrice": 10,
        })
        self.assertEqual(status, 201)
        status, error = self.call("admin", f"/api/admin/cloud-resolver/plans/{plan['id']}", "PATCH", {
            "agentPromoPrice": 8,
        })
        self.assertEqual(status, 400)
        self.assertIn("活动截止时间", error["error"])

    def test_agent_quote_uses_active_agent_promo_then_restores_wholesale_price(self):
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        plan = self.create_agent_code_plan(price=10)
        status, updated = self.call("admin", f"/api/admin/cloud-resolver/plans/{plan['id']}", "PATCH", {
            "agentPromoPrice": 6, "agentPromoExpiresAt": future,
        })
        self.assertEqual(status, 200)
        self.assertEqual(updated["agentPromoPrice"], 6)
        status, quote = self.call("agent", "/api/agent/cloud-resolver/codes/quote", "POST", {
            "planId": plan["id"], "count": 2,
        })
        self.assertEqual(status, 200)
        self.assertEqual(quote["price"], 6)
        self.assertEqual(quote["total"], 12)
        status, updated = self.call("admin", f"/api/admin/cloud-resolver/plans/{plan['id']}", "PATCH", {
            "agentPromoExpiresAt": past,
        })
        self.assertEqual(status, 200)
        status, quote = self.call("agent", "/api/agent/cloud-resolver/codes/quote", "POST", {
            "planId": plan["id"], "count": 2,
        })
        self.assertEqual(status, 200)
        self.assertEqual(quote["price"], 10)
        self.assertEqual(quote["total"], 20)

    def test_admin_plan_list_uses_sort_order_and_rejects_invalid_sort_id(self):
        created = []
        for name, sort_order in (("较后", 5), ("较前", 1)):
            status, plan = self.call("admin", "/api/admin/cloud-resolver/plans", "POST", {
                "name": name, "sortOrder": sort_order,
            })
            self.assertEqual(status, 201)
            created.append(plan)
        status, listing = self.call("admin", "/api/admin/cloud-resolver/plans", "GET")
        self.assertEqual(status, 200)
        self.assertLessEqual(listing["plans"].index(created[1]), listing["plans"].index(created[0]))
        status, response = self.call("admin", f"/api/admin/cloud-resolver/plans/{created[0]['id']}", "PATCH", {
            "sortOrder": "first",
        })
        self.assertEqual(status, 400)
        self.assertIn("排序 ID", response["error"])

    def test_agent_inventory_does_not_grant_use_and_sold_code_is_redeemed_by_member(self):
        with self.assertRaises(PermissionError):
            self.call("agent", "/api/cloud-resolver/parse", "POST", {"url": "mock://fixture/x", "provider": "mock"})
        status, plan = self.call("admin", "/api/admin/cloud-resolver/plans", "POST", {"name": "基础", "durationDays": 7, "allowedProviders": ["mock"]})
        self.assertEqual(status, 201)
        status, generated = self.call("admin", "/api/admin/cloud-resolver/codes", "POST", {"planId": plan["id"], "count": 1, "assignedAgentId": "agent"})
        self.assertEqual(status, 201)
        code = generated["codes"][0]
        self.assertIn(code, [row.get("code") for row in RESOLVER._load(APP)["codes"]])
        status, admin_codes = self.call("admin", "/api/admin/cloud-resolver/codes", "GET")
        self.assertEqual(status, 200)
        self.assertEqual(admin_codes["codes"][0]["code"], code)
        status, agent_inventory = self.call("agent", "/api/agent/cloud-resolver/code-inventory", "GET")
        self.assertEqual(status, 200)
        self.assertNotIn("code", agent_inventory["codes"][0])
        APP.read_users()["users"]
        users = APP.read_users()
        for row in users["users"]:
            if row["id"] == "alice":
                row["parentAgentId"] = "agent"
        APP.write_users(users)
        status, _ = self.call("agent", "/api/agent/cloud-resolver/sell-code", "POST", {"code": code, "userId": "alice"})
        self.assertEqual(status, 200)
        status, entitlement = self.call("alice", "/api/cloud-resolver/activate", "POST", {"code": code})
        self.assertEqual(status, 200)
        self.assertEqual(entitlement["entitlement"]["userId"], "alice")

    def test_admin_can_toggle_and_bulk_delete_codes_using_management_ids(self):
        status, plan = self.call("admin", "/api/admin/cloud-resolver/plans", "POST", {"name": "管理测试", "durationDays": 30})
        self.assertEqual(status, 201)
        status, generated = self.call("admin", "/api/admin/cloud-resolver/codes", "POST", {"planId": plan["id"], "count": 2})
        self.assertEqual(status, 201)
        status, listing = self.call("admin", "/api/admin/cloud-resolver/codes", "GET")
        self.assertEqual(status, 200)
        first, second = listing["codes"]
        self.assertEqual(first["id"], first["codeHash"][:16] if "codeHash" in first else RESOLVER._load(APP)["codes"][0]["codeHash"][:16])
        status, disabled = self.call("admin", f"/api/admin/cloud-resolver/codes/{first['id']}/disable", "POST", {})
        self.assertEqual(status, 200)
        self.assertEqual(disabled["status"], "disabled")
        status, enabled = self.call("admin", f"/api/admin/cloud-resolver/codes/{first['id']}/enable", "POST", {})
        self.assertEqual(status, 200)
        self.assertEqual(enabled["status"], "available")
        status, deleted = self.call("admin", "/api/admin/cloud-resolver/codes", "DELETE", {"ids": [first["id"], second["id"]]})
        self.assertEqual(status, 200)
        self.assertEqual(deleted["deleted"], 2)
        self.assertEqual(RESOLVER._load(APP)["codes"], [])

    def create_agent_code_plan(self, price=12.5):
        status, plan = self.call("admin", "/api/admin/cloud-resolver/plans", "POST", {
            "name": "代理自助测试", "durationDays": 30, "parseQuota": 50,
            "trafficQuota": 100, "dailyParseLimit": 20,
            "agentWholesalePrice": price, "allowedProviders": ["mock"],
        })
        self.assertEqual(status, 201)
        return plan

    def set_agent_balance(self, amount):
        users = APP.read_users()
        next(row for row in users["users"] if row["id"] == "agent")["balance"] = amount
        APP.write_users(users)

    def test_agent_generates_owned_codes_after_atomic_balance_payment(self):
        plan = self.create_agent_code_plan()
        self.set_agent_balance(100)
        status, quote = self.call("agent", "/api/agent/cloud-resolver/codes/quote", "POST", {
            "planId": plan["id"], "count": 3, "maxUses": 2,
        })
        self.assertEqual(status, 200)
        self.assertEqual(quote["total"], 37.5)
        self.assertTrue(quote["balanceEnough"])
        status, result = self.call("agent", "/api/agent/cloud-resolver/codes", "POST", {
            "planId": plan["id"], "count": 3, "maxUses": 2, "paymentMethod": "balance",
        })
        self.assertEqual(status, 201)
        self.assertEqual(len(result["codes"]), 3)
        self.assertEqual(result["balance"], 62.5)
        store = RESOLVER._load(APP)
        created = [row for row in store["codes"] if row.get("generatedByAgent")]
        self.assertEqual(len(created), 3)
        self.assertTrue(all(row["assignedAgentId"] == "agent" for row in created))
        self.assertTrue(all(row["maxUses"] == 2 and row["status"] == "assigned" for row in created))
        self.assertEqual(len(set(result["codes"])), 3)
        self.assertEqual(self.call("agent", "/api/agent/cloud-resolver/code-inventory", "GET")[1]["codes"][0]["code"], result["codes"][0])

    def test_agent_online_payment_creates_no_code_until_fulfilled_and_is_idempotent(self):
        plan = self.create_agent_code_plan(price=7.25)
        self.set_agent_balance(100)
        with patch.object(APP, "public_payment_channels", return_value=[
            {"key": "easypay", "paymentType": "alipay", "label": "易支付 / 支付宝"}
        ]), patch.object(APP, "build_payment_url", return_value="https://pay.example/order"):
            status, result = self.call("agent", "/api/agent/cloud-resolver/codes", "POST", {
                "planId": plan["id"], "count": 2, "maxUses": 1,
                "paymentMethod": "interface", "paymentChannel": "easypay", "paymentType": "alipay",
            })
        self.assertEqual(status, 201)
        self.assertEqual(result["paymentUrl"], "https://pay.example/order")
        self.assertEqual(RESOLVER._load(APP)["codes"], [])
        order = APP.read_orders()["orders"][0]
        self.assertEqual(order["status"], "pending")
        self.assertEqual(APP.read_users()["users"][-1]["balance"], 100)
        codes = RESOLVER.fulfill_agent_code_order(APP, order, external_trade_no="trade-1")
        self.assertEqual(len(codes), 2)
        self.assertEqual(order["status"], "paid")
        self.assertTrue(order["fulfilledAt"])
        self.assertEqual(RESOLVER.fulfill_agent_code_order(APP, order, external_trade_no="trade-1"), codes)
        self.assertEqual(len(RESOLVER._load(APP)["codes"]), 2)

    def test_agent_cannot_generate_codes_without_price_or_as_another_role(self):
        plan = self.create_agent_code_plan(price=0)
        with self.assertRaisesRegex(ValueError, "代理拿货价"):
            self.call("agent", "/api/agent/cloud-resolver/codes/quote", "POST", {
                "planId": plan["id"], "count": 1,
            })
        status, _ = self.call("alice", "/api/agent/cloud-resolver/codes/quote", "POST", {
            "planId": plan["id"], "count": 1,
        })
        self.assertEqual(status, 403)

    def test_super_cloud_order_list_includes_plan_and_agent_code_orders(self):
        APP.write_orders({"orders": [
            {"id": "member-plan", "userId": "alice", "username": "alice", "status": "paid",
             "action": "cloud_resolver_plan_purchase", "request": {"planId": "p1"}},
            {"id": "agent-codes", "userId": "agent", "username": "agent", "status": "pending",
             "action": "cloud_resolver_code_generate", "request": {"planId": "p1", "count": 2},
             "createdAt": datetime.now(timezone.utc).isoformat(),
             "pendingExpiresAt": (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()},
            {"id": "invite", "userId": "agent", "status": "paid", "action": "create_invites"},
        ]})
        class SuperHandler(FakeHandler):
            query = {"scope": ["cloud_resolver"]}

        handler = SuperHandler()
        APP.Handler.handle_super(handler, "/api/super/orders", "GET", self.auth("admin"))
        status, result = handler.responses[-1]
        self.assertEqual(status, 200)
        self.assertEqual({row["id"] for row in result["orders"]}, {"member-plan", "agent-codes"})
        by_id = {row["id"]: row for row in result["orders"]}
        self.assertEqual(by_id["member-plan"]["username"], "alice")
        self.assertEqual(by_id["agent-codes"]["username"], "agent")

    def test_super_cannot_mark_unpaid_agent_code_order_paid_or_reopen_cancelled_order(self):
        order = {
            "id": "agent-code-order", "userId": "agent", "username": "agent",
            "status": "pending", "action": "cloud_resolver_code_generate",
            "createdAt": datetime.now(timezone.utc).isoformat(),
            "pendingExpiresAt": (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat(),
            "request": {"planId": "plan-1", "count": 1, "maxUses": 1},
        }
        APP.write_orders({"orders": [order]})

        for status in ("paid", "done"):
            handler = FakeHandler({"id": order["id"], "status": status})
            APP.Handler.handle_super(handler, "/api/super/orders", "PATCH", self.auth("admin"))
            self.assertEqual(400, handler.responses[-1][0])
            self.assertEqual("pending", APP.read_orders()["orders"][0]["status"])

        handler = FakeHandler({"id": order["id"], "status": "cancelled"})
        APP.Handler.handle_super(handler, "/api/super/orders", "PATCH", self.auth("admin"))
        self.assertEqual("cancelled", handler.responses[-1][1]["status"])
        handler = FakeHandler({"id": order["id"], "status": "pending"})
        APP.Handler.handle_super(handler, "/api/super/orders", "PATCH", self.auth("admin"))
        self.assertEqual(400, handler.responses[-1][0])
        with self.assertRaisesRegex(ValueError, "不能再生成激活码"):
            RESOLVER.fulfill_agent_code_order(APP, APP.read_orders()["orders"][0])
        self.assertEqual([], RESOLVER._load(APP)["codes"])

    def test_lanzou_download_redirect_allows_verified_cdn_host(self):
        request = urllib.request.Request("https://developer4.lanrar.com/file/?token")
        redirected = RESOLVER._LanzouDownloadRedirect().redirect_request(
            request, None, 302, "Found", {"Location": "https://zip2.webgetstore.com/file.zip"},
            "https://zip2.webgetstore.com/file.zip",
        )
        self.assertEqual(redirected.full_url, "https://zip2.webgetstore.com/file.zip")
        with self.assertRaises(RESOLVER.ProviderError):
            RESOLVER._LanzouDownloadRedirect().redirect_request(
                request, None, 302, "Found", {"Location": "https://example.com/file.zip"},
                "https://example.com/file.zip",
            )

    def test_tianyi_download_task_returns_browser_fallback_without_empty_proxy(self):
        self.grant("alice", ["tianyi"])
        store = RESOLVER._load(APP)
        store["sources"].append({
            "id": "source-tianyi",
            "ownerUserId": "alice",
            "provider": "tianyi",
            "shareUrl": "https://cloud.189.cn/t/demo123",
            "fileId": "file-1",
            "fileName": "demo.zip",
            "downloadUrl": "",
            "backupUrl": "",
            "enabled": True,
            "status": "draft",
        })
        RESOLVER._save(APP, store)
        status, task = self.call("alice", "/api/cloud-resolver/download-task", "POST", {"sourceId": "source-tianyi"})
        self.assertEqual(status, 201)
        self.assertEqual(task["status"], "browser")
        self.assertTrue(task["browserOnly"])
        self.assertEqual(task["browserUrl"], "https://cloud.189.cn/t/demo123")
        self.assertEqual(task["downloadUrl"], "")
        self.assertEqual(task["errorCode"], "LOGIN_REQUIRED_FOR_DOWNLOAD")

    def test_xiaofeiji_download_task_refreshes_direct_url_without_proxy(self):
        self.grant("alice", ["xiaofeiji"])
        store = RESOLVER._load(APP)
        store["sources"].append({
            "id": "source-feiji",
            "ownerUserId": "alice",
            "provider": "xiaofeiji",
            "shareUrl": "https://share.feijipan.com/s/demo123",
            "shareId": "demo123",
            "fileId": "file-1",
            "fileName": "demo.exe",
            "downloadUrl": "",
            "backupUrl": "",
            "enabled": True,
            "status": "draft",
        })
        RESOLVER._save(APP, store)
        with patch.object(RESOLVER, "_qaiu_parse", return_value=[{
            "id": "file-1", "name": "demo.exe", "path": "/demo.exe", "size": 10,
            "type": "file", "downloadUrl": "https://cdn.feijipan.com/demo.exe", "backupUrl": "",
            "resolverType": "qaiu", "downloadHeaders": {"Referer": "https://share.feijipan.com/"},
        }]):
            status, task = self.call("alice", "/api/cloud-resolver/download-task", "POST", {"sourceId": "source-feiji"})
        self.assertEqual(status, 201)
        self.assertEqual(task["status"], "queued")
        self.assertFalse(task["browserOnly"])
        self.assertEqual(task["downloadUrl"], "https://cdn.feijipan.com/demo.exe")
        self.assertEqual(task["upstreamUrl"], "https://cdn.feijipan.com/demo.exe")
        self.assertEqual(task["provider"], "xiaofeiji")

    def test_access_code_is_reused_when_refreshing_xiaofeiji_url(self):
        encrypted = RESOLVER._protect(APP, "a1vs")
        self.assertEqual(RESOLVER._unprotect(APP, encrypted), "a1vs")

    def test_weiyun_nested_files_and_login_requirement(self):
        page = 'window.syncData = ' + json.dumps({"shareInfo": {
            "share_key": "8MkU9fNB", "pdir_key": "root", "finish_flag": True,
            "dir_list": [{"dir_key": "folder", "dir_name": "安装包"}], "file_list": []}}) + ';'
        responses = [
            {"file_list": [{"file_id": "file1", "filename": "安装.zip", "file_size": 6003}],
             "dir_list": [{"dir_key": "child", "dir_name": "说明"}], "finish_flag": True},
            {"file_list": [{"file_id": "file2", "filename": "说明.txt", "file_size": 12}],
             "dir_list": [], "finish_flag": True},
            RESOLVER.ProviderError("WEIYUN_LOGIN_REQUIRED"),
        ]
        with patch.object(RESOLVER, "_weiyun_read", return_value=page), patch.object(
            RESOLVER, "_weiyun_request", side_effect=responses
        ) as request:
            files = RESOLVER._weiyun_parse("https://share.weiyun.com/8MkU9fNB", "")
        self.assertEqual([f["path"] for f in files], ["/安装包/安装.zip", "/安装包/说明/说明.txt"])
        self.assertEqual(files[0]["size"], 6003)
        self.assertTrue(all(f["errorCode"] == "WEIYUN_LOGIN_REQUIRED" and not f["downloadUrl"] for f in files))
        self.assertEqual(request.call_count, 3)

    def test_weiyun_request_uses_page_token_and_reports_login_error(self):
        from types import SimpleNamespace
        jar = [SimpleNamespace(name="wyctoken", value="123456")]
        response = {"ret": -3000, "msg": "无登录态，请重新登录"}
        with patch.object(RESOLVER, "_weiyun_read", return_value=json.dumps(response)) as read:
            with self.assertRaisesRegex(RESOLVER.ProviderError, "WEIYUN_LOGIN_REQUIRED"):
                RESOLVER._weiyun_request(None, jar, "WeiyunShareBatchDownload", 12024, {}, "https://share.weiyun.com/test")
        self.assertIn("g_tk=123456", read.call_args.args[1])
        self.assertIn("/weiyunShare/", read.call_args.args[1])

    def test_weiyun_password_required_and_invalid(self):
        page = 'window.syncData = {"shareInfo":{"need_pwd":true}};'
        with patch.object(RESOLVER, "_weiyun_read", return_value=page):
            with self.assertRaisesRegex(RESOLVER.ProviderError, "ACCESS_CODE_REQUIRED"):
                RESOLVER._weiyun_parse("https://share.weiyun.com/8MkU9fNB")
        response = {"data": {"rsp_header": {"retcode": 1, "retmsg": "访问密码错误"}}}
        with patch.object(RESOLVER, "_weiyun_read", return_value=json.dumps(response)):
            with self.assertRaisesRegex(RESOLVER.ProviderError, "ACCESS_CODE_INVALID"):
                RESOLVER._weiyun_request(None, [], "WeiyunShareView", 12002, {}, "")

    def test_weiyun_aggregate_parse_retry_and_download_without_proxy(self):
        self.grant("alice", ["weiyun"])
        file = {"id": "weiyun-file", "name": "安装.zip", "path": "/安装.zip", "size": 10,
                "type": "file", "downloadUrl": "https://download.example/install.zip", "resolverType": "qaiu"}
        with patch.object(RESOLVER, "_qaiu_parse", return_value=[file]) as parser:
            status, payload = self.call("alice", "/api/cloud-resolver/parse", "POST", {
                "url": "https://share.weiyun.com/8MkU9fNB", "accessCode": "abcd"})
            task = payload["tasks"][0]
            self.assertEqual(status, 201)
            self.assertEqual(task["status"], "parsed")
            self.assertEqual(task["errorCode"], "")
            self.call("alice", f"/api/cloud-resolver/parse-tasks/{task['id']}/retry", "POST")
            parser.assert_called_with("https://share.weiyun.com/8MkU9fNB", "abcd", self.qaiu_key, "weiyun")
        APP.write_config({"pages": {"p1": {"sections": [{"buttons": []}]}}}, "alice")
        status, result = self.call("alice", "/api/cloud-resolver/assign/commit", "POST", {
            "taskId": task["id"], "fileIds": [file["id"]], "scopeType": "page", "scopeId": "p1", "sectionIndex": 0})
        self.assertEqual(status, 200)
        source = RESOLVER._load(APP)["sources"][0]
        self.assertEqual(source["resolverType"], "qaiu")
        status, download = self.call("alice", "/api/cloud-resolver/download-task", "POST", {"sourceId": source["id"]})
        self.assertEqual(status, 201)
        self.assertEqual(download["status"], "queued")
        self.assertFalse(download["browserOnly"])
        self.assertEqual(download["downloadUrl"], "https://download.example/install.zip")
        self.assertEqual(download["upstreamUrl"], "https://download.example/install.zip")

    def test_qaiu_key_is_encrypted_and_never_returned_to_admin_api(self):
        new_key = "replacement-unit-test-key"
        status, payload = self.call("admin", "/api/admin/cloud-resolver/settings", "PATCH", {"qaiuApiKey": new_key})
        self.assertEqual(status, 200)
        self.assertTrue(payload["qaiuApiKeySet"])
        self.assertNotIn(new_key, json.dumps(payload))
        store = RESOLVER._load(APP)
        self.assertNotEqual(store["qaiuApiKeyEncrypted"], new_key)
        self.assertEqual(RESOLVER._qaiu_api_key(APP, store), new_key)
        status, settings = self.call("admin", "/api/admin/cloud-resolver/settings", "GET")
        self.assertEqual(status, 200)
        self.assertEqual(settings["qaiuApiBase"], "https://pan.vst76.cn")
        self.assertNotIn(new_key, json.dumps(settings))
        status, denied = self.call("alice", "/api/admin/cloud-resolver/settings", "PATCH", {"qaiuApiKey": "not-allowed"})
        self.assertEqual(status, 403)
        self.assertNotIn("not-allowed", json.dumps(denied))

    def test_public_client_config_keeps_qaiu_signed_url_without_server_proxy(self):
        user = APP.find_user_by_username("alice")
        users = APP.read_users()
        next(row for row in users["users"] if row["id"] == user["id"])["apiKey"] = "manifest-test-key"
        APP.write_users(users)
        store = RESOLVER._load(APP)
        store["sources"].append({
            "id": "source-qaiu-manifest", "ownerUserId": user["id"], "buttonId": "btn-qaiu-manifest",
            "provider": "tianyi", "resolverType": "qaiu", "downloadUrl": "https://pan.vst76.cn/d/file?sig=keep%2Bme",
            "enabled": True, "isPrimary": True, "priority": 0,
        })
        RESOLVER._save(APP, store)
        cfg = APP.read_config(user["id"])
        cfg["pages"] = {"p1": {"title": "P", "sections": [{"buttons": [{
            "id": "btn-qaiu-manifest", "name": "QAIU", "action": "cloud_resolve_download",
            "cloudSources": [{"id": "source-qaiu-manifest"}], "download_url": "https://old.example/old"
        }]}]}}
        APP.write_config(cfg, user["id"])
        public = APP.public_toolbox_config(user["id"], "http://127.0.0.1:5099")
        button = public["pages"]["p1"]["sections"][0]["buttons"][0]
        self.assertEqual(button["download_url"], "https://pan.vst76.cn/d/file?sig=keep%2Bme")
        self.assertNotIn("/api/cloud-resolver/download-file", button["download_url"])

    def test_qaiu_api_base_is_admin_configurable_and_rejects_plaintext_remote_hosts(self):
        local_base = "http://127.0.0.1:6430"
        status, payload = self.call("admin", "/api/admin/cloud-resolver/settings", "PATCH", {
            "qaiuApiBase": local_base,
        })
        self.assertEqual(status, 200)
        self.assertEqual(payload["qaiuApiBase"], local_base)
        self.assertEqual(RESOLVER._load(APP)["qaiuApiBase"], local_base)

        status, denied = self.call("alice", "/api/admin/cloud-resolver/settings", "PATCH", {
            "qaiuApiBase": "http://127.0.0.1:6431",
        })
        self.assertEqual(status, 403)
        self.assertNotIn("6431", json.dumps(denied))

        status, invalid = self.call("admin", "/api/admin/cloud-resolver/settings", "PATCH", {
            "qaiuApiBase": "http://pan.vst76.cn",
        })
        self.assertEqual(status, 400)
        self.assertEqual(RESOLVER._load(APP)["qaiuApiBase"], local_base)

    def test_qaiu_parser_uses_configured_local_api_base_for_all_requests(self):
        local_base = "http://127.0.0.1:6430"
        calls = []

        def qaiu_reply(path, params=None, api_key="", require_api_key=True, api_base=None):
            calls.append((path, api_base))
            if path == "/v2/linkInfo":
                return {"data": {"shareLinkInfo": {"panName": "测试网盘"}}}
            if path == "/json/parser":
                return {"data": {"directLink": "https://download.example/file.exe",
                                  "fileInfo": {"fileName": "file.exe", "size": 42}}}
            self.fail(f"Unexpected aggregate API path: {path}")

        with patch.object(RESOLVER, "_qaiu_folder_files", return_value=[]), \
                patch.object(RESOLVER, "_qaiu_request", side_effect=qaiu_reply):
            files = RESOLVER._qaiu_parse("https://share.example/file", api_key=self.qaiu_key,
                                         provider="qaiu", api_base=local_base)
        self.assertEqual(files[0]["name"], "file.exe")
        self.assertEqual(calls, [("/json/parser", local_base)])

    def test_single_file_json_metadata_preserves_returned_signed_302(self):
        share = "https://cloud.189.cn/t/share?x=a+b&y=%23z"
        target = "https://pan.example/x/signed?apiKeySign=opaque%2Bvalue&keep=1"
        data = {"data": {"directLink": target, "fileInfo": {
            "fileName": "TT多开器.exe", "size": 68542976},
            "otherParam": {"downloadHeaders": {"User-Agent": "provider-UA", "X-API-Key": "never-export"}}}}
        with patch.object(RESOLVER, "_qaiu_request", return_value=data) as request:
            files = RESOLVER._qaiu_parse(share, "pw+d", self.qaiu_key, "tianyi", "https://pan.example")
        self.assertEqual(files[0]["downloadUrl"], target)
        self.assertEqual(files[0]["name"], "TT多开器.exe")
        self.assertEqual(files[0]["size"], 68542976)
        self.assertEqual(files[0]["downloadHeaders"], {"User-Agent": "provider-UA"})
        request.assert_called_once_with("/json/parser", {"url": share, "pwd": "pw+d"}, self.qaiu_key,
                                        True, api_base="https://pan.example")

    def test_all_lanzou_domains_use_configured_json_parser(self):
        shares = ["https://www.ilanzou.com/s/qCpyZNfbU",
                  "https://www.lanzout.com/b00uzq6ra",
                  "https://wwn.lanzouj.com/i87Oq4hwy82d"]
        with patch.object(RESOLVER, "_qaiu_parse", return_value=[{"id": "file"}]) as aggregate, \
                patch.object(RESOLVER, "_lanzou_parse") as legacy:
            for share in shares:
                self.assertEqual(RESOLVER._provider_for(share)[0], "lanzou")
                self.assertEqual(RESOLVER._provider_parse("lanzou", share, "", self.qaiu_key,
                                                       "https://resolver.example"), [{"id": "file"}])
                aggregate.assert_called_with(share, "", self.qaiu_key, "lanzou", "https://resolver.example")
        self.assertEqual(aggregate.call_count, 3)
        legacy.assert_not_called()

    def test_single_descendant_keeps_its_parser_url_instead_of_folder_downlink(self):
        files = [{"id": "file-1", "name": "demo.exe", "size": 5, "directoryEntry": True,
                  "downloadUrl": "https://pan.example/v2/redirectUrl/file?token=keep%2Bme"}]
        with patch.object(RESOLVER, "_qaiu_request", return_value={"data": {"directLink": "123456", "fileInfo": {"fileType": "folder"}}}), \
                patch.object(RESOLVER, "_qaiu_folder_files", return_value=files):
            result = RESOLVER._qaiu_parse("https://cloud.189.cn/t/folder", api_key=self.qaiu_key, provider="tianyi")
        self.assertEqual(result[0]["downloadUrl"], "https://pan.example/v2/redirectUrl/file?token=keep%2Bme")

    def test_qaiu_missing_or_wrong_password_maps_to_explicit_error(self):
        self.assertEqual(RESOLVER._qaiu_error(500, {"msg": "这个分享需要提取码。请填写提取码后再解析。"}), "ACCESS_CODE_REQUIRED")
        self.assertEqual(RESOLVER._qaiu_error(500, {"msg": "提取码错误"}), "ACCESS_CODE_INVALID")

    def test_empty_directory_metadata_does_not_block_single_file_parser(self):
        self.assertEqual(RESOLVER._qaiu_error(500, {"msg": '解析文件列表为空: {"list":[]}'}), "QAIU_FILES_EMPTY")
        for provider in ("tianyi", "123pan", "lanzou", "xiaofeiji", "qaiu"):
            with self.subTest(provider=provider):
                calls = []
                def reply(path, *args, **kwargs):
                    calls.append(path)
                    if path == "/v2/linkInfo": return {"data": {}}
                    if path == "/v2/getFileList": raise RESOLVER.ProviderError("QAIU_FILES_EMPTY")
                    if path == "/json/parser":
                        return {"data": {"directLink": "https://cdn.example/file?sig=a%2Bb&keep=1",
                                         "fileInfo": {"fileName": "正确文件.exe", "size": 123}}}
                    self.fail("Unexpected endpoint: " + path)
                with patch.object(RESOLVER, "_qaiu_request", side_effect=reply):
                    files = RESOLVER._qaiu_parse("https://share.example/file?a=1&b=x%2By", "pw+d", self.qaiu_key, provider)
                self.assertEqual(files[0]["name"], "正确文件.exe")
                self.assertEqual(files[0]["size"], 123)
                self.assertEqual(files[0]["downloadUrl"], "https://cdn.example/file?sig=a%2Bb&keep=1")
                self.assertEqual(calls, ["/json/parser"])

    def test_single_file_empty_response_is_not_retried(self):
        calls = []
        def reply(path, *args, **kwargs):
            calls.append(path)
            if path == "/v2/linkInfo": return {"data": {}}
            raise RESOLVER.ProviderError("QAIU_FILES_EMPTY")
        with patch.object(RESOLVER, "_qaiu_request", side_effect=reply):
            with self.assertRaisesRegex(RESOLVER.ProviderError, "QAIU_FILES_EMPTY") as failure:
                RESOLVER._qaiu_parse("https://share.example/file", api_key=self.qaiu_key)
        self.assertEqual(failure.exception.endpoint_path, "/v2/getFileList")
        self.assertEqual(calls, ["/json/parser", "/v2/getFileList"])

    def test_all_aggregate_button_types_use_parser_result_then_signed_302_without_proxy(self):
        samples = {
            "tianyi": "https://cloud.189.cn/t/demo123456?x=a%2Bb&keep=1",
            "123pan": "https://www.123pan.com/s/demo123456?pwd=a%2Bb&keep=1",
            "lanzou": "https://www.ilanzou.com/s/demo123456?x=a%2Bb&keep=1",
            "xiaofeiji": "https://share.feijipan.com/s/demo123456?code=a%2Bb&keep=1",
            "weiyun": "https://share.weiyun.com/demo123456?x=a%2Bb&keep=1",
            "qaiu": "https://other.example/s/demo123456?x=a%2Bb&keep=1",
        }
        parser_url = "https://pan.vst76.cn/service-returned-302?apiKeySign=opaque%2Bvalue&keep=1"
        cdn_url = "https://download.example/file?sig=untouched%2Bvalue&keep=1"
        for provider, share_url in samples.items():
            with self.subTest(provider=provider):
                calls = []
                button = {"id": "btn-" + provider, "name": provider, "action": "cloud_resolve_download",
                          "cloudResolverLines": [{"shareUrl": share_url, "provider": provider,
                                                  "accessCodeEncrypted": RESOLVER._protect(APP, "pw+d#&")} ]}
                def reply(path, params, key, *args, **kwargs):
                    calls.append(path)
                    self.assertEqual(params, {"url": share_url, "pwd": "pw+d#&"})
                    if path == "/v2/linkInfo": return {"data": {}}
                    if path == "/v2/getFileList": raise RESOLVER.ProviderError("QAIU_FILES_EMPTY")
                    if path == "/json/parser":
                        return {"data": {"directLink": parser_url,
                                         "fileInfo": {"fileName": provider + " 正确文件.exe", "size": 123}}}
                    self.fail("Unexpected endpoint: " + path)
                redirected = urllib.error.HTTPError(parser_url, 302, "Found", {"Location": cdn_url}, io.BytesIO())
                with patch.object(RESOLVER, "_find_config_button", return_value=button), \
                        patch.object(RESOLVER, "_qaiu_request", side_effect=reply), \
                        patch.object(RESOLVER, "_qaiu_urlopen", side_effect=redirected) as opened:
                    status, payload = self.call("admin", "/api/cloud-resolver/button-download", "POST", {"buttonId": button["id"]})
                self.assertEqual(status, 200)
                self.assertEqual(len(payload["files"]), 1)
                file = payload["files"][0]
                self.assertEqual(file["url"], parser_url)
                self.assertEqual(file["name"], provider + " 正确文件.exe")
                self.assertEqual(file["size"], 123)
                self.assertEqual(calls, ["/json/parser"])
                self.assertEqual(opened.call_count, 0)
                self.assertNotIn("X-API-Key", file["headers"])
                self.assertNotIn("download-file", file["url"])
                self.assertFalse(file.get("browserOnly"))

    def test_link_info_auth_or_quota_failure_stops_before_other_endpoints(self):
        for code in ("QAIU_API_KEY_INVALID", "QAIU_QUOTA_EXHAUSTED", "ACCESS_CODE_INVALID"):
            with self.subTest(code=code):
                with patch.object(RESOLVER, "_qaiu_request", side_effect=RESOLVER.ProviderError(code)) as request:
                    with self.assertRaisesRegex(RESOLVER.ProviderError, code) as failure:
                        RESOLVER._qaiu_parse("https://share.example/file", api_key=self.qaiu_key)
                self.assertEqual(failure.exception.endpoint_path, "/json/parser")
                self.assertEqual([call.args[0] for call in request.call_args_list], ["/json/parser"])

    def test_busy_auth_password_and_quota_errors_do_not_trigger_parser_fallback(self):
        for code in ("QAIU_UPSTREAM_BUSY", "QAIU_API_KEY_INVALID", "QAIU_QUOTA_EXHAUSTED", "ACCESS_CODE_INVALID"):
            with self.subTest(code=code):
                calls = []
                def reply(path, *args, **kwargs):
                    calls.append(path)
                    if path == "/v2/linkInfo": return {"data": {}}
                    raise RESOLVER.ProviderError(code)
                with patch.object(RESOLVER, "_qaiu_request", side_effect=reply):
                    with self.assertRaisesRegex(RESOLVER.ProviderError, code):
                        RESOLVER._qaiu_parse("https://share.example/file", api_key=self.qaiu_key)
                self.assertEqual(calls, ["/json/parser"])

    def test_feiji_busy_error_is_explicit_and_does_not_switch_to_official_parser(self):
        self.assertEqual(RESOLVER._qaiu_error(500, {
            "msg": '小飞机网盘-fj: 解析异常: 转存文件失败: {"msg":"业务高峰期，请稍后尝试","code":-1}'
        }), "QAIU_UPSTREAM_BUSY")
        with patch.object(RESOLVER, "_qaiu_parse", side_effect=RESOLVER.ProviderError("QAIU_UPSTREAM_BUSY")), \
                patch.object(RESOLVER, "_feiji_parse") as official:
            with self.assertRaisesRegex(RESOLVER.ProviderError, "QAIU_UPSTREAM_BUSY"):
                RESOLVER._provider_parse("xiaofeiji", "https://share.feijipan.com/s/demo", api_key=self.qaiu_key)
        official.assert_not_called()

    def test_button_failure_identifies_button_provider_and_endpoint_without_secrets(self):
        button = {"id": "button-feiji", "name": "feiji", "action": "cloud_resolve_download",
                  "cloudResolverLines": [{"shareUrl": "https://share.feijipan.com/s/demo",
                                          "provider": "qaiu", "accessCodeEncrypted": RESOLVER._protect(APP, "private-code")} ]}
        failure = RESOLVER.ProviderError("QAIU_UPSTREAM_BUSY")
        failure.endpoint_path = "/json/parser"
        with patch.object(RESOLVER, "_find_config_button", return_value=button), \
                patch.object(RESOLVER, "_provider_parse_configured", side_effect=failure):
            status, payload = self.call("admin", "/api/cloud-resolver/button-download", "POST", {"buttonId": button["id"]})
        self.assertEqual(status, 502)
        self.assertEqual(payload["buttonId"], button["id"])
        self.assertIn("feiji：", payload["error"])
        self.assertIn("业务繁忙", payload["error"])
        self.assertEqual(payload["failures"], [{"provider": "qaiu", "code": "QAIU_UPSTREAM_BUSY", "endpoint": "/json/parser"}])
        for secret in (self.qaiu_key, "private-code", "apiKeySign"):
            self.assertNotIn(secret, json.dumps(payload))

    def test_302_auth_stays_on_configured_origin_and_preserves_target_signature(self):
        target = "https://cdn.example/file?sig=keep%2Bthis&part=1"
        redirected = urllib.error.HTTPError("https://pan.example/x/code", 302, "Found",
                                           {"Location": target}, io.BytesIO(b""))
        with patch.object(RESOLVER, "_qaiu_urlopen", side_effect=redirected) as opened:
            result = RESOLVER._qaiu_resolve_download_redirect("https://pan.example/x/code", self.qaiu_key, "https://pan.example")
        self.assertEqual(result, target)
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(opened.call_args.args[0].get_header("X-api-key"), self.qaiu_key)
        self.assertEqual(opened.call_args.args[0].full_url, "https://pan.example/x/code")
        self.assertFalse(opened.call_args.kwargs["follow_redirects"])
        with patch.object(RESOLVER, "_qaiu_urlopen") as opened:
            self.assertEqual(RESOLVER._qaiu_resolve_download_redirect(target, self.qaiu_key, "https://pan.example"), target)
            opened.assert_not_called()

    def test_302_resolution_rejects_html_and_redirect_loops(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.headers = {"Content-Type": "text/html; charset=utf-8"}
        with patch.object(RESOLVER, "_qaiu_urlopen", return_value=response):
            with self.assertRaisesRegex(RESOLVER.ProviderError, "QAIU_HTML_RESPONSE"):
                RESOLVER._qaiu_resolve_download_redirect("https://pan.example/p189/old", self.qaiu_key, "https://pan.example")
        response.read.assert_not_called()
        response.status = 302
        response.headers = {"Location": "/x/loop"}
        with patch.object(RESOLVER, "_qaiu_urlopen", return_value=response) as opened:
            with self.assertRaisesRegex(RESOLVER.ProviderError, "QAIU_REDIRECT_LOOP"):
                RESOLVER._qaiu_resolve_download_redirect("https://pan.example/x/loop", self.qaiu_key, "https://pan.example")
        self.assertEqual(opened.call_count, 1)

    def test_unlimited_global_daily_default_is_inherited_by_new_plans(self):
        status, settings = self.call("admin", "/api/admin/cloud-resolver/settings", "PATCH", {
            "settings": {"dailyParseLimit": -1},
        })
        self.assertEqual(status, 200)
        status, plan = self.call("admin", "/api/admin/cloud-resolver/plans", "POST", {
            "name": "不限量套餐", "parseQuota": -1,
        })
        self.assertEqual(status, 201)
        self.assertEqual(plan["parseQuota"], -1)
        self.assertEqual(plan["dailyParseLimit"], -1)

    def test_qaiu_request_sends_api_key_header_and_rejects_non_json(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.getcode.return_value = 200
        response.read.return_value = b'{"code":200,"data":{}}'
        with patch.object(RESOLVER, "_qaiu_urlopen", return_value=response) as urlopen:
            payload = RESOLVER._qaiu_request("/v2/linkInfo", {"url": "https://share.example/x"}, self.qaiu_key)
        self.assertEqual(payload["code"], 200)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://pan.vst76.cn/v2/linkInfo?url=https%3A%2F%2Fshare.example%2Fx")
        self.assertEqual(request.get_header("X-api-key"), self.qaiu_key)
        opener = MagicMock()
        opener.open.return_value = response
        with patch.object(RESOLVER.urllib.request, "build_opener", return_value=opener):
            RESOLVER._qaiu_request("/json/parser", {}, self.qaiu_key,
                                   api_base="http://127.0.0.1:6430")
        self.assertEqual(opener.open.call_args.args[0].full_url, "http://127.0.0.1:6430/json/parser")
        response.read.return_value = b"not-json"
        with patch.object(RESOLVER, "_qaiu_urlopen", return_value=response):
            with self.assertRaisesRegex(RESOLVER.ProviderError, "PROVIDER_BAD_RESPONSE"):
                RESOLVER._qaiu_request("/v2/linkInfo", {}, self.qaiu_key)

    def test_qaiu_https_connection_prefers_ipv4_then_falls_back_to_ipv6(self):
        ipv4_socket, ipv6_socket = Mock(), Mock()
        ipv4_socket.connect.side_effect = OSError("IPv4 route unavailable")
        resolver = RESOLVER.socket
        ipv4_info = [(resolver.AF_INET, resolver.SOCK_STREAM, 6, "", ("192.0.2.1", 443))]
        ipv6_info = [(resolver.AF_INET6, resolver.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0))]
        with patch.object(resolver, "getaddrinfo", side_effect=[ipv4_info, ipv6_info]) as getaddrinfo:
            with patch.object(resolver, "socket", side_effect=[ipv4_socket, ipv6_socket]) as create_socket:
                connected = RESOLVER._qaiu_create_connection_ipv4_first(("resolver.example", 443), timeout=4)

        self.assertIs(connected, ipv6_socket)
        self.assertEqual([call.args[2] for call in getaddrinfo.call_args_list], [resolver.AF_INET, resolver.AF_INET6])
        self.assertEqual([call.args[0] for call in create_socket.call_args_list], [resolver.AF_INET, resolver.AF_INET6])
        ipv4_socket.close.assert_called_once_with()
        ipv6_socket.connect.assert_called_once_with(("2001:db8::1", 443, 0, 0))

    def test_qaiu_https_connection_keeps_hostname_for_tls_sni(self):
        raw_socket = Mock()
        tls_socket = Mock()
        context = Mock()
        context.wrap_socket.return_value = tls_socket
        connection_type = RESOLVER._QaiuIPv4PreferredHTTPSConnection
        connection = connection_type("resolver.example", context=context)

        with patch.object(connection, "_create_connection", return_value=raw_socket):
            connection.connect()

        context.wrap_socket.assert_called_once_with(raw_socket, server_hostname="resolver.example")
        self.assertIs(connection.sock, tls_socket)

    def test_qaiu_directory_parse_recurses_and_keeps_safe_download_metadata(self):
        replies = {
            "https://share.example/root": {"data": [{
                "fileName": "安装包", "fileId": "dir-1", "fileType": "folder",
                "parserUrl": "https://pan.vst76.cn/v2/getFileList/folder-1?token=keep%2Bthis&sig=x%2Fy",
            }]},
            "https://pan.vst76.cn/v2/getFileList/folder-1?token=keep%2Bthis&sig=x%2Fy": {"data": [{
                "fileName": "setup.exe", "fileId": "file-1", "fileType": "exe",
                "size": "1234", "parserUrl": "https://pan.vst76.cn/v2/redirectUrl/x/file-1",
            }]},
        }
        with patch.object(RESOLVER, "_qaiu_request", side_effect=lambda path, params=None, api_key="", require_api_key=True: replies[params["url"] if path == "/v2/getFileList" else path]) as request:
            files = RESOLVER._qaiu_folder_files("https://share.example/root", "", self.qaiu_key,
                                                 "其他网盘", {"Referer": "https://share.example/"})
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["path"], "/安装包/setup.exe")
        self.assertEqual(files[0]["size"], 1234)
        self.assertEqual(files[0]["downloadUrl"], "https://pan.vst76.cn/v2/redirectUrl/x/file-1")
        self.assertEqual(files[0]["downloadHeaders"], {"Referer": "https://share.example/"})
        self.assertEqual(request.call_count, 2)

    def test_qaiu_directory_parse_uses_type_field_for_folders(self):
        replies = {
            "https://share.example/root": {"data": [{
                "fileName": "目录", "fileId": "dir-1", "type": "folder",
                "parserUrl": "https://pan.vst76.cn/v2/getFileList/folder-1?token=keep%2Bthis&sig=x%2Fy",
            }]},
            "https://pan.vst76.cn/v2/getFileList/folder-1?token=keep%2Bthis&sig=x%2Fy": {"data": [{
                "fileName": "setup.exe", "fileId": "file-1", "type": "file",
                "size": 1234, "parserUrl": "https://pan.vst76.cn/v2/redirectUrl/x/file-1",
            }]},
        }
        with patch.object(RESOLVER, "_qaiu_request", side_effect=lambda path, params=None, api_key="", require_api_key=True: replies[params["url"] if path == "/v2/getFileList" else path]) as request:
            files = RESOLVER._qaiu_folder_files("https://share.example/root", "", self.qaiu_key,
                                                 "其他网盘", {})
        self.assertEqual([item["path"] for item in files], ["/目录/setup.exe"])
        self.assertEqual(files[0]["downloadUrl"], "https://pan.vst76.cn/v2/redirectUrl/x/file-1")
        self.assertEqual(request.call_count, 2)

    def test_directory_follows_signed_child_url_verbatim_and_paginates(self):
        child = "https://pan.vst76.cn/v2/list/opaque%2Ffolder?apiKeySign=a%2Bb&keep=%23z"
        calls = []
        def reply(path, params, key, *args, **kwargs):
            calls.append((path, dict(params), key))
            if path == "/v2/getFileList":
                self.assertEqual(params, {"url": "https://share.example/root?a=1&b=%2B", "pwd": "p+&#"})
                return {"data": [{"fileId": "dir", "fileType": "folder", "fileName": "目录", "parserUrl": child}]}
            self.assertEqual(path, child)
            self.assertEqual(params, {} if len(calls) == 2 else {"pg": 2})
            page = params.get("pg", 1)
            return {"data": {"fileList": [{"fileId": "file" + str(page), "fileName": "setup" + str(page) + ".zip",
                "size": 5, "fileType": "zip", "parserUrl": "https://cdn.example/signed?sig=%2B" + str(page),
                "extParameters": {"downloadHeaders": {"Referer": "https://share.example/", "X-API-Key": "secret"}}}],
                "hasMore": page == 1, "page": page, "pageSize": 1}}
        with patch.object(RESOLVER, "_qaiu_request", side_effect=reply):
            files = RESOLVER._qaiu_folder_files("https://share.example/root?a=1&b=%2B", "p+&#", self.qaiu_key, "测试", {})
        self.assertEqual([f["path"] for f in files], ["/目录/setup1.zip", "/目录/setup2.zip"])
        self.assertTrue(all(f["downloadHeaders"] == {"Referer": "https://share.example/"} for f in files))
        self.assertEqual(len(calls), 3)

    def test_directory_external_child_is_blocked_before_sending_key(self):
        reply = {"data": [{"fileName": "目录", "fileType": "folder", "parserUrl": "https://other.example/private"}]}
        with patch.object(RESOLVER, "_qaiu_request", return_value=reply) as request:
            with self.assertRaisesRegex(RESOLVER.ProviderError, "QAIU_REDIRECT_BLOCKED"):
                RESOLVER._qaiu_folder_files("https://share.example/root", "", self.qaiu_key, "测试", {})
        self.assertEqual(request.call_count, 1)

    def test_qaiu_raw_documented_models_and_error_envelope(self):
        class Response(io.BytesIO):
            status = 200
            headers = {"Content-Type": "application/json"}
            def getcode(self): return self.status
        for body in ([{"fileName": "demo"}], {"directLink": "https://cdn.example/file", "fileInfo": {}},
                     {"fileList": [], "hasMore": False}):
            with self.subTest(body=body), patch.object(RESOLVER, "_qaiu_urlopen", return_value=Response(json.dumps(body).encode())):
                result = RESOLVER._qaiu_request("/json/parser", {}, self.qaiu_key)
            self.assertEqual(result["data"], body)
        with patch.object(RESOLVER, "_qaiu_urlopen", return_value=Response(b'{"code":500,"success":false,"directLink":"https://cdn.example/wrong"}')):
            with self.assertRaisesRegex(RESOLVER.ProviderError, "QAIU_PARSE_FAILED"):
                RESOLVER._qaiu_request("/json/parser", {}, self.qaiu_key)

    def test_qaiu_download_refresh_does_not_reuse_persisted_parser_url(self):
        source = {
            "id": "source-qaiu-refresh", "provider": "tianyi", "resolverType": "qaiu",
            "shareUrl": "https://cloud.189.cn/t/demo", "fileId": "file-1",
            "downloadUrl": "https://pan.vst76.cn/v2/redirectUrl/old-token",
            "backupUrl": "", "downloadHeaders": {}, "accessCodeEncrypted": "",
        }
        fresh = [{"id": "file-1", "downloadUrl": "https://pan.vst76.cn/v2/redirectUrl/new-token",
                  "backupUrl": "", "downloadHeaders": {}, "resolverType": "qaiu"}]
        with patch.object(RESOLVER, "_provider_parse", return_value=fresh) as parser, \
             patch.object(RESOLVER, "_qaiu_api_key", return_value=self.qaiu_key):
            result = APP._refresh_cloud_download_source(source, RESOLVER._load(APP), RESOLVER)
        parser.assert_called_once()
        self.assertEqual(result["downloadUrl"], "https://pan.vst76.cn/v2/redirectUrl/new-token")

    def test_xiaofeiji_unavailable_source_returns_permanent_download_error(self):
        self.grant("alice", ["xiaofeiji"])
        store = RESOLVER._load(APP)
        store["sources"].append({
            "id": "source-feiji-dead", "ownerUserId": "alice", "provider": "xiaofeiji",
            "shareUrl": "https://share.feijipan.com/s/demo123", "fileId": "file-1",
            "downloadUrl": "", "backupUrl": "", "enabled": True, "status": "draft",
        })
        RESOLVER._save(APP, store)
        with patch.object(RESOLVER, "_feiji_parse", return_value=[{"id": "file-1", "downloadUrl": ""}]):
            status, payload = self.call("alice", "/api/cloud-resolver/download-task", "POST", {"sourceId": "source-feiji-dead"})
        self.assertEqual(status, 201)
        self.assertEqual(payload["status"], "failed")


if __name__ == "__main__":
    unittest.main()
