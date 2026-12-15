"""Hermetic tests for the fs-crawler broker adapter's dispatch table.

adapter.py used to be one 18-branch function (Sonar python:S3776). It now maps
each broker operation to a small handler in OPERATION_HANDLERS. These tests pin
the contract that refactor has to keep:

- every operation maps to the same fs-crawler method, URL and params
- missing required params (fileId / rule / ruleId) still surface as the
  "Unexpected error: 400: ..." BrokerResponse the endpoint produced before
- upstream >=400 bodies still become "FS Crawler error: ..."
- httpx timeouts and request errors still become their documented messages
- health and root report the configured upstream URL

No network: httpx.AsyncClient is replaced with a recorder for the duration of
each test, so the TestClient talks to the fake and nothing else.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi.testclient import TestClient

ADAPTER_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADAPTER_DIR))

import adapter  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, data=None, json_error=None):
        self.status_code = status_code
        self._data = {} if data is None else data
        self._json_error = json_error

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._data


class FakeAsyncClient:
    """Records every outbound call and returns queued responses/exceptions."""

    def __init__(self, *_args, **_kwargs):
        self.calls = []
        self.responses = []
        self.exception = None
        self.timeout = None

    # -- queueing ---------------------------------------------------------
    def queue(self, response):
        self.responses.append(response)
        return self

    def fail_with(self, exc):
        self.exception = exc
        return self

    # -- the bits the adapter and startup use -----------------------------
    def _record(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if self.exception is not None:
            raise self.exception
        if self.responses:
            return self.responses.pop(0)
        return FakeResponse(200, {})

    async def get(self, url, **kwargs):
        return self._record("GET", url, **kwargs)

    async def post(self, url, **kwargs):
        return self._record("POST", url, **kwargs)

    async def delete(self, url, **kwargs):
        return self._record("DELETE", url, **kwargs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class AdapterTestBase(unittest.TestCase):
    def setUp(self):
        self.fake = FakeAsyncClient()
        patcher = mock.patch.object(
            adapter.httpx, "AsyncClient", lambda *a, **k: self.fake
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # The lifespan startup registers with the host server; enter the
        # client first, then forget that call so assertions see only broker
        # traffic.
        self.client = TestClient(adapter.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.fake.calls.clear()
        self.fake.responses.clear()

    def execute(self, operation, params=None):
        payload = {"operation": operation, "params": params or {}}
        response = self.client.post("/api/broker/execute", json=payload)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def last_call(self):
        self.assertTrue(self.fake.calls, "adapter made no upstream call")
        return self.fake.calls[-1]


class OperationMappingTest(AdapterTestBase):
    """One case per entry in OPERATION_HANDLERS."""

    def test_group_stays_in_sync_with_the_table(self):
        operations = {
            "startScan", "getScanStatus", "searchFiles", "getFileMetadata",
            "getStatistics", "getDuplicates", "detectDuplicates", "listRules",
            "createRule", "deleteRule", "resolveDuplicates",
        }
        self.assertEqual(set(adapter.OPERATION_HANDLERS), operations)

    def test_start_scan_forwards_path(self):
        self.fake.queue(FakeResponse(200, {"scan_id": "s1"}))
        body = self.execute("startScan", {"path": "/volume1/media"})
        call = self.last_call()
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], f"{adapter.FS_CRAWLER_URL}/scan/start")
        self.assertEqual(call["params"], {"path": "/volume1/media"})
        self.assertEqual(body, {"success": True, "data": {"scan_id": "s1"}, "error": None})

    def test_start_scan_without_path_sends_no_params(self):
        self.fake.queue(FakeResponse(200, {}))
        self.execute("startScan", {})
        self.assertEqual(self.last_call()["params"], {})

    def test_get_scan_status(self):
        self.fake.queue(FakeResponse(200, {"status": "running"}))
        body = self.execute("getScanStatus")
        call = self.last_call()
        self.assertEqual(call["method"], "GET")
        self.assertEqual(call["url"], f"{adapter.FS_CRAWLER_URL}/scan/status")
        self.assertEqual(body["data"], {"status": "running"})

    def test_search_files_maps_camel_case_and_drops_none(self):
        self.fake.queue(FakeResponse(200, {"files": []}))
        self.execute("searchFiles", {"query": "holiday", "limit": 10})
        call = self.last_call()
        self.assertEqual(call["method"], "GET")
        self.assertEqual(call["url"], f"{adapter.FS_CRAWLER_URL}/search")
        self.assertEqual(call["params"], {"q": "holiday", "limit": 10, "offset": 0})

    def test_search_files_applies_defaults(self):
        self.fake.queue(FakeResponse(200, {}))
        self.execute("searchFiles", {})
        self.assertEqual(self.last_call()["params"], {"limit": 50, "offset": 0})

    def test_get_file_metadata(self):
        self.fake.queue(FakeResponse(200, {"id": "f1"}))
        self.execute("getFileMetadata", {"fileId": "f1"})
        call = self.last_call()
        self.assertEqual(call["method"], "GET")
        self.assertEqual(call["url"], f"{adapter.FS_CRAWLER_URL}/files/f1")

    def test_get_statistics(self):
        self.fake.queue(FakeResponse(200, {"total": 3}))
        self.execute("getStatistics")
        call = self.last_call()
        self.assertEqual(call["method"], "GET")
        self.assertEqual(call["url"], f"{adapter.FS_CRAWLER_URL}/stats")

    def test_get_duplicates_uses_defaults(self):
        self.fake.queue(FakeResponse(200, {"groups": []}))
        self.execute("getDuplicates")
        call = self.last_call()
        self.assertEqual(call["url"], f"{adapter.FS_CRAWLER_URL}/duplicates/groups")
        self.assertEqual(call["params"], {"method": "fingerprint", "limit": 50})

    def test_get_duplicates_forwards_method(self):
        self.fake.queue(FakeResponse(200, {}))
        self.execute("getDuplicates", {"method": "content_hash", "limit": 5})
        self.assertEqual(
            self.last_call()["params"], {"method": "content_hash", "limit": 5}
        )

    def test_detect_duplicates_defaults_to_no_auto_mark(self):
        self.fake.queue(FakeResponse(200, {}))
        self.execute("detectDuplicates")
        call = self.last_call()
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], f"{adapter.FS_CRAWLER_URL}/duplicates/detect")
        self.assertEqual(call["params"], {"auto_mark": False})

    def test_detect_duplicates_forwards_auto_mark(self):
        self.fake.queue(FakeResponse(200, {}))
        self.execute("detectDuplicates", {"autoMark": True})
        self.assertEqual(self.last_call()["params"], {"auto_mark": True})

    def test_list_rules_defaults_to_enabled_only(self):
        self.fake.queue(FakeResponse(200, []))
        body = self.execute("listRules")
        call = self.last_call()
        self.assertEqual(call["url"], f"{adapter.FS_CRAWLER_URL}/rules")
        self.assertEqual(call["params"], {"enabled_only": True})
        self.assertEqual(body["data"], [])

    def test_list_rules_forwards_enabled_only(self):
        self.fake.queue(FakeResponse(200, []))
        self.execute("listRules", {"enabledOnly": False})
        self.assertEqual(self.last_call()["params"], {"enabled_only": False})

    def test_create_rule_posts_rule_document(self):
        rule = {"name": "large-audio", "action": "flag"}
        self.fake.queue(FakeResponse(201, {"id": "r1"}))
        self.execute("createRule", {"rule": rule})
        call = self.last_call()
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], f"{adapter.FS_CRAWLER_URL}/rules")
        self.assertEqual(call["json"], rule)

    def test_delete_rule(self):
        self.fake.queue(FakeResponse(200, {"deleted": True}))
        self.execute("deleteRule", {"ruleId": "r1"})
        call = self.last_call()
        self.assertEqual(call["method"], "DELETE")
        self.assertEqual(call["url"], f"{adapter.FS_CRAWLER_URL}/rules/r1")

    def test_resolve_duplicates_defaults_to_dry_run(self):
        self.fake.queue(FakeResponse(200, {"resolved": 0}))
        self.execute("resolveDuplicates")
        call = self.last_call()
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], f"{adapter.FS_CRAWLER_URL}/duplicates/resolve")
        self.assertEqual(call["params"], {"dry_run": True, "batch_size": 50})

    def test_resolve_duplicates_forwards_overrides(self):
        self.fake.queue(FakeResponse(200, {}))
        self.execute("resolveDuplicates", {"dryRun": False, "batchSize": 5})
        self.assertEqual(self.last_call()["params"], {"dry_run": False, "batch_size": 5})


class ErrorPathTest(AdapterTestBase):
    def test_unknown_operation_makes_no_call(self):
        body = self.execute("noSuchOperation")
        self.assertFalse(body["success"])
        self.assertEqual(body["error"], "Unknown operation: noSuchOperation")
        self.assertEqual(self.fake.calls, [])

    def _missing_param(self, operation, detail):
        body = self.execute(operation)
        self.assertFalse(body["success"])
        self.assertIn(detail, body["error"])
        self.assertIn("400", body["error"])
        self.assertEqual(self.fake.calls, [])

    def test_get_file_metadata_requires_file_id(self):
        self._missing_param("getFileMetadata", "fileId is required")

    def test_create_rule_requires_rule_document(self):
        self._missing_param("createRule", "rule data is required")

    def test_delete_rule_requires_rule_id(self):
        self._missing_param("deleteRule", "ruleId is required")

    def test_upstream_error_uses_detail(self):
        self.fake.queue(FakeResponse(404, {"detail": "File not found"}))
        body = self.execute("getFileMetadata", {"fileId": "gone"})
        self.assertFalse(body["success"])
        self.assertEqual(body["error"], "FS Crawler error: File not found")

    def test_upstream_error_without_detail_is_unknown(self):
        self.fake.queue(FakeResponse(500, {"message": "boom"}))
        body = self.execute("getStatistics")
        self.assertEqual(body["error"], "FS Crawler error: Unknown error")

    def test_timeout_is_reported(self):
        self.fake.fail_with(httpx.TimeoutException("slow"))
        body = self.execute("getStatistics")
        self.assertFalse(body["success"])
        self.assertEqual(body["error"], "Operation timed out")

    def test_request_error_is_reported(self):
        self.fake.fail_with(httpx.ConnectError("refused"))
        body = self.execute("getStatistics")
        self.assertFalse(body["success"])
        self.assertEqual(body["error"], "Failed to connect to fs-crawler: refused")


class AdapterEndpointTest(AdapterTestBase):
    def test_health_when_upstream_healthy(self):
        self.fake.queue(FakeResponse(200, {}))
        body = self.client.get("/health").json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["fs_crawler"], "healthy")
        self.assertEqual(body["fs_crawler_url"], adapter.FS_CRAWLER_URL)

    def test_health_when_upstream_errors(self):
        self.fake.queue(FakeResponse(503, {}))
        body = self.client.get("/health").json()
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["fs_crawler"], "unreachable")

    def test_health_when_upstream_unreachable(self):
        self.fake.fail_with(httpx.ConnectError("down"))
        body = self.client.get("/health").json()
        self.assertEqual(body["status"], "degraded")

    def test_root_lists_every_operation(self):
        body = self.client.get("/").json()
        self.assertEqual(body["service"], "FS Crawler Broker Adapter")
        self.assertEqual(set(body["operations"]), set(adapter.OPERATION_HANDLERS))

    def test_startup_survives_registration_failure(self):
        self.fake.fail_with(httpx.ConnectError("registry down"))
        with TestClient(adapter.app) as client:
            # Startup logged the failure instead of aborting the app.
            self.assertEqual(client.get("/").status_code, 200)

    def test_startup_registers_with_host_server(self):
        # The client in setUp already ran the lifespan hook; rebuild one with a
        # fresh recorder so the registration call is visible.
        self.fake.calls.clear()
        with TestClient(adapter.app):
            pass
        registration_calls = [
            call for call in self.fake.calls
            if call["url"] == f"{adapter.HOST_SERVER_URL}/api/v1/registry/register"
        ]
        self.assertEqual(len(registration_calls), 1)
        payload = registration_calls[0]["json"]
        self.assertEqual(payload["serviceName"], "fsCrawlerService")
        self.assertEqual(payload["port"], adapter.ADAPTER_PORT)


if __name__ == "__main__":
    unittest.main()
