"""설정 로딩: config/settings.yaml + .env"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS = PROJECT_ROOT / "config" / "settings.yaml"


@dataclass
class LLMSettings:
    provider: str = "gemini"
    model: str = "gemini-4-hydrogen"
    temperature: float = 0.0
    max_output_tokens: int = 4096
    options: dict[str, Any] = field(default_factory=dict)
    pricing: dict[str, float] = field(default_factory=dict)  # input_per_mtok, output_per_mtok (USD). 평가 비용 추정용


@dataclass
class EmbeddingSettings:
    provider: str = "gemini"
    model: str = "gemini-embedding-001"
    dimensions: int = 3072


@dataclass
class RagSourceInfo:
    short: str
    label: str
    content: str = ""
    as_of: str = ""


@dataclass
class RagSettings:
    chroma_path: Path = PROJECT_ROOT / "chroma_db_dd3"
    collection: str = "campus_rules"
    top_k: int = 6
    sources: dict[str, RagSourceInfo] = field(default_factory=dict)  # 파일명 → 정보


@dataclass
class SourcesSettings:
    registry_path: Path = PROJECT_ROOT / "config" / "sources.yaml"
    extra_registry_paths: list[Path] = field(default_factory=list)  # 예: 학과 일괄 등록 파일
    dept_list_path: Path = PROJECT_ROOT / "config" / "dept_list.yaml"
    campus_map_path: Path = PROJECT_ROOT / "config" / "campus_map.yaml"  # scripts.collect_campus_map이 생성
    timetable_path: Path = PROJECT_ROOT / "config" / "timetable.json"    # scripts.build_timetable이 생성

    @property
    def registry_paths(self) -> list[Path]:
        return [self.registry_path, *self.extra_registry_paths]


@dataclass
class CrawlerSettings:
    user_agent: str = "DanbiBot/0.1 (Dankook University Q&A assistant)"
    min_interval: float = 1.0
    timeout: float = 20
    retries: int = 2
    cache_path: Path = PROJECT_ROOT / "cache" / "danbi_cache.sqlite"


@dataclass
class OpsSettings:
    db_path: Path = PROJECT_ROOT / "data" / "danbi_ops.sqlite"
    retention_days: float | None = None     # 실행 기록 보관 기간. None = 무기한 (감사 로그는 늘 남김)
    store_client_ip: bool = True            # 웹 요청 IP를 실행 기록에 저장
    ip_retention_days: float | None = None  # IP만 먼저 지울 기간 (purge). None = 무기한
    trust_proxy_headers: bool = False # 리버스 프록시 뒤일 때만 True (X-Forwarded-For를 믿음)
    proxy_hops: int = 1               # 앞단 프록시 수. X-Forwarded-For의 오른쪽에서 이 번째 값이 실제 클라이언트
    admin_token_env: str = "DANBI_ADMIN_TOKEN"  # 개발자 페이지 토큰을 읽을 환경 변수 이름 (값은 .env에만)

    @property
    def admin_token(self) -> str | None:
        import os
        return os.environ.get(self.admin_token_env) or None


@dataclass
class LimitSettings:
    """공개 채팅의 남용·비용 방어. 하루 기준은 한국 시간 자정."""
    per_ip_per_minute: int = 10       # 웹은 IP, 카카오는 사용자 키 기준 (분당)
    per_user_per_day: int = 3         # 한 사람의 하루 질문 수 (웹 = IP, 카카오 = 사용자). 추적 DB에서 센다
    daily_questions: int = 1000       # 웹 채널 전체 하루 질문 수
    daily_tokens: int = 20_000_000    # 웹 채널 전체 하루 토큰(입력+출력)
    max_concurrent: int = 4           # 동시에 답하는 질문 수
    admin_auth_failures: int = 10     # IP당 10분에 허용하는 개발자 토큰 실패 횟수


@dataclass
class AuthSettings:
    """Google 로그인 (OAuth 2.0 / OpenID Connect). 클라이언트 ID·비밀값과 공개 주소는 환경 변수로 받는다:
    GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, DANBI_PUBLIC_URL(예: https://….up.railway.app), DANBI_ADMIN_EMAILS(쉼표 구분)."""
    allow_anonymous: bool = False     # 로그인 없이 채팅 (IP당 하루 제한). 구현은 돼 있고 지금은 끔 (DANBI_ALLOW_ANONYMOUS=1)
    allowed_domain: str = "dankook.ac.kr"   # 이 Google Workspace 도메인 계정만 (hd·이메일 둘 다 확인)
    session_days: float = 30          # 로그인 유지 기간 (쓸 때마다 연장)
    admin_session_hours: float = 12   # 개발자 페이지는 로그인한 지 이 시간 안에만

    @property
    def client_id(self) -> str | None:
        import os
        return os.environ.get("GOOGLE_CLIENT_ID") or None

    @property
    def client_secret(self) -> str | None:
        import os
        return os.environ.get("GOOGLE_CLIENT_SECRET") or None

    @property
    def public_url(self) -> str | None:
        import os
        return (os.environ.get("DANBI_PUBLIC_URL") or "").rstrip("/") or None

    @property
    def admin_emails(self) -> set[str]:
        import os
        return {e.strip().lower() for e in os.environ.get("DANBI_ADMIN_EMAILS", "").split(",") if e.strip()}

    @property
    def enabled(self) -> bool:
        return bool(self.client_id and self.client_secret)


@dataclass
class KakaoSettings:
    """카카오톡 챗봇 스킬. KAKAO_SKILL_SECRET이 없으면 엔드포인트를 열지 않는다."""
    callback_hosts: list[str] = field(default_factory=lambda: ["kakao.com", "kakaoenterprise.com"])
    sync_timeout: float = 4.3         # 콜백이 없을 때 이 안에 끝나야 한다 (카카오 스킬 제한 5초)

    @property
    def secret(self) -> str | None:
        import os
        return os.environ.get("KAKAO_SKILL_SECRET") or None

    @property
    def user_salt(self) -> str | None:
        import os
        return os.environ.get("KAKAO_USER_SALT") or self.secret


@dataclass
class VisionSettings:
    """공지 본문 이미지·스캔 PDF 판독 (LLM 비전). 판독 결과는 이미지 주소 기준으로 1년 캐시한다."""
    enabled: bool = True
    auto_images: int = 2      # 본문이 이미지뿐인 글에서 get_item이 바로 판독하는 이미지 수 (나머지는 read_attachment)


@dataclass
class PersonalSettings:
    """사용자 개인 자료 연동 (eclass 캘린더 피드). 저장하는 주소를 암호화할 키 DANBI_SECRET_KEY가 없으면 꺼진다."""
    eclass_cache_minutes: float = 30   # 받아 온 일정을 사용자별로 메모리에 두는 시간

    @property
    def secret_key(self) -> str | None:
        import os
        return os.environ.get("DANBI_SECRET_KEY") or None


@dataclass
class WebSearchSettings:
    """외부 웹 검색 (최후의 수단). API 키 환경 변수가 없으면 web_search 도구를 등록하지 않는다."""
    enabled: bool = True
    provider: str = "tavily"
    max_results: int = 5
    daily_limit: int = 100            # 서비스 전체 하루(한국 시간) 검색 수. 캐시에서 돌려준 검색은 세지 않는다
    cache_minutes: float = 60         # 같은 검색어 결과 재사용 시간
    official_domains: list[str] = field(default_factory=lambda: ["dankook.ac.kr"])   # [공식] 표시
    exclude_domains: list[str] = field(default_factory=list)

    @property
    def api_key(self) -> str | None:
        import os
        return os.environ.get("TAVILY_API_KEY") or None


@dataclass
class AgentSettings:
    max_tool_calls: int = 10
    timeout_seconds: float = 90
    inline_source_limit: int = 20
    # 대화 맥락(메모리): 같은 대화의 이전 질문·답변·도구 결과를 다음 질문과 함께 LLM에 보낸다.
    # 질문마다 입력 토큰이 늘어 비용이 커지므로 지금은 꺼 둔다 (2026-10-06 결정, 도입 여부 검토 중).
    # 꺼도 대화 기록 저장·사이드바 표시는 그대로다. 웹·카카오 모두 적용 (CLI는 개발용이라 늘 켜짐).
    memory: bool = False


@dataclass
class Settings:
    llm: LLMSettings = field(default_factory=LLMSettings)
    embedding: EmbeddingSettings = field(default_factory=EmbeddingSettings)
    rag: RagSettings = field(default_factory=RagSettings)
    sources: SourcesSettings = field(default_factory=SourcesSettings)
    crawler: CrawlerSettings = field(default_factory=CrawlerSettings)
    ops: OpsSettings = field(default_factory=OpsSettings)
    limits: LimitSettings = field(default_factory=LimitSettings)
    kakao: KakaoSettings = field(default_factory=KakaoSettings)
    auth: AuthSettings = field(default_factory=AuthSettings)
    agent: AgentSettings = field(default_factory=AgentSettings)
    personal: PersonalSettings = field(default_factory=PersonalSettings)
    vision: VisionSettings = field(default_factory=VisionSettings)
    web_search: WebSearchSettings = field(default_factory=WebSearchSettings)
    enable_docs: bool = False   # /api/docs (DANBI_ENABLE_DOCS=1)


def _resolve(path: str | Path) -> Path:
    p = Path(path)
    return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()


def load_settings(path: str | Path | None = None) -> Settings:
    load_dotenv(PROJECT_ROOT / ".env")
    raw = yaml.safe_load(Path(path or DEFAULT_SETTINGS).read_text(encoding="utf-8")) or {}

    rag_raw = dict(raw.get("rag") or {})
    sources = {name: RagSourceInfo(**info) for name, info in (rag_raw.pop("sources", None) or {}).items()}
    if "chroma_path" in rag_raw:
        rag_raw["chroma_path"] = _resolve(rag_raw["chroma_path"])
    sources_raw = dict(raw.get("sources") or {})
    for key in ("registry_path", "dept_list_path", "campus_map_path", "timetable_path"):
        if key in sources_raw:
            sources_raw[key] = _resolve(sources_raw[key])
    sources_raw["extra_registry_paths"] = [_resolve(p) for p in sources_raw.get("extra_registry_paths") or []]
    crawler_raw = dict(raw.get("crawler") or {})
    if "cache_path" in crawler_raw:
        crawler_raw["cache_path"] = _resolve(crawler_raw["cache_path"])

    ops_raw = dict(raw.get("ops") or {})
    if "db_path" in ops_raw:
        ops_raw["db_path"] = _resolve(ops_raw["db_path"])

    settings = Settings(
        llm=LLMSettings(**(raw.get("llm") or {})),
        embedding=EmbeddingSettings(**(raw.get("embedding") or {})),
        rag=RagSettings(**rag_raw, sources=sources),
        sources=SourcesSettings(**sources_raw),
        crawler=CrawlerSettings(**crawler_raw),
        ops=OpsSettings(**ops_raw),
        limits=LimitSettings(**(raw.get("limits") or {})),
        kakao=KakaoSettings(**(raw.get("kakao") or {})),
        auth=AuthSettings(**(raw.get("auth") or {})),
        agent=AgentSettings(**(raw.get("agent") or {})),
        personal=PersonalSettings(**(raw.get("personal") or {})),
        vision=VisionSettings(**(raw.get("vision") or {})),
        web_search=WebSearchSettings(**(raw.get("web_search") or {})),
    )
    _apply_env(settings)
    return settings


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def _apply_env(s: Settings) -> None:
    """배포 환경 변수로 덮어쓴다 (Railway 등). 비밀값(API 키·관리자 토큰)은 원래부터 환경 변수로만 받는다.

    DANBI_DATA_DIR      쓰기 가능한 영구 저장소 (추적 DB·크롤링 캐시). 예: Railway Volume /data
    DANBI_TRUST_PROXY   1이면 X-Forwarded-For를 믿는다 (Railway처럼 프록시 뒤일 때)
    DANBI_PROXY_HOPS    앞단 프록시 수 (기본 1)
    DANBI_ENABLE_DOCS   1이면 /api/docs를 연다
    DANBI_ALLOW_ANONYMOUS  1이면 로그인 없이도 채팅 (로컬 개발용, 공모전 심사 기간처럼 잠깐 열 때도)
    DANBI_PER_USER_PER_DAY 1인 하루 질문 수. 0이면 1인 하루 제한을 끈다 (분당·서비스 전체 상한은 그대로)
    """
    import os

    if data := os.environ.get("DANBI_DATA_DIR"):
        base = Path(data)
        s.ops.db_path = base / "danbi_ops.sqlite"
        s.crawler.cache_path = base / "cache" / "danbi_cache.sqlite"
    if "DANBI_TRUST_PROXY" in os.environ:
        s.ops.trust_proxy_headers = _truthy(os.environ["DANBI_TRUST_PROXY"])
    if hops := os.environ.get("DANBI_PROXY_HOPS"):
        s.ops.proxy_hops = max(1, int(hops))
    s.enable_docs = _truthy(os.environ.get("DANBI_ENABLE_DOCS"))
    if "DANBI_ALLOW_ANONYMOUS" in os.environ:
        s.auth.allow_anonymous = _truthy(os.environ["DANBI_ALLOW_ANONYMOUS"])
    if (n := os.environ.get("DANBI_PER_USER_PER_DAY", "").strip()):
        s.limits.per_user_per_day = int(n)
