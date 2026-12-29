"""MCP 도구 등록과 STDIO 전송 처리."""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging

import anyio
from mcp import types
from mcp.server import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from .tools import TOOL_SPECS, ToolService

INSTRUCTIONS = """고려대학교 도서관 개인 사용자용 도구입니다.
[응답 원칙]
- 항상 사용자가 사용하는 언어(한국어, 영어 등)에 맞춰 자연스럽고 일관되게 응답하세요.
- 사용자가 명시적으로 묻지 않는 한 내부 도구명(login·create_session·fetch_book_detail 등), 파라미터·필드명(cid·holding_id·pickup_location·pg_max 등), 에러 코드(AUTH_FAILED·NOT_CACHED·ACTION_UNCONFIRMED 등), 내부 구현 용어(HTML·캐시·엔드포인트 등)를 그대로 노출하지 말고 일상적인 표현으로 풀어서 설명하세요.
- 도서관·간편대출 수령처는 내부 코드(0002~0012 등) 대신 실제 장소명으로 안내하고 질문하세요.

[도구 사용 규칙]
- 검색 도구 9개, fetch_book_detail·get_book_detail, 열람실 공개 현황 도구(get_reading_rooms·get_room_seats)는 로그인 없이 사용할 수 있습니다.
- get_book_detail은 먼저 검색·목록 도구로 조회해 서버 캐시에 기록된 cid를 fetch_book_detail로 적재한 뒤 조회하며, 서버 재시작 후에는 다시 검색해야 합니다.
- get_reading_rooms와 get_room_seats는 공개 좌석 현황 조회 전용입니다. 빈자리를 감시하기 위한 반복 폴링이나 대량 자동 호출을 하지 마세요.
- 로그인이 필요한 도서관 도구(대출·연장·도서예약·간편대출·개인공지)를 사용하기 전에 먼저 login으로 SSO 로그인을 수행한 뒤, create_session(site='library')으로 도서관 세션을 명시적으로 생성하세요.
- 도서 예약 신청·취소, 간편대출 신청·취소, 대출 연장은 비멱등·실제 서비스 반영 작업입니다. 실행 전 대상 도서·수령처 등 핵심 내용을 사용자 의사와 대조해 확인하고, 대량 자동 호출·반복 폴링·오류 시 자동 재시도를 하지 말고 각각 get_book_reservations·get_simple_loans·get_loans로 상태를 확인하세요.
- request_simple_loan의 pickup_location은 수령처 코드(0002·0003·0005·0006·0012)를 정확히 지정하세요.
- login은 서버에 이미 설정된 자격 증명을 사용합니다. 사용자에게 비밀번호를 채팅에 입력하도록 요구하지 마세요.
- 모든 도구는 {ok, data, error}를 반환합니다. ok=false이면 error.code와 message를 확인하세요.
- 연장의 data.success는 서버 응답이며 도서별 변경은 data.items의 status로 확인하세요. 일괄 연장은 사용자가 일괄 처리를 원할 때만 사용하세요.
- 대출 목록은 첫 30권만 제공하며 30권 초과 시 연장을 중단합니다.
"""


def create_server() -> Server:
    @asynccontextmanager
    async def lifespan(server):
        service = ToolService()
        try:
            yield service
        finally:
            # STDIO 연결 취소 중에도 HTTP 클라이언트와 쿠키를 정리한다.
            with anyio.CancelScope(shield=True):
                await service.close()

    async def list_tools(ctx: ServerRequestContext, params) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[
            types.Tool(
                name=spec.name,
                description=spec.description,
                input_schema=spec.input_model.model_json_schema(),
                output_schema=spec.reply_model.model_json_schema(),
                annotations=types.ToolAnnotations(
                    read_only_hint=spec.read_only,
                    destructive_hint=spec.destructive,
                    idempotent_hint=spec.read_only,
                    open_world_hint=True,
                ),
            )
            for spec in TOOL_SPECS
        ])

    async def call_tool(ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
        reply, media = await ctx.lifespan_context.invoke(params.name, params.arguments)
        payload = reply.model_dump(mode="json")
        content: list[types.TextContent | types.ImageContent] = [
            types.TextContent(type="text", text=reply.model_dump_json(exclude_none=True))
        ]
        for mime_type, b64_data in media:
            content.append(types.ImageContent(type="image", data=b64_data, mime_type=mime_type))
        return types.CallToolResult(
            is_error=not reply.ok,
            structured_content=payload,
            content=content,
        )

    return Server(
        "ku-library", version="0.1.0", instructions=INSTRUCTIONS,
        lifespan=lifespan, on_list_tools=list_tools, on_call_tool=call_tool,
    )


async def main() -> None:
    server = create_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def run() -> None:
    """STDIO MCP 서버를 실행한다(`ku-library-mcp` CLI 진입점)."""
    logging.basicConfig(level=logging.WARNING)
    anyio.run(main)
