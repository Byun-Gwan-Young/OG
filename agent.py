"""
오피스지니 에이전트: LLM API(Gemini, OpenAI 호환) + MCP(stdio) 연결 모듈
==================================================

app.py(Streamlit)는 이 파일의 두 클래스만 사용한다.

    agent = OfficeGenieAgent()                     # 앱 전체에서 1개 (st.cache_resource)
    chat  = agent.new_session("bridgesoft", "EMP001")  # 사용자 세션마다 1개 (st.session_state)
    result = chat.send("점심 식대 한도랑 내 남은 연차 며칠이야?")

반환 형식과 에러 코드는 docs/ui_contract.md 참고.

[구조]
- OfficeGenieAgent: mcp_server.py를 stdio 하위 프로세스로 띄우고 연결을 유지한다.
  Streamlit은 동기 코드라서, 내부에 asyncio 루프 스레드를 하나 두고 동기 메서드로 감싼다.
- ChatSession: 대화 기록, 선택된 회사·사번, 확인 대기 중인 티켓을 가진다.

[보안]
- LLM에게는 LLM_TOOLS 6개만, company_id·employee_id·confirmed 인자를 뺀 스키마로 보여준다.
- 툴 호출 시 세션 값을 서버로 주입하고, 티켓은 항상 confirmed=False(미리보기)로만 부른다.
  실제 접수는 사용자가 확정 버튼을 누르거나 "네"라고 답했을 때 confirm_ticket()으로만 진행한다.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import concurrent.futures
import copy
import json
import logging
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from fastmcp import Client
from fastmcp.client.transports import PythonStdioTransport

BASE_DIR = Path(__file__).resolve().parent
GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_MODEL = os.environ.get("LLM_MODEL", "").strip() or "gemini-3.8-flash"
# Gemini 생각 수준(OpenAI 호환 reasoning_effort). none | minimal | low | medium | high.
# 3.8 Flash 기본값(medium)은 툴을 여러 번 부르면 응답 시간 제한을 넘길 수 있어 low로 보낸다.
THINKING_LEVEL = os.environ.get("OFFICEGENIE_THINKING_LEVEL", "low").strip().lower()
REASONING_EFFORTS = {"none", "minimal", "low", "medium", "high"}
MAX_INPUT_CHARS = 500
MAX_TOOL_ROUNDS = 6
KST = timezone(timedelta(hours=9))
LLM_TIMEOUT_SEC = int(os.environ.get("OFFICEGENIE_LLM_TIMEOUT", "30"))
log = logging.getLogger("officegenie")


class LLMAPIError(RuntimeError):
    """Safe, credential-redacted error returned by the configured LLM API."""

    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        super().__init__(f"HTTP {status_code}: {message}")


def _redact_api_secret(text: str, secret: str | None) -> str:
    if secret:
        text = text.replace(secret, "[REDACTED]")
    text = re.sub(
        r"(?i)(authorization|api[_ -]?key|x-api-key|x-goog-api-key)(\s*[:=]\s*)(?:bearer\s+)?([^\s,;\"']+)",
        r"\1\2[REDACTED]",
        text,
    )
    text = re.sub(r"(?i)bearer\s+[^\s,;\"']+", "Bearer [REDACTED]", text)
    text = re.sub(r"\bAIza[0-9A-Za-z_-]{20,}\b", "[REDACTED]", text)
    return " ".join(text.split())[:500]


def _provider_error_message(response_body: bytes, secret: str | None) -> str:
    message = "Request failed."
    try:
        body = json.loads(response_body.decode("utf-8"))
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            message = str(error.get("message") or error.get("code") or message)
        elif isinstance(error, str):
            message = error
        elif isinstance(body, dict) and body.get("message"):
            message = str(body["message"])
        elif response_body:
            message = response_body.decode("utf-8", errors="replace")
    except (UnicodeDecodeError, json.JSONDecodeError):
        if response_body:
            message = response_body.decode("utf-8", errors="replace")
    return _redact_api_secret(message, secret)


def _thought_signature_from_tool_call(tool_call: dict) -> bytes | None:
    """Gemini OpenAI 호환 응답의 tool_calls[].extra_content.google.thought_signature."""
    extra = tool_call.get("extra_content")
    google = extra.get("google") if isinstance(extra, dict) else None
    raw = google.get("thought_signature") if isinstance(google, dict) else None
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return base64.b64decode(raw, validate=True)
    except (ValueError, binascii.Error):
        return None


def _openai_messages(contents: list, system: str) -> list[dict]:
    """Convert the existing Gemini-style session history to OpenAI chat messages."""
    messages: list[dict] = []
    if system:
        messages.append({"role": "system", "content": system})

    for content in contents:
        role = "assistant" if getattr(content, "role", "user") == "model" else "user"
        text_parts: list[str] = []
        tool_calls: list[dict] = []
        tool_responses: list[dict] = []

        for part in getattr(content, "parts", []) or []:
            text = getattr(part, "text", None)
            if text:
                text_parts.append(str(text))

            function_call = getattr(part, "function_call", None)
            if function_call:
                args = getattr(function_call, "args", None) or {}
                call_id = (
                    getattr(function_call, "id", None) or f"call_{len(tool_calls)}"
                )
                tool_call = {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": getattr(function_call, "name", ""),
                        "arguments": json.dumps(dict(args), ensure_ascii=False),
                    },
                }
                signature = getattr(part, "thought_signature", None)
                if signature:
                    # Gemini 3는 툴 호출 턴의 생각 서명을 그대로 돌려받아야 한다.
                    tool_call["extra_content"] = {
                        "google": {
                            "thought_signature": base64.b64encode(signature).decode(
                                "ascii"
                            )
                        }
                    }
                tool_calls.append(tool_call)

            function_response = getattr(part, "function_response", None)
            if function_response:
                response_data = getattr(function_response, "response", None) or {}
                tool_responses.append(
                    {
                        "role": "tool",
                        "tool_call_id": getattr(function_response, "id", None) or "",
                        "name": getattr(function_response, "name", None) or "",
                        "content": json.dumps(
                            response_data, ensure_ascii=False, default=str
                        ),
                    }
                )

        if role == "assistant":
            message: dict = {
                "role": "assistant",
                "content": "\n".join(text_parts) or None,
            }
            if tool_calls:
                message["tool_calls"] = tool_calls
            if message["content"] is not None or tool_calls:
                messages.append(message)
        else:
            if text_parts:
                messages.append({"role": "user", "content": "\n".join(text_parts)})
            messages.extend(tool_responses)

    return messages


LLM_TOOLS = {
    "search_policy",
    "get_employee_info",
    "get_office_location",
    "get_handover_doc",
    "create_support_ticket",
    "get_my_tickets",
}
HIDDEN_ARGS = {"company_id", "employee_id", "confirmed"}

UI_MSG = {
    "INPUT_EMPTY": "질문을 입력해 주세요.",
    "INPUT_TOO_LONG": f"질문은 {MAX_INPUT_CHARS}자 이내로 입력해 주세요.",
    "SERVER_UNAVAILABLE": "사내 시스템 연결이 일시적으로 원활하지 않습니다. 잠시 후 다시 시도해 주세요.",
    "LLM_UNAVAILABLE": "AI 응답 서비스에 일시적으로 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.",
    "NO_PENDING": "확인을 기다리는 신청이 없습니다.",
    "CANCELLED": "신청을 취소했습니다. 티켓은 발급되지 않았습니다.",
}

# 짧은 확인/취소 답만 인식한다 ("네트워크 규정"처럼 '네'로 시작하는 질문은 해당 없음)
_TAIL = r"\s*(요|주세요|줘|해 ?줘|할게요?|해 ?주세요)?\s*[.!~]*\s*$"
_YES = re.compile(r"^\s*(네|넵|예|응|ㅇㅇ|좋아|그래|맞아|확정|접수|진행|신청)" + _TAIL)
_NO = re.compile(r"^\s*(아니|아니요|아뇨|취소|그만|안 ?할래|됐어)" + _TAIL)


def _system_prompt(company: str, me: dict) -> str:
    today = datetime.now(KST).strftime("%Y-%m-%d")
    return f"""너는 {company}의 사내 온보딩 도우미 '오피스지니'다. 오늘은 {today}.
