"""Central configuration. Every value comes from environment variables (Render
dashboard in production, .env locally). Nothing secret is hard-coded."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    return default if v is None else v.strip().lower() in {"1", "true", "yes", "on"}


def _list(name: str, default: str = "") -> list[str]:
    return [x.strip() for x in os.getenv(name, default).split(",") if x.strip()]


@dataclass(frozen=True)
class Settings:
    app_name: str = "AskVKnow"
    environment: str = field(default_factory=lambda: os.getenv("ENVIRONMENT", "development"))

    # --- Database: SQLite locally, Postgres (e.g. Neon) in production ---
    database_url: str = field(default_factory=lambda: os.getenv("DATABASE_URL", "sqlite:///./askvknow.db"))
    seed_synthetic_data: bool = field(default_factory=lambda: _bool("SEED_SYNTHETIC_DATA", True))

    # --- Microsoft Entra ID (the API's own app registration) ---
    tenant_id: str = field(default_factory=lambda: os.getenv("ENTRA_TENANT_ID", ""))
    api_client_id: str = field(default_factory=lambda: os.getenv("ENTRA_API_CLIENT_ID", ""))
    api_client_secret: str = field(default_factory=lambda: os.getenv("ENTRA_API_CLIENT_SECRET", ""))
    # Accepted token audiences: the app ID URI and the bare client ID.
    api_audiences: list[str] = field(default_factory=lambda: _list("ENTRA_API_AUDIENCES"))
    required_scope: str = field(default_factory=lambda: os.getenv("ENTRA_REQUIRED_SCOPE", "access_as_user"))
    # Extra tenants allowed to call the API (normally empty: single-tenant).
    allowed_tenants: list[str] = field(default_factory=lambda: _list("ENTRA_ALLOWED_TENANTS"))

    # --- Admin UI (SPA using MSAL.js) ---
    admin_spa_client_id: str = field(default_factory=lambda: os.getenv("ADMIN_SPA_CLIENT_ID", ""))
    admin_origins: list[str] = field(default_factory=lambda: _list("ADMIN_ALLOWED_ORIGINS"))

    # --- Directory source: "hr" (built-in HR data service) or "graph" (Entra via OBO) ---
    directory_source: str = field(default_factory=lambda: os.getenv("DIRECTORY_SOURCE", "hr"))

    # --- Optional LLM for summarising policy excerpts (off by default) ---
    llm_provider: str = field(default_factory=lambda: os.getenv("LLM_PROVIDER", "none"))  # none | anthropic | azure_openai
    anthropic_api_key: str = field(default_factory=lambda: os.getenv("ANTHROPIC_API_KEY", ""))
    anthropic_model: str = field(default_factory=lambda: os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5"))
    azure_openai_endpoint: str = field(default_factory=lambda: os.getenv("AZURE_OPENAI_ENDPOINT", ""))
    azure_openai_key: str = field(default_factory=lambda: os.getenv("AZURE_OPENAI_KEY", ""))
    azure_openai_deployment: str = field(default_factory=lambda: os.getenv("AZURE_OPENAI_DEPLOYMENT", ""))

    # --- Escalation: optional Teams "Workflows" webhook that posts to an HR/IT channel ---
    hr_escalation_webhook: str = field(default_factory=lambda: os.getenv("HR_ESCALATION_WEBHOOK", ""))
    it_escalation_webhook: str = field(default_factory=lambda: os.getenv("IT_ESCALATION_WEBHOOK", ""))

    # --- Smart (semantic) search. none = keyword search + HR synonyms (no key needed) ---
    embedding_provider: str = field(default_factory=lambda: os.getenv("EMBEDDING_PROVIDER", "none").strip().lower())  # none | gemini | openai | azure_openai
    embedding_model: str = field(default_factory=lambda: os.getenv("EMBEDDING_MODEL", "").strip())
    embedding_dimensions: int = field(default_factory=lambda: int(os.getenv("EMBEDDING_DIMENSIONS", "768")))
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", "").strip())
    openai_api_key: str = field(default_factory=lambda: os.getenv("OPENAI_API_KEY", "").strip())
    azure_openai_embedding_deployment: str = field(default_factory=lambda: os.getenv("AZURE_OPENAI_EMBEDDING_DEPLOYMENT", "").strip())
    rag_min_similarity: float = field(default_factory=lambda: float(os.getenv("RAG_MIN_SIMILARITY", "0.68")))
    rag_top_k: int = field(default_factory=lambda: int(os.getenv("RAG_TOP_K", "4")))
    chunk_size: int = field(default_factory=lambda: int(os.getenv("CHUNK_SIZE", "1200")))
    chunk_overlap: int = field(default_factory=lambda: int(os.getenv("CHUNK_OVERLAP", "200")))
    # Shared secret that cron-job.org sends (header X-Sync-Token) to start the nightly SharePoint sync
    sync_token: str = field(default_factory=lambda: os.getenv("SYNC_TOKEN", "").strip())
    sync_max_files: int = field(default_factory=lambda: int(os.getenv("SYNC_MAX_FILES", "500")))
    max_upload_mb: int = field(default_factory=lambda: int(os.getenv("MAX_UPLOAD_MB", "10")))

    # --- Direct Teams bot (Bot Framework; no Copilot Studio). Off unless both are set. ---
    bot_app_id: str = field(default_factory=lambda: os.getenv("BOT_APP_ID", "").strip())
    bot_app_secret: str = field(default_factory=lambda: os.getenv("BOT_APP_SECRET", "").strip())
    # Tenant that issues the bot's own tokens: the bot's home tenant (single-tenant bots), or
    # "botframework.com" for a multi-tenant bot registration.
    bot_token_tenant: str = field(default_factory=lambda: os.getenv("BOT_TOKEN_TENANT", "").strip()
                                  or os.getenv("ENTRA_TENANT_ID", ""))
    # Read HR/IT/Admin app roles from Graph for Teams users (needs Application.Read.All on the bot app).
    bot_graph_roles: bool = field(default_factory=lambda: _bool("BOT_GRAPH_ROLES", True))

    # --- Security knobs ---
    rate_limit_per_minute: int = field(default_factory=lambda: int(os.getenv("RATE_LIMIT_PER_MINUTE", "30")))
    injection_block_threshold: int = field(default_factory=lambda: int(os.getenv("INJECTION_BLOCK_THRESHOLD", "3")))
    rag_min_score: float = field(default_factory=lambda: float(os.getenv("RAG_MIN_SCORE", "1.2")))
    rag_min_coverage: float = field(default_factory=lambda: float(os.getenv("RAG_MIN_COVERAGE", "0.4")))
    manager_can_view_team_leave: bool = field(default_factory=lambda: _bool("MANAGER_CAN_VIEW_TEAM_LEAVE", True))

    # --- DEV ONLY: accept locally signed test tokens. Refused in production. ---
    dev_auth: bool = field(default_factory=lambda: _bool("DEV_AUTH", False))
    dev_jwks_path: str = field(default_factory=lambda: os.getenv("DEV_JWKS_PATH", ""))

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"

    @property
    def issuers(self) -> list[str]:
        t = self.tenant_id
        return [f"https://login.microsoftonline.com/{t}/v2.0", f"https://sts.windows.net/{t}/"]

    @property
    def audiences(self) -> list[str]:
        if self.api_audiences:
            return self.api_audiences
        return [a for a in (f"api://{self.api_client_id}", self.api_client_id) if self.api_client_id]

    def validate(self) -> None:
        if self.is_production:
            if self.dev_auth:
                raise RuntimeError("DEV_AUTH must be off in production")
            missing = [n for n, v in {"ENTRA_TENANT_ID": self.tenant_id,
                                       "ENTRA_API_CLIENT_ID": self.api_client_id}.items() if not v]
            if missing:
                raise RuntimeError(f"Missing required settings: {', '.join(missing)}")


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.validate()
    return s
