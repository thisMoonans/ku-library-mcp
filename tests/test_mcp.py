"""MCP 도구 계약, 에러 매핑, 동시성 및 STDIO 핸드셰이크 오프라인 단위 테스트."""

from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

from ku_library import KULibraryLoanError, KUSession
from mcp_server.tools import TOOL_SPECS, ToolService

ROOT = Path(__file__).resolve().parent.parent


class MCPContractTests(unittest.TestCase):
    def test_tool_specs_handlers_and_schemas_in_sync(self) -> None:
        names = [spec.name for spec in TOOL_SPECS]
        self.assertEqual(len(names), 27)
        self.assertEqual(set(names), set(ToolService._HANDLERS.keys()))
        self.assertEqual(
            {spec.name for spec in TOOL_SPECS if spec.destructive},
            {"cancel_book_reservation", "cancel_simple_loan"},
        )
        for spec in TOOL_SPECS:
            self.assertIsInstance(spec.input_model.model_json_schema(), dict)
            reply_schema = spec.reply_model.model_json_schema()
            self.assertIn("RATE_LIMITED", json.dumps(reply_schema))


class ToolServiceBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.service = ToolService()

    async def asyncTearDown(self) -> None:
        KUSession.host_lock("library.korea.ac.kr").reset()
        KUSession.host_lock("librsv.korea.ac.kr").reset()
        await self.service.close()

    async def test_unknown_tool_and_invalid_argument(self) -> None:
        reply, _ = await self.service.invoke("nonexistent_tool", {})
        self.assertFalse(reply.ok)
        self.assertEqual(reply.error.code, "UNKNOWN_TOOL")

        bad, _ = await self.service.invoke("search_books", {})
        self.assertFalse(bad.ok)
        self.assertEqual(bad.error.code, "INVALID_ARGUMENT")

        extra, _ = await self.service.invoke("get_session_status", {"unexpected": 1})
        self.assertFalse(extra.ok)
        self.assertEqual(extra.error.code, "INVALID_ARGUMENT")

    async def test_auth_required_and_not_cached_errors(self) -> None:
        unauth, _ = await self.service.invoke("get_loans", {})
        self.assertFalse(unauth.ok)
        self.assertEqual(unauth.error.code, "AUTH_FAILED")

        not_cached, _ = await self.service.invoke("get_book_detail", {"cid": "99999", "fields": ["기본정보"]})
        self.assertFalse(not_cached.ok)
        self.assertEqual(not_cached.error.code, "NOT_CACHED")

    async def test_rate_limited_and_submitted_error_mapping(self) -> None:
        lock = KUSession.host_lock("library.korea.ac.kr")
        now = time.monotonic()
        lock._timestamps.extend([now] * lock.max_calls)
        lock._last_call_at = now

        limited, _ = await self.service.invoke("search_books", {"query": "python"})
        self.assertFalse(limited.ok)
        self.assertEqual(limited.error.code, "RATE_LIMITED")
        self.assertTrue(limited.error.retryable)
        self.assertFalse(limited.error.submitted)

        async def fail_submitted(*, registration_number=None, renew_all=False):
            raise KULibraryLoanError("unconfirmed", submitted=True)

        self.service._library.loans.renew_loans = fail_submitted
        unconfirmed, _ = await self.service.invoke("renew_loan", {"registration_number": "EM0001"})
        self.assertFalse(unconfirmed.ok)
        self.assertEqual(unconfirmed.error.code, "ACTION_UNCONFIRMED")
        self.assertTrue(unconfirmed.error.submitted)

    async def test_reading_room_runs_concurrently_with_library_lock(self) -> None:
        ran_while_locked = False

        async def stub_rooms(*, library_code=None):
            nonlocal ran_while_locked
            ran_while_locked = self.service._lock.locked()
            return {"libraries": []}

        self.service._library.reading_rooms.get_reading_rooms = stub_rooms
        async with self.service._lock:
            reply, media = await self.service.invoke("get_reading_rooms", {})
        self.assertTrue(reply.ok)
        self.assertEqual(media, [])
        self.assertTrue(ran_while_locked)


class StdioHandshakeTests(unittest.TestCase):
    def test_stdio_initialize_and_list_tools(self) -> None:
        payload = "\n".join([
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "unit-test", "version": "0.1"},
                },
            }),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        ]) + "\n"
        proc = subprocess.Popen(
            [sys.executable, "-B", "-u", "-m", "mcp_server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            cwd=str(ROOT),
        )
        try:
            stdout, stderr = proc.communicate(payload, timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            self.fail("STDIO MCP 서버 응답 시간이 초과되었습니다.")
        self.assertEqual(proc.returncode, 0, msg=stderr)
        responses = [json.loads(line) for line in stdout.splitlines() if line.strip()]
        by_id = {resp["id"]: resp for resp in responses if "id" in resp}
        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "ku-library")
        self.assertEqual(len(by_id[2]["result"]["tools"]), 27)


if __name__ == "__main__":
    unittest.main()