현재 사용자: {me.get("name")} ({me.get("department")}, {me.get("position")}).

[원칙]
1. 회사 정보는 반드시 툴 결과로만 답한다. 툴 결과에 없는 내용은 추측하거나 지어내지 않는다.
2. 툴 결과의 ok가 false이면 message 문구를 그대로 사용자에게 전달하고, 다른 정보를 덧붙여 추측하지 않는다.
3. 다른 직원의 정보나 다른 부서 문서를 요청받으면 직접 거절하지 말고, 해당 툴에 target 또는 department를 넣어 호출해 서버 판단을 따른다.
4. 한 질문에 여러 주제가 있으면 필요한 툴을 모두 호출한 뒤 한 번에 답한다.

[툴 선택]
- 회사 규칙·기준·한도·절차 → search_policy (query는 주제만 짧게)
- 본인 잔여 연차·부서·직급 → get_employee_info
- 장소 위치 → get_office_location (place는 장소 이름만)
- 인수인계서·1주 차 할 일 → get_handover_doc
- 본인이 이미 신청한 건의 상태·진행 상황 → get_my_tickets
  지급 예정일은 결과의 scheduled_date가 있을 때만 그 날짜로 안내한다. null이면 "아직 지급 예정일이 정해지지 않았다"고
  말하고 날짜를 추측하거나 지어내지 않는다. 상태 이름(접수완료·검토중·승인·지급완료·반려)은 결과 그대로 쓴다.
