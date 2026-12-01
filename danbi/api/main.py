"""API 서버 (FastAPI + SSE).

  .venv/Scripts/python -m danbi.api            # http://127.0.0.1:8000  (웹 채팅 UI 포함)

POST /api/chat  {"message": "...", "session_id": "...(선택)"}  → text/event-stream
  event: session  {"session_id"}                   첫 이벤트. 다음 요청에 같은 session_id를 보내면 대화가 이어진다
  event: status   {"text", "tools"}                도구 실행 중 (병렬 호출은 한 번에)
  event: token    {"text"}                         답변 텍스트 조각
  event: sources  {"items": [{"title", "url"}]}    도구 결과에서 모은 원문 링크
  event: done     {"run_id", "stop_reason", "tool_calls", "elapsed", "usage"}
  event: error    {"message"}
  event: action   {"type": "connect_eclass"}     eclass를 연결하지 않은 사용자가 개인 일정을 물었을 때 (연결 버튼 표시)
POST /api/reset {"session_id"}                     대화 기록 삭제
POST /api/feedback {"run_id", "rating": 1|-1, "comment"}   답변 평가 (추적 DB에 저장)
GET|PUT|DELETE /api/integrations/eclass            eclass 캘린더 피드 연결 상태·등록({"url"})·해제 (웹 로그인 사용자)
GET  /api/chat/recent                              최근 10분 안의 내 마지막 질문 {"run": {id, conversation_id, question, status}|null}
GET|PUT|DELETE /api/push                           답변 완료 웹 푸시: 공개키·구독({"endpoint","keys"})·해제({"endpoint"})
POST /api/chat/visibility {"run_id", "hidden"}     답변 중 화면을 떠났는지/돌아왔는지 (떠나 있으면 끝날 때 푸시)
GET  /dev                                          개발자 전용 LLMOps 페이지 (admin.py)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..agent.tools.personal import CONNECT_MARK
from ..agent.loop import FALLBACK_ANSWER, LIMIT_ANSWER, Agent, FinalEvent, TokenEvent, ToolEndEvent, ToolStartEvent
from ..config import AuthSettings, KakaoSettings, LimitSettings
from ..llm.base import Message
from ..ops import TraceRecorder, new_run_id
from ..ops.sources import extract_sources
from ..personal.context import CURRENT_USER, CurrentUser
from ..personal.eclass import EclassError, EclassService
from ..personal.ics import KST as _KST
from ..personal.push import PushError, PushService
from .admin import mount_admin
from .auth import Auth, mount_auth
from .privacy import render_privacy
from .kakao import mount_kakao

log = logging.getLogger(__name__)

WEB = Path(__file__).parent / "web"  # React 빌드 결과 (frontend/에서 npm run build)
NOT_BUILT = """<!doctype html><html lang="ko"><meta charset="utf-8"><title>단비</title>
<body style="font-family:system-ui,sans-serif;max-width:640px;margin:10vh auto;padding:0 16px">
<h1>단비</h1><p>웹 화면이 아직 빌드되지 않았습니다. 프로젝트 폴더에서 다음을 실행하세요.</p>
<pre>cd frontend
npm install
npm run build</pre><p>API는 그대로 동작합니다 (<code>/api/docs</code>).</p></body></html>"""
MAX_MESSAGE_CHARS = 1000
BUSY_TIMEOUT = 180  # 이보다 오래 '답변 중'이면 끊긴 요청으로 본다


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    session_id: str | None = Field(default=None, max_length=64)
    push_endpoint: str | None = Field(default=None, max_length=1000)  # 이 기기의 웹 푸시 구독 (알림을 켰을 때)


class PushKeys(BaseModel):
    p256dh: str = Field(min_length=20, max_length=200)
    auth: str = Field(min_length=8, max_length=100)


class PushSubscribeRequest(BaseModel):
    endpoint: str = Field(min_length=10, max_length=1000)
    keys: PushKeys


class PushUnsubscribeRequest(BaseModel):
    endpoint: str = Field(min_length=10, max_length=1000)


class VisibilityRequest(BaseModel):
    run_id: str = Field(min_length=1, max_length=64)
    hidden: bool


@dataclass
class PushWatch:
    """답변 중인 실행 하나의 알림 조건. 화면을 떠났거나 연결이 끊긴 채로 답변이 끝나면 알림을 보낸다."""
    user_id: int
    endpoint: str
    question: str
    conversation_id: str
    hidden: bool = False
    disconnected: bool = False


class ResetRequest(BaseModel):
    session_id: str = Field(max_length=64)


class EclassConnectRequest(BaseModel):
    url: str = Field(min_length=10, max_length=300)


class FeedbackRequest(BaseModel):
    run_id: str = Field(min_length=1, max_length=64)
    rating: int = Field(ge=-1, le=1)
    comment: str | None = Field(default=None, max_length=1000)


@dataclass
class Session:
    history: list[Message] = field(default_factory=list)
    updated: float = field(default_factory=time.monotonic)
    busy_since: float | None = None
    owner: str | None = None  # 이 대화를 시작한 사람 (google:… / IP). 남의 session_id로 이어 쓰지 못하게 한다

    @property
    def busy(self) -> bool:
        return self.busy_since is not None and time.monotonic() - self.busy_since < BUSY_TIMEOUT


class SessionStore:
    """메모리 세션 저장소. 오래된 세션은 TTL·최대 개수로 정리한다. (서버 재시작 시 사라짐)"""

    def __init__(self, ttl: float = 60 * 60, max_sessions: int = 1000, max_turns: int = 10):
        self.ttl, self.max_sessions, self.max_turns = ttl, max_sessions, max_turns
        self._sessions: OrderedDict[str, Session] = OrderedDict()

    def get(self, session_id: str | None) -> tuple[str, Session]:
        self._expire()
        if session_id and session_id in self._sessions:
            self._sessions.move_to_end(session_id)
            return session_id, self._sessions[session_id]
        sid = uuid.uuid4().hex
        self._sessions[sid] = Session()
        while len(self._sessions) > self.max_sessions:
            self._sessions.popitem(last=False)
        return sid, self._sessions[sid]

    def save(self, session: Session, history: list[Message]) -> None:
        # 최근 max_turns개 질문만 남긴다 (질문 = role user 메시지). 도구 결과가 쌓여 요청이 커지는 것을 막는다
        starts = [i for i, m in enumerate(history) if m.role == "user"]
        if len(starts) > self.max_turns:
            history = history[starts[-self.max_turns]:]
        session.history = history
        session.updated = time.monotonic()

    def get_or_create(self, key: str) -> Session:
        """정해진 키(예: 카카오 사용자)로 세션을 찾거나 만든다."""
        self._expire()
        if key not in self._sessions:
            self._sessions[key] = Session()
            while len(self._sessions) > self.max_sessions:
                self._sessions.popitem(last=False)
        self._sessions.move_to_end(key)
        return self._sessions[key]

    def reset(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def _expire(self) -> None:
        now = time.monotonic()
        for sid in [k for k, s in self._sessions.items() if now - s.updated > self.ttl and not s.busy]:
            del self._sessions[sid]


class RateLimiter:
    """키(IP)별 슬라이딩 윈도 요청 제한. 오래된 키는 주기적으로 정리한다."""

    def __init__(self, max_requests: int = 10, window: float = 60):
        self.max_requests, self.window = max_requests, window
        self._hits: dict[str, deque[float]] = {}
        self._calls = 0

    def _clean(self, key: str, now: float) -> deque[float]:
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] > self.window:
            hits.popleft()
        return hits

    def check(self, key: str) -> bool:
        return len(self._clean(key, time.monotonic())) < self.max_requests

    def hit(self, key: str) -> None:
        now = time.monotonic()
        self._clean(key, now).append(now)
        self._calls += 1
        if self._calls % 1000 == 0:  # 메모리가 IP 수만큼 계속 늘지 않게
            for k in [k for k, v in self._hits.items() if not v or now - v[-1] > self.window]:
                del self._hits[k]

    def allow(self, key: str) -> bool:
        if not self.check(key):
            return False
        self.hit(key)
        return True


class MultiLimiter:
    """여러 창(분당·하루)을 함께 건다. 하나라도 막히면 어느 창의 몫도 쓰지 않는다."""

    def __init__(self, *limiters: RateLimiter):
        self.limiters = limiters

    def allow(self, key: str) -> bool:
        if not all(lim.check(key) for lim in self.limiters):
            return False
        for lim in self.limiters:
            lim.hit(key)
        return True


KST = timezone(timedelta(hours=9))


def history_from_runs(runs: list[dict]) -> list[Message]:
    """저장된 질문·답변 → 에이전트 대화 기록 (도구 결과는 빠지지만 맥락을 이어 가기에는 충분하다)."""
    history: list[Message] = []
    for r in runs:
        if r.get("answer"):
            history += [Message(role="user", text=r["question"]), Message(role="assistant", text=r["answer"])]
    return history


def kst_midnight(now: float | None = None) -> float:
    d = datetime.fromtimestamp(now or time.time(), KST)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class Guard:
    """웹·카카오가 함께 쓰는 남용·비용 방어: 분당 제한, 1인 하루 제한, 서비스 전체 하루 상한, 동시 처리 슬롯."""

    DAILY_USER_MSG = "오늘은 질문을 {n}번까지 할 수 있어요. 내일 다시 이용해 주세요."
    DAILY_TOTAL_MSG = "오늘 준비된 사용량을 모두 썼어요. 내일 다시 이용해 주세요."
    MINUTE_MSG = "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요."
    BUSY_MSG = "지금 질문이 많아요. 잠시 후 다시 시도해 주세요."

    def __init__(self, limits: LimitSettings, recorder: TraceRecorder | None, minute_limiter=None):
        self.limits = limits
        self.recorder = recorder
        self.minute = minute_limiter or RateLimiter(limits.per_ip_per_minute, 60)
        self.slots = asyncio.Semaphore(max(1, limits.max_concurrent))

    def quota(self, user: dict | None) -> tuple[int, list[dict]]:
        """(오늘 하루 한도, 남은 credits 이용권 목록). 이용권은 웹 로그인 사용자(이메일)에게만 준다."""
        base = self.limits.per_user_per_day
        if user is None or self.recorder is None or not user.get("email"):
            return base, []
        grants = self.recorder.store.active_grants(user["email"])
        daily = max([base] + [g["amount"] for g in grants if g["kind"] == "daily"])
        return daily, [g for g in grants if g["kind"] == "credits" and g["left"] > 0]

    def credits_left(self, user: dict | None) -> int:
        return sum(g["left"] for g in self.quota(user)[1])

    def check(self, key: str, *, client_ip: str | None = None, user_key: str | None = None,
              user: dict | None = None, run_id: str | None = None) -> tuple[str | None, int | None]:
        """(막는 이유, 이번 질문 뒤 남는 횟수). 막지 않으면 이유는 None. 추적 DB가 없으면 하루 제한은 건너뛴다.

        하루 한도를 다 쓴 로그인 사용자에게 credits 이용권이 있으면 run_id로 1회 차감하고 통과시킨다
        (먼저 끝나는 이용권부터). 남는 횟수 = 오늘 한도의 나머지 + 남은 이용권."""
        if not self.minute.allow(key):
            return self.MINUTE_MSG, None
        if self.recorder is None:
            return None, None
        store, since = self.recorder.store, kst_midnight()
        used = store.usage_since(since)
        if used["runs"] >= self.limits.daily_questions or used["tokens"] >= self.limits.daily_tokens:
            log.warning("하루 사용량 상한 도달: %s", used)
            return self.DAILY_TOTAL_MSG, None
        if self.limits.per_user_per_day <= 0:   # 1인 하루 제한 끔 (남은 횟수도 보내지 않는다)
            return None, None
        mine = store.count_user_since(since, client_ip=client_ip, user_key=user_key)
        daily, credits = self.quota(user)
        extra = sum(g["left"] for g in credits)
        if mine < daily:
            return None, daily - mine - 1 + extra
        if credits and run_id:
            store.consume_credit(credits[0]["id"], user_key or key, run_id)
            return None, extra - 1
        return self.DAILY_USER_MSG.format(n=daily), 0

    def remaining(self, *, client_ip: str | None = None, user_key: str | None = None,
                  user: dict | None = None) -> int | None:
        """지금 남은 질문 수 = 오늘 한도의 나머지 + 남은 이용권 (분당 제한을 쓰지 않는 조회용)."""
        if self.recorder is None or self.limits.per_user_per_day <= 0:
            return None
        used = self.recorder.store.count_user_since(kst_midnight(), client_ip=client_ip, user_key=user_key)
        daily, credits = self.quota(user)
        return max(0, daily - used) + sum(g["left"] for g in credits)


SECURITY_HEADERS = {
    # SPA는 자기 출처의 스크립트·스타일·글꼴만 쓴다. 답변 HTML은 DOMPurify로 정제하고, 스크립트는 CSP로 한 번 더 막는다.
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "font-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'; "
        "object-src 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _answered(last_chunk: str) -> bool:
    """마지막 SSE 조각이 정상 답변의 done인가 (오류·한도 초과의 대체 답변도 done으로 끝나므로 stop_reason을 본다)."""
    if not last_chunk.startswith("event: done"):
        return False
    try:
        return json.loads(last_chunk.split("data: ", 1)[1])["stop_reason"] == "end"
    except (IndexError, KeyError, ValueError):
        return False


def client_ip(request: Request, trust_proxy: bool = False, hops: int = 1) -> str:
    """요청 IP. 프록시 헤더는 trust_proxy일 때만 믿는다 (아니면 누구나 위조할 수 있다).

    X-Forwarded-For는 왼쪽이 사용자가 보낸 값(위조 가능), 오른쪽이 각 프록시가 덧붙인 값이다.
    앞단 프록시가 hops개면 오른쪽에서 hops 번째가 실제 클라이언트다.
    """
    if trust_proxy:
        parts = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
        if parts:
            return parts[-min(max(1, hops), len(parts))][:64]
    return request.client.host if request.client else "unknown"


def create_app(agent: Agent, *, sessions: SessionStore | None = None,
               limiter: RateLimiter | MultiLimiter | None = None, recorder: TraceRecorder | None = None,
               admin_token: str | None = None, store_client_ip: bool = True, trust_proxy: bool = False,
               proxy_hops: int = 1, limits: LimitSettings | None = None, enable_docs: bool = False,
               kakao: KakaoSettings | None = None, kakao_http=None, auth: AuthSettings | None = None,
               auth_http=None, auth_verifier=None, public_url: str | None = None, memory: bool = True,
               eclass: EclassService | None = None, push: PushService | None = None) -> FastAPI:
    """recorder를 주면 모든 대화를 추적 DB에 기록하고 개발자 페이지(/dev)를 연다.
    auth를 주면 Google 로그인을 쓰고, auth.allow_anonymous가 꺼져 있으면 웹 채팅에 로그인이 필요하다.
    auth가 없으면(테스트·로컬) 예전처럼 로그인 없이 IP 기준으로 쓴다.
    memory=False면 같은 대화의 이전 질문·답변을 LLM에 보내지 않는다 (질문마다 따로 답한다, 기록은 그대로 저장).
    eclass를 주면 로그인 사용자가 자기 eclass 캘린더 피드를 연결할 수 있다 (my_schedule 도구가 읽는다).
    push를 주면(키가 설정돼 있으면) 화면을 떠난 사이 답변이 끝났을 때 질문한 기기로 웹 푸시를 보낸다."""
    app = FastAPI(title="단비 API", docs_url="/api/docs" if enable_docs else None,
                  openapi_url="/api/openapi.json" if enable_docs else None, redoc_url=None)
    limits = limits or LimitSettings()
    sessions = sessions or SessionStore()
    guard = Guard(limits, recorder, limiter)
    app.state.guard, app.state.sessions = guard, sessions
    slots = guard.slots
    ip_of = lambda request: client_ip(request, trust_proxy, proxy_hops)  # noqa: E731
    allow_anonymous = auth.allow_anonymous if auth is not None else True
    authn: Auth | None = None
    if auth is not None:
        if recorder is None:
            raise ValueError("로그인에는 추적 DB(recorder)가 필요합니다")
        authn = Auth(recorder.store, auth, client_of=ip_of, http=auth_http, verifier=auth_verifier)
        app.state.auth = authn

    def identity(request: Request) -> tuple[dict | None, str, str | None, str | None]:
        """(로그인 사용자, 요청 IP, 저장할 IP, 사용자 키). 로그인했으면 하루 제한을 사용자 기준으로 센다."""
        client = ip_of(request)
        user = authn.current_user(request) if authn is not None and authn.enabled else None
        if user is not None:
            return user, client, (client if store_client_ip else None), f"google:{user['id']}"
        # 비로그인: 저장된 IP로 센다. IP 저장을 껐으면 IP 해시를 사용자 키로 대신 저장한다
        if store_client_ip:
            return None, client, client, None
        return None, client, None, "ip:" + hashlib.sha256(client.encode()).hexdigest()[:24]

    if authn is not None:
        def remaining_of(user: dict | None, request: Request) -> int | None:
            _, _, ip, ukey = identity(request)
            return guard.remaining(client_ip=ip, user_key=ukey, user=user)
        mount_auth(app, authn, allow_anonymous=allow_anonymous, remaining_of=remaining_of,
                   credits_of=guard.credits_left)
    if recorder is not None:
        mount_admin(app, recorder.store, admin_token, client_of=ip_of,
                    fail_limiter=RateLimiter(limits.admin_auth_failures, 600),
                    admin_status=authn.admin_status if authn is not None and authn.enabled else None,
                    admin_emails_set=bool(auth and auth.admin_emails))
    trusted_hosts = {urlparse(public_url).netloc} if public_url else set()

    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next):
        # 로그인 쿠키가 생겼으므로, 쓰기 요청은 같은 사이트에서 온 것만 받는다 (CSRF 방어; 카카오는 서버 간 호출)
        path = request.url.path
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and path.startswith("/api/") \
                and not path.startswith("/api/kakao/"):
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc not in trusted_hosts | {request.headers.get("host", "")}:
                return JSONResponse({"detail": "다른 사이트에서 온 요청은 받을 수 없습니다."}, status_code=403)
        return await call_next(request)
    if kakao is not None:  # KAKAO_SKILL_SECRET이 있을 때만 /api/kakao/skill이 열린다
        mount_kakao(app, agent, recorder, kakao, guard=guard, sessions=sessions, http=kakao_http, memory=memory)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        if not request.url.path.startswith("/api/docs"):  # Swagger UI는 CDN 스크립트를 쓴다 (켜 둔 경우만)
            for k, v in SECURITY_HEADERS.items():
                response.headers.setdefault(k, v)
        if request.headers.get("x-forwarded-proto", request.url.scheme) == "https":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    # 웹 화면 (React SPA): "/"와 "/dev"는 같은 index.html, 나머지 정적 파일은 /assets
    if (WEB / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=WEB / "assets"), name="assets")
    if (WEB / "icons").is_dir():
        app.mount("/icons", StaticFiles(directory=WEB / "icons"), name="icons")

    # 홈 화면 설치(PWA): 서비스 워커는 사이트 전체를 다루도록 루트에서, 늘 새로 확인하게 no-cache
    @app.get("/sw.js", include_in_schema=False)
    async def service_worker():
        if not (WEB / "sw.js").exists():
            raise HTTPException(404)
        return FileResponse(WEB / "sw.js", media_type="text/javascript",
                            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifest():
        if not (WEB / "manifest.webmanifest").exists():
            raise HTTPException(404)
        return FileResponse(WEB / "manifest.webmanifest", media_type="application/manifest+json",
                            headers={"Cache-Control": "no-cache"})

    def spa(no_store: bool = False):
        if not (WEB / "index.html").exists():
            return HTMLResponse(NOT_BUILT, status_code=503)
        headers = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"} if no_store else {"Cache-Control": "no-cache"}
        return FileResponse(WEB / "index.html", headers=headers)

    @app.get("/", include_in_schema=False)
    async def index():
        return spa()

    @app.get("/dev", include_in_schema=False)
    async def dev_page():
        return spa(no_store=True)

    @app.get("/privacy", include_in_schema=False)
    async def privacy():  # Google OAuth 앱 게시에 필요한 개인정보처리방침 URL
        return HTMLResponse(render_privacy(), headers={"Cache-Control": "no-cache"})

    @app.get("/api/health")
    async def health():
        return {"ok": True}

    @app.post("/api/reset")
    async def reset(req: ResetRequest):
        sessions.reset(req.session_id)
        return {"ok": True}

    @app.post("/api/feedback")
    async def feedback(req: FeedbackRequest):
        if recorder is None or req.rating == 0:
            raise HTTPException(400, "피드백을 저장할 수 없습니다.")
        if not recorder.store.add_feedback(req.run_id, req.rating, req.comment):
            raise HTTPException(404, "답변을 찾을 수 없습니다.")
        return {"ok": True}

    def logged_in(request: Request) -> tuple[dict, str]:
        user, _, _, ukey = identity(request)
        if user is None or recorder is None:
            raise HTTPException(401, "로그인이 필요합니다.")
        return user, ukey

    @app.get("/api/conversations")
    def conversations(request: Request):
        """로그인 사용자의 지난 대화 목록 (웹 채팅 사이드바)."""
        _, ukey = logged_in(request)
        return {"items": recorder.store.user_conversations(ukey)}

    @app.delete("/api/conversations/{conversation_id}")
    def delete_conversation(conversation_id: str, request: Request):
        """내 대화 목록에서 삭제 (화면에서만 지운다. 운영 기록은 남는다)."""
        _, ukey = logged_in(request)
        if not recorder.store.hide_conversation(conversation_id[:64], ukey):
            raise HTTPException(404, "대화를 찾을 수 없습니다.")
        sessions.reset(conversation_id[:64])
        return {"ok": True}

    @app.get("/api/chat/recent")
    def chat_recent(request: Request):
        """최근 10분 안의 내 마지막 질문. 질문을 보내자마자 앱을 내려 첫 응답(session)을 못 받은 화면이
        돌아와서 그 질문이 서버에 도착했는지(→ 답변을 불러온다), 아닌지(→ 다시 보낸다) 판단한다."""
        _, ukey = logged_in(request)
        return {"run": recorder.store.latest_user_run(ukey, since=time.time() - 600)}

    @app.get("/api/conversations/{conversation_id}")
    def conversation(conversation_id: str, request: Request):
        _, ukey = logged_in(request)
        messages = recorder.store.conversation_messages(conversation_id[:64], ukey)
        if messages is None:
            raise HTTPException(404, "대화를 찾을 수 없습니다.")
        return {"id": conversation_id, "messages": messages}

    eclass_limiter = RateLimiter(5, 600)  # 등록할 때마다 eclass에 한 번 요청하므로 사용자당 10분에 5번

    @app.get("/api/integrations/eclass")
    def eclass_status(request: Request):
        user, _ = logged_in(request)
        if eclass is None:
            return {"available": False, "connected": False}
        return eclass.status(user["id"])

    @app.put("/api/integrations/eclass")
    async def eclass_connect(req: EclassConnectRequest, request: Request):
        user, ukey = logged_in(request)
        if eclass is None or not eclass.enabled:
            raise HTTPException(503, "이 서버에서는 eclass 연결 기능이 꺼져 있어요.")
        if not eclass_limiter.allow(ukey):
            raise HTTPException(429, "등록 시도가 많아요. 잠시 후 다시 시도해 주세요.")
        try:
            fetched = await asyncio.to_thread(eclass.connect, user["id"], req.url)
        except EclassError as e:
            raise HTTPException(400, str(e))
        today = datetime.now(_KST).date()
        return {**eclass.status(user["id"]), "events": len(fetched.events),
                "upcoming": sum(1 for e in fetched.events if e.day >= today)}

    @app.delete("/api/integrations/eclass")
    def eclass_disconnect(request: Request):
        user, _ = logged_in(request)
        if eclass is not None:
            eclass.disconnect(user["id"])
        return {"ok": True}

    push_on = push is not None and push.enabled
    watches: dict[str, PushWatch] = {}   # run_id → 답변 중인 실행의 알림 조건 (답변이 끝나면 지운다)

    @app.get("/api/push")
    def push_status(request: Request):
        logged_in(request)
        return {"available": push_on, "public_key": push.public_key if push_on else None}

    @app.put("/api/push")
    def push_subscribe(req: PushSubscribeRequest, request: Request):
        user, _ = logged_in(request)
        if not push_on:
            raise HTTPException(503, "이 서버에서는 알림 기능이 꺼져 있어요.")
        try:
            push.subscribe(int(user["id"]), req.endpoint, req.keys.p256dh, req.keys.auth)
        except PushError as e:
            raise HTTPException(400, str(e))
        return {"ok": True}

    @app.delete("/api/push")
    def push_unsubscribe(req: PushUnsubscribeRequest, request: Request):
        user, _ = logged_in(request)
        if push is not None:
            push.unsubscribe(int(user["id"]), req.endpoint)
        return {"ok": True}

    @app.post("/api/chat/visibility")
    def chat_visibility(req: VisibilityRequest, request: Request):
        user, _, _, _ = identity(request)
        w = watches.get(req.run_id)
        if w is not None and user is not None and w.user_id == int(user["id"]):
            w.hidden = req.hidden
        return {"ok": True}   # 이미 끝났거나 알림을 안 쓰는 실행이어도 조용히 넘어간다

    async def notify(w: PushWatch, ok: bool) -> None:
        title = "단비 답변이 준비됐어요" if ok else "단비가 답변을 만들지 못했어요"
        q = " ".join(w.question.split())
        body = q if len(q) <= 60 else q[:59] + "…"
        await asyncio.to_thread(push.send, w.user_id, w.endpoint,
                                {"title": title, "body": body, "conversation_id": w.conversation_id})

    @app.post("/api/chat")
    async def chat(req: ChatRequest, request: Request):
        user, client, ip, ukey = identity(request)
        if user is None and not allow_anonymous:
            raise HTTPException(401, "로그인이 필요합니다.")
        run_id = new_run_id()
        blocked, remaining = guard.check(ukey or client, client_ip=ip, user_key=ukey, user=user, run_id=run_id)
        if blocked:
            raise HTTPException(429, blocked)
        credits = guard.credits_left(user) if user is not None else 0
        owner = ukey or client
        sid, session = sessions.get(req.session_id)
        if req.session_id and sid != req.session_id and user is not None and recorder is not None:
            # 메모리에서 사라진(1시간 지남·서버 재시작) 내 지난 대화: 같은 대화 ID로 이어 간다.
            # 대화 맥락(memory)이 켜져 있으면 저장된 질문·답변으로 LLM 기록도 되살린다
            past = recorder.store.conversation_messages(req.session_id, ukey)
            if past is not None:
                sessions.reset(sid)
                sid, session = req.session_id, sessions.get_or_create(req.session_id)
                if memory:
                    sessions.save(session, history_from_runs(past))
        if session.owner not in (None, owner):  # 남의 대화 ID면 새 대화로
            sid, session = sessions.get(None)
        session.owner = owner
        if session.busy:
            raise HTTPException(409, "이전 질문에 아직 답하는 중입니다.")
        session.busy_since = time.monotonic()  # 응답 생성 전에 표시해야 동시 요청을 막을 수 있다
        me = CurrentUser(int(user["id"]), ukey) if user is not None else None
        watch = None
        if push_on and user is not None and req.push_endpoint and push.owns(int(user["id"]), req.push_endpoint):
            watch = PushWatch(int(user["id"]), req.push_endpoint, req.message.strip(), sid)
        return StreamingResponse(_stream(sid, session, req.message.strip(), ip, ukey, remaining, me, run_id, credits,
                                         watch),
                                 media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    async def _stream(sid: str, session: Session, message: str, ip: str | None, ukey: str | None,
                      remaining: int | None = None, me: CurrentUser | None = None, run_id: str | None = None,
                      credits: int = 0, watch: PushWatch | None = None) -> AsyncIterator[str]:
        run_id = run_id or new_run_id()
        # 동시 처리 상한: 슬롯이 없으면 기다리지 않고 바로 알린다 (응답이 시작된 뒤에 잡아야 슬롯이 새지 않는다)
        if slots.locked():
            session.busy_since = None
            if recorder is not None:  # 시작도 못 한 질문에 쓴 이용권은 되돌린다
                recorder.store.refund_credit(run_id)
            yield _sse("error", {"message": "지금 질문이 많아요. 잠시 후 다시 시도해 주세요."})
            return
        # 답변은 별도 태스크에서 끝까지 만든다. 모바일에서 앱을 내리면 브라우저가 연결을 끊는데,
        # 그래도 답변은 완성돼 기록에 남고, 화면이 돌아오면 클라이언트가 대화 기록에서 받아 간다.
        queue: asyncio.Queue[str | None] = asyncio.Queue()

        async def produce() -> None:
            last = ""
            try:
                async with slots:
                    async for chunk in _answer(sid, session, message, ip, ukey, remaining, me, run_id, credits):
                        last = chunk
                        queue.put_nowait(chunk)
            finally:
                queue.put_nowait(None)
                if watch is not None:
                    watches.pop(run_id, None)
            # 화면을 떠나 있거나 연결이 끊긴 채로 끝났으면 질문한 기기에 알린다 (서버 종료로 취소되면 여기 오지 않는다)
            if watch is not None and (watch.hidden or watch.disconnected):
                try:
                    await notify(watch, ok=_answered(last))
                except Exception:  # noqa: BLE001 - 알림 실패가 답변 기록을 해치지 않게
                    log.exception("답변 알림 실패")

        if watch is not None:
            watches[run_id] = watch
        task = asyncio.create_task(produce())
        answer_tasks.add(task)   # 응답 스트림이 닫혀도 태스크가 회수되지 않게 참조를 잡아 둔다
        task.add_done_callback(answer_tasks.discard)
        finished = False
        try:
            while (chunk := await queue.get()) is not None:
                yield chunk
            finished = True
        finally:
            if not finished and watch is not None:
                watch.disconnected = True

    async def _answer(sid: str, session: Session, message: str, ip: str | None, ukey: str | None,
                      remaining: int | None, me: CurrentUser | None, run_id: str, credits: int) -> AsyncIterator[str]:
        # 개인 자료 도구는 이 값으로만 사용자를 안다. 이 응답을 만드는 태스크에서 설정하면 도구 실행에도 이어진다
        CURRENT_USER.set(me)
        asked_connect = False
        links: dict[str, dict] = {}
        final: FinalEvent | None = None
        events = agent.run(message, history=session.history if memory else [])
        if recorder is not None:
            events = recorder.record(events, run_id=run_id, question=message, channel="web", conversation_id=sid,
                                     client_ip=ip, user_key=ukey)
        try:
            # run_id: 연결이 끊긴 클라이언트가 대화 기록에서 이 답변을 찾아 받아 갈 때 쓴다
            yield _sse("session", {"session_id": sid, "run_id": run_id if recorder is not None else None})
            async for ev in events:
                if isinstance(ev, TokenEvent):
                    yield _sse("token", {"text": ev.text})
                elif isinstance(ev, ToolStartEvent):
                    texts = list(dict.fromkeys(agent.tools.describe(c) for c in ev.calls))
                    yield _sse("status", {"text": " · ".join(texts), "tools": [c.name for c in ev.calls]})
                elif isinstance(ev, ToolEndEvent) and CONNECT_MARK in ev.result.content[:200]:
                    if not asked_connect and me is not None:
                        asked_connect = True
                        yield _sse("action", {"type": "connect_eclass"})
                elif isinstance(ev, ToolEndEvent) and not ev.result.is_error:
                    for ref in extract_sources(ev.result.name, ev.result.content):
                        if ref.url:
                            links.setdefault(ref.url, {"title": ref.title, "url": ref.url})
                elif isinstance(ev, FinalEvent):
                    final = ev
            if final is None:
                yield _sse("error", {"message": "답변을 만들지 못했습니다."})
                return
            if final.text in (FALLBACK_ANSWER, LIMIT_ANSWER) or not final.text:  # 스트리밍되지 않은 대체 답변
                yield _sse("token", {"text": final.text or "답변을 만들지 못했습니다."})
            sessions.save(session, final.messages)
            if links:
                yield _sse("sources", {"items": list(links.values())})
            yield _sse("done", {"run_id": run_id if recorder is not None else None, "stop_reason": final.stop_reason,
                                "tool_calls": final.tool_calls_used, "elapsed": round(final.elapsed, 2),
                                "usage": asdict(final.usage), "remaining": remaining, "credits": credits})
        except Exception as e:  # 스트림 도중 오류는 HTTP 상태로 알릴 수 없으므로 이벤트로 보낸다
            log.exception("채팅 처리 실패")
            yield _sse("error", {"message": f"오류가 발생했습니다: {type(e).__name__}"})
        finally:
            session.busy_since = None
            await events.aclose()  # 도중에 취소돼도(서버 종료 등) 기록기가 'aborted'로 마무리하게 한다

    answer_tasks: set[asyncio.Task] = set()
    app.state.answer_tasks = answer_tasks
    return app


def build_default_app() -> FastAPI:
    from ..bootstrap import build_agent, build_eclass, build_recorder
    from ..config import load_settings
    from ..ops import TraceStore

    settings = load_settings()
    store = TraceStore(settings.ops.db_path)
    eclass = build_eclass(settings, store)
    agent = build_agent(settings, eclass=eclass)
    return create_app(agent, recorder=build_recorder(settings, agent, store), admin_token=settings.ops.admin_token,
                      store_client_ip=settings.ops.store_client_ip, trust_proxy=settings.ops.trust_proxy_headers,
                      proxy_hops=settings.ops.proxy_hops, limits=settings.limits, enable_docs=settings.enable_docs,
                      kakao=settings.kakao, auth=settings.auth, public_url=settings.auth.public_url,
                      memory=settings.agent.memory, eclass=eclass, push=PushService.from_env(store))