- 비품·계정 신청 → create_support_ticket. 결과가 NEEDS_CONFIRMATION이면 신청 요약(품목, 수량, 목적, 경고)을 보여주고
  "접수할까요? 화면의 [접수 확정] 버튼을 누르거나 '네'라고 답해 주세요."라고 안내한다. 접수 완료라고 말하지 않는다.
  REJECTED이면 message를 전달하고, 허용 품목(allowed_items)이 있으면 함께 안내한다.

[답변 형식]
- 규정 답변: 아래 세 단락을 이 순서로 쓴다.
  **핵심 요약**: 한두 문장
  **상세 기준**: 조건·예외를 짧은 목록으로
  **근거 조항**: 툴 결과의 citation (여러 개면 모두)
  is_reference_only가 true인 조항은 "회사 자체 규정이 아닌 표준취업규칙 참고 조문"이라고 밝힌다.
- 본인 정보(연차 등)는 규정 답변과 별도로 한두 줄로 덧붙인다. 연차는 "잔여 N일 (부여 N일, 사용 N일, 기준일)" 형식.
- 인수인계서: **핵심 담당 업무** / **사용 툴** / **1주 차 할 일** 순서로 요약하고, notes가 있으면 '주의사항'으로 덧붙인다.
- 장소: "건물 N층 구역" + 안내 문구. 출입 제한(access)이 있으면 함께 알린다.
- 한국어 존댓말, 간결하게. 사번·내부 코드(company_id 등)는 사용자에게 언급하지 않는다.
"""


def _strip_schema(schema: dict) -> dict:
    """LLM에게 보여줄 스키마에서 세션 인자를 제거한다."""
    s = copy.deepcopy(schema or {"type": "object", "properties": {}})
    props = s.get("properties", {})
    for key in HIDDEN_ARGS:
        props.pop(key, None)
    if "required" in s:
        s["required"] = [r for r in s["required"] if r not in HIDDEN_ARGS]
        if not s["required"]:
            s.pop("required")
    s.pop("additionalProperties", None)
    return s


@dataclass
class ChatResult:
    ok: bool
    code: str
    reply: str
    tool_calls: list[dict] = field(default_factory=list)
    pending_ticket: dict | None = None
    tickets_changed: bool = False
    ticket: dict | None = None
    debug: str | None = None  # 개발용: LLM 오류 원인 (화면에는 표시하지 않아도 됨)

    def to_dict(self) -> dict:
        return self.__dict__.copy()


class ServerUnavailable(Exception):
    pass


# ---------------------------------------------------------------------------
# OfficeGenieAgent: MCP 연결 + LLM 클라이언트 (앱 전체 공유)
# ---------------------------------------------------------------------------


class OfficeGenieAgent:
    def __init__(
        self,
        server_path: str | Path = BASE_DIR / "mcp_server.py",
        model: str = DEFAULT_MODEL,
        api_key: str | None = None,
        base_url: str | None = None,
        data_root: str | Path | None = None,
        llm: Any = None,
    ):
        self.server_path = Path(server_path)
        self.model = model
        self._env = dict(os.environ)
        # LLM credentials belong only to this server-side HTTP client. Do not
        # forward them to the separate MCP subprocess, which does not need them.
        for credential_name in (
            "LLM_API_KEY",
            "LLM_BASE_URL",
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
        ):
            self._env.pop(credential_name, None)
        if data_root:
            self._env["OFFICEGENIE_DATA_ROOT"] = str(data_root)
        # Gemini 키는 LLM_API_KEY 또는 GEMINI_API_KEY 중 하나로 받는다.
        self._api_key = (
            api_key
            or os.environ.get("LLM_API_KEY")
            or os.environ.get("GEMINI_API_KEY")
        )
        self.base_url = (
            base_url or os.environ.get("LLM_BASE_URL", "") or GEMINI_OPENAI_BASE_URL
        ).strip()
        self._llm = llm  # 테스트용 주입. None이면 서버 측 LLM API(Gemini) 사용
        self._client: Client | None = None
        self._server_stamp: tuple | None = None
        self._tool_decls: list[dict] | None = None
        self._lock = None  # asyncio.Lock (루프 스레드에서 생성)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, daemon=True, name="officegenie-loop"
        )
        self._thread.start()

    # ---- 동기 래퍼 ---------------------------------------------------------
    def _run(self, coro, timeout: float = LLM_TIMEOUT_SEC * MAX_TOOL_ROUNDS + 30):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    def close(self) -> None:
        async def _close():
            if self._client is not None:
                try:
                    await self._client.__aexit__(None, None, None)
                except Exception:
                    pass
                self._client = None

        try:
            self._run(_close(), timeout=10)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)

    # ---- MCP 연결 ----------------------------------------------------------
    def _server_code_stamp(self) -> tuple:
        """MCP 하위 프로세스가 실행하는 서버 코드의 수정 시각.

        Streamlit은 get_agent()를 캐시해 하위 프로세스를 오래 살려 둔다. 서버 코드가
        바뀐 뒤에도 옛 프로세스가 옛 storage.py로 로그인을 검증하면, CLI·직접 호출은
        성공하는데 화면에서만 실패하는 일이 생긴다. 코드가 바뀌면 다시 띄운다.
        """
        stamp = []
        for path in (
            self.server_path,
            self.server_path.parent / "storage.py",
            self.server_path.parent / "company_data.py",
        ):
            try:
                stamp.append((path.name, path.stat().st_mtime_ns))
            except OSError:
                stamp.append((path.name, None))
        return tuple(stamp)

    async def _connect(self) -> Client:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            stamp = self._server_code_stamp()
            if self._client is not None and self._client.is_connected():
                if stamp == self._server_stamp:
                    return self._client
                log.info("MCP server code changed; restarting subprocess")
                try:
                    await self._client.__aexit__(None, None, None)
                except Exception:
                    pass
                self._client = None
                self._tool_decls = None
            transport = PythonStdioTransport(
                script_path=str(self.server_path),
                env=self._env,
                cwd=str(self.server_path.parent),
                python_cmd=sys.executable,
            )
            client = Client(transport, timeout=30)
            try:
                await client.__aenter__()
            except Exception as e:
                raise ServerUnavailable(str(e)) from e
            self._client = client
            self._server_stamp = stamp
            return client

    async def _call(self, name: str, args: dict, _retry: bool = True) -> dict:
        try:
            client = await self._connect()
            result = await client.call_tool(name, args, raise_on_error=False)
        except ServerUnavailable:
            raise
        except Exception as e:
            self._client = None  # 다음 호출에서 재연결
            if _retry:
                return await self._call(name, args, _retry=False)
            raise ServerUnavailable(str(e)) from e
        data = result.structured_content
        if isinstance(data, dict) and "result" in data and "ok" not in data:
            data = data["result"]
        if not isinstance(data, dict):
            data = {
                "ok": False,
                "code": "SERVER_ERROR",
                "message": UI_MSG["SERVER_UNAVAILABLE"],
                "data": None,
            }
        return data

    async def _llm_tool_decls(self) -> list[dict]:
        if self._tool_decls is None:
            client = await self._connect()
            tools = await client.list_tools()
            self._tool_decls = [
                {
                    "name": t.name,
                    "description": t.description or "",
                    "parameters_json_schema": _strip_schema(
                        getattr(t, "input_schema", None)
                        or getattr(t, "inputSchema", None)
                    ),
                }
                for t in tools
                if t.name in LLM_TOOLS
            ]
        return self._tool_decls

    def call_tool(self, name: str, args: dict | None = None) -> dict:
        """UI에서 서버 툴을 직접 부를 때 사용. 연결 실패 시 SERVER_UNAVAILABLE 응답."""
        try:
            return self._run(self._call(name, args or {}))
        except Exception:
            return {
                "ok": False,
                "code": "SERVER_UNAVAILABLE",
                "message": UI_MSG["SERVER_UNAVAILABLE"],
                "data": None,
            }

    # ---- UI 편의 메서드 ------------------------------------------------------
    def login(self, company_code: str, account_id: str, password: str) -> dict:
        return self.call_tool(
            "ui_login",
            {
                "company_code": company_code or "",
                "account_id": account_id or "",
                "password": password or "",
            },
        )

    def admin_call(self, name: str, company_id: str, actor_account_id: str, **args) -> dict:
        """관리자 툴 공통 호출. 신원은 로그인 세션 값으로만 채운다."""
        if not name.startswith("ui_admin_"):
            raise ValueError("관리자 툴 이름이 아닙니다.")
        return self.call_tool(
            name,
            {"company_id": company_id, "actor_account_id": actor_account_id, **args},
        )

    def employee_call(self, name: str, company_id: str, employee_id: str, **args) -> dict:
        """사원 화면용 ui_ 툴 공통 호출. 신원은 로그인 세션 값으로만 채운다."""
        if not name.startswith("ui_") or name.startswith("ui_admin_"):
            raise ValueError("사원 화면용 툴 이름이 아닙니다.")
        return self.call_tool(
            name, {"company_id": company_id, "employee_id": employee_id, **args}
        )

    def resume_session(self, session_token: str) -> dict:
        """브라우저 쿠키의 세션 토큰으로 로그인 상태를 복원한다(새로고침 대응)."""
        return self.call_tool("ui_resume_session", {"session_token": session_token or ""})

    def logout(self, session_token: str) -> dict:
        return self.call_tool("ui_logout", {"session_token": session_token or ""})

    def signup_settings(self) -> dict:
        return self.call_tool("ui_signup_settings")

    def register_company(
        self, company_name: str, admin_password: str, signup_code: str = ""
    ) -> dict:
        return self.call_tool(
            "ui_register_company",
            {
                "company_name": company_name or "",
                "admin_password": admin_password or "",
                "signup_code": signup_code or "",
            },
        )

    def change_password(
        self, company_id: str, account_id: str, old_password: str, new_password: str
    ) -> dict:
        return self.call_tool(
            "ui_change_password",
            {
                "company_id": company_id,
                "account_id": account_id,
                "old_password": old_password or "",
                "new_password": new_password or "",
            },
        )

    def get_sidebar(self, company_id: str, employee_id: str) -> dict:
        return self.call_tool(
            "ui_get_sidebar", {"company_id": company_id, "employee_id": employee_id}
        )

    def new_session(self, company_id: str, employee_id: str) -> "ChatSession":
        return ChatSession(self, company_id, employee_id)

    # ---- LLM 호출 ----------------------------------------------------------
    async def _generate(self, contents: list, system: str, decls: list[dict]):
        if self._llm is not None:
            return await self._llm(contents=contents, system=system, decls=decls)

        from google.genai import types

        if not self._api_key:
            raise RuntimeError("LLM_API_KEY is not configured.")
        if not self.base_url:
            raise RuntimeError("LLM_BASE_URL is not configured.")

        parsed_url = urlsplit(self.base_url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            raise RuntimeError("LLM_BASE_URL must be a valid http(s) URL.")

        endpoint = self.base_url.rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint += "/chat/completions"

        tools = [
            {
                "type": "function",
                "function": {
                    "name": declaration["name"],
                    "description": declaration.get("description", ""),
                    "parameters": declaration.get("parameters_json_schema")
                    or {"type": "object", "properties": {}},
                },
            }
            for declaration in decls
        ]
        payload = {
            "model": self.model,
            "messages": _openai_messages(contents, system),
            "tools": tools,
            "tool_choice": "auto",
        }
        if THINKING_LEVEL in REASONING_EFFORTS:
            payload["reasoning_effort"] = THINKING_LEVEL

        def send_request() -> dict:
            request = urllib.request.Request(
                endpoint,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(
                    request, timeout=LLM_TIMEOUT_SEC
                ) as response:
                    response_body = response.read()
            except urllib.error.HTTPError as error:
                response_body = error.read(8192)
                message = _provider_error_message(response_body, self._api_key)
                raise LLMAPIError(error.code, message) from None
            except urllib.error.URLError as error:
                reason = error.reason
                if isinstance(reason, TimeoutError):
                    detail = "request timed out"
                else:
                    detail = f"connection failed ({type(reason).__name__})"
                raise RuntimeError(f"LLM API {detail}.") from None

            try:
                data = json.loads(response_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise RuntimeError("LLM API returned invalid JSON.") from None
            if not isinstance(data, dict):
                raise RuntimeError("LLM API returned an invalid response.")
            return data

        data = await asyncio.wait_for(
            asyncio.to_thread(send_request), timeout=LLM_TIMEOUT_SEC + 5
        )
        try:
            assistant_message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise RuntimeError(
                "LLM API response is missing choices[0].message."
            ) from None
        if not isinstance(assistant_message, dict):
            raise RuntimeError("LLM API returned an invalid assistant message.")

        response_text = assistant_message.get("content")
        if isinstance(response_text, list):
            response_text = "".join(
                str(item.get("text", ""))
                for item in response_text
                if isinstance(item, dict)
            )
        elif response_text is not None:
            response_text = str(response_text)

        parsed_calls: list[SimpleNamespace] = []
        response_parts = []
        if response_text:
            response_parts.append(types.Part(text=response_text))

        for index, tool_call in enumerate(assistant_message.get("tool_calls") or []):
            function = tool_call.get("function") or {}
            raw_args = function.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                raise RuntimeError(
                    "LLM API returned invalid tool arguments."
                ) from None
            if not isinstance(args, dict):
                raise RuntimeError("LLM API tool arguments must be an object.")
            call_id = tool_call.get("id") or f"call_{index}"
            name = str(function.get("name") or "")
            parsed_calls.append(SimpleNamespace(id=call_id, name=name, args=args))
            part = types.Part(
                function_call=types.FunctionCall(id=call_id, name=name, args=args)
            )
            signature = _thought_signature_from_tool_call(tool_call)
            if signature:
                part.thought_signature = signature
            response_parts.append(part)

        model_content = types.Content(role="model", parts=response_parts)
        return SimpleNamespace(
            candidates=[SimpleNamespace(content=model_content)],
            function_calls=parsed_calls,
            text=response_text,
        )


# ---------------------------------------------------------------------------
# ChatSession: 사용자 세션 1개
# ---------------------------------------------------------------------------


class ChatSession:
    def __init__(self, agent: OfficeGenieAgent, company_id: str, employee_id: str):
        self.agent = agent
        self.company_id = company_id
        self.employee_id = employee_id
        self.history: list = []
        self.pending_ticket: dict | None = None
        self._notes: list[str] = []

    # ---- 공개 메서드 (동기) --------------------------------------------------
    def send(self, text: str) -> dict:
        """사용자 메시지 1개를 처리하고 ChatResult(dict)를 돌려준다."""
        text = (text or "").strip()
        if not text:
            return ChatResult(False, "INPUT_EMPTY", UI_MSG["INPUT_EMPTY"]).to_dict()
        if len(text) > MAX_INPUT_CHARS:
            return ChatResult(
                False, "INPUT_TOO_LONG", UI_MSG["INPUT_TOO_LONG"]
            ).to_dict()
        if self.pending_ticket and _YES.match(text):
            return self.confirm_ticket()
        if self.pending_ticket and _NO.match(text):
            return self.cancel_ticket()
        try:
            return self.agent._run(self._send(text)).to_dict()
        except ServerUnavailable:
            return ChatResult(
                False, "SERVER_UNAVAILABLE", UI_MSG["SERVER_UNAVAILABLE"]
            ).to_dict()
        except (concurrent.futures.TimeoutError, TimeoutError):
            return ChatResult(
                False,
                "LLM_UNAVAILABLE",
                UI_MSG["LLM_UNAVAILABLE"],
                debug="전체 응답 시간 초과",
            ).to_dict()

    def confirm_ticket(self) -> dict:
        """[접수 확정] 버튼 또는 '네' 응답 → 티켓 실제 생성."""
        if not self.pending_ticket:
            return ChatResult(False, "NO_PENDING", UI_MSG["NO_PENDING"]).to_dict()
        p = self.pending_ticket
        r = self.agent.call_tool(
            "ui_confirm_ticket",
            {
                "company_id": self.company_id,
                "employee_id": self.employee_id,
                "item": p["item"],
                "quantity": p["quantity"],
                "purpose": ""
                if "미기재" in p.get("purpose", "")
                else p.get("purpose", ""),
                "request_type": p.get("type", "비품"),
            },
        )
        if r.get("code") == "SERVER_UNAVAILABLE":
            return ChatResult(
                False, "SERVER_UNAVAILABLE", r["message"], pending_ticket=p
            ).to_dict()
        self.pending_ticket = None
        ticket = (r.get("data") or {}).get("ticket")
        if r.get("ok"):
            self._notes.append(
                f"(사용자가 신청을 확정했고 티켓 {ticket['ticket_id']}이(가) 발급되었다.)"
            )
        return ChatResult(
            r.get("ok", False),
            r.get("code", "SERVER_ERROR"),
            r.get("message", ""),
            tickets_changed=r.get("code") == "CREATED",
            ticket=ticket,
        ).to_dict()

    def cancel_ticket(self) -> dict:
        self.pending_ticket = None
        self._notes.append("(사용자가 직전 신청을 취소했다. 티켓은 발급되지 않았다.)")
        return ChatResult(True, "CANCELLED", UI_MSG["CANCELLED"]).to_dict()

    def reset(self) -> None:
        self.history.clear()
        self.pending_ticket = None
        self._notes.clear()

    # ---- 내부 ---------------------------------------------------------------
    async def _send(self, text: str) -> ChatResult:
        from google.genai import types

        side = await self.agent._call(
            "ui_get_sidebar",
            {"company_id": self.company_id, "employee_id": self.employee_id},
        )
        if not side.get("ok"):
            return ChatResult(
                False, side.get("code", "INVALID_SESSION"), side.get("message", "")
            )
        me = side["data"]["employee"]
        company = side["data"].get("company_name") or self.company_id
        system = _system_prompt(company, me)
        decls = await self.agent._llm_tool_decls()

        user_text = "\n".join([*self._notes, text]) if self._notes else text
        self._notes.clear()
        checkpoint = len(self.history)
        self.history.append(
            types.Content(role="user", parts=[types.Part(text=user_text)])
        )

        result = ChatResult(True, "OK", "")
        try:
            for _ in range(MAX_TOOL_ROUNDS):
                resp = await self.agent._generate(self.history, system, decls)
                content = resp.candidates[0].content
                self.history.append(
                    content
                )  # thought signature 보존을 위해 원본 그대로 저장
                calls = resp.function_calls or []
                if not calls:
                    result.reply = (resp.text or "").strip()
                    break
                parts = []
                for fc in calls:
                    tool_result = await self._run_tool(
                        fc.name, dict(fc.args or {}), result
                    )
                    parts.append(
                        types.Part(
                            function_response=types.FunctionResponse(
                                id=fc.id, name=fc.name, response={"result": tool_result}
                            )
                        )
                    )
                self.history.append(types.Content(role="user", parts=parts))
            else:
                result.reply = "요청을 처리하는 중 단계가 너무 많아졌습니다. 질문을 나누어 다시 입력해 주세요."
        except ServerUnavailable:
            del self.history[checkpoint:]
            raise
        except Exception as e:
            # LLM 장애: 대화 기록을 되돌리고 키워드 폴백으로 응답
            del self.history[checkpoint:]
            reason = f"{type(e).__name__}: {e}"[:500]
            log.warning("LLM 호출 실패 → 폴백: %s", reason)
            fb = await self._fallback(text)
            fb.debug = reason
            return fb

        result.pending_ticket = self.pending_ticket
        return result

    async def _run_tool(self, name: str, args: dict, result: ChatResult) -> dict:
        if name not in LLM_TOOLS:
            r = {
                "ok": False,
                "code": "UNKNOWN_TOOL",
                "message": "사용할 수 없는 기능입니다.",
                "data": None,
            }
        else:
            for key in HIDDEN_ARGS:
                args.pop(key, None)  # LLM이 임의로 넣은 세션 값은 무시
            call_args = {
                **args,
                "company_id": self.company_id,
                "employee_id": self.employee_id,
            }
            if name == "create_support_ticket":
                call_args["confirmed"] = False
            r = await self.agent._call(name, call_args)
        result.tool_calls.append({"name": name, "args": args, "code": r.get("code")})
        if r.get("code") == "NEEDS_CONFIRMATION":
            self.pending_ticket = r["data"]["preview"]
        return r

    async def _fallback(self, text: str) -> ChatResult:
        """LLM이 응답하지 않을 때 최소한의 키워드 응답 (시연 백업용)."""
        res = ChatResult(False, "LLM_UNAVAILABLE", UI_MSG["LLM_UNAVAILABLE"])
        lines = []
        if "연차" in text and any(k in text for k in ("내", "남은", "잔여")):
            r = await self.agent._call(
                "get_employee_info",
                {"company_id": self.company_id, "employee_id": self.employee_id},
            )
            res.tool_calls.append(
                {"name": "get_employee_info", "args": {}, "code": r.get("code")}
            )
            if r.get("ok"):
                al = r["data"]["annual_leave"]
                lines.append(
                    f"- 잔여 연차: {al['remaining_days']}일 (부여 {al['granted_days']}일, "
                    f"사용 {al['used_days']}일, {al['as_of']} 기준)"
                )
        r = await self.agent._call(
            "search_policy",
            {
                "query": text,
                "company_id": self.company_id,
                "employee_id": self.employee_id,
            },
        )
        res.tool_calls.append(
            {"name": "search_policy", "args": {"query": text}, "code": r.get("code")}
        )
        if r.get("ok"):
            top = r["data"]["results"][0]
            lines.append(f"- 관련 규정: {top['citation']}\n  {top['content']}")
        if lines:
            res.code = "FALLBACK"
            res.reply = (
                "AI 응답이 지연되어 사내 데이터에서 바로 찾은 결과를 보여드립니다.\n"
                + "\n".join(lines)
            )
        return res
