"""Provide shared backend settings utilities for NeuroCade."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_base_url: str = Field(default="http://localhost:8000", alias="APP_BASE_URL")
    deployment_profile: str = Field(default="local", alias="DEPLOYMENT_PROFILE")
    neurocade_runtime: str = Field(default="", alias="NEUROCADE_RUNTIME")
    app_allowed_hosts: str = Field(default="", alias="APP_ALLOWED_HOSTS")

    mcp_enabled: bool = Field(default=False, alias="NEUROCADE_MCP_ENABLED")
    mcp_access: str = Field(default="standard", alias="NEUROCADE_MCP_ACCESS")
    app_http_bind: str = Field(default="127.0.0.1", alias="APP_HTTP_BIND")
    mcp_approval_seconds: int = Field(default=900, ge=30, le=86400, alias="NEUROCADE_MCP_APPROVAL_SECONDS")

    database_url: str | None = Field(default=None, alias="DATABASE_URL")

    fs_data_root: Path = Field(default=ROOT_DIR / "neurocade-data", alias="HOST_DATA_DIR")
    dicom_conversion_timeout_seconds: int = Field(default=300, alias="DICOM_CONVERSION_TIMEOUT_SECONDS")
    pacs_enabled: bool = False
    pacs_workspace_ids: str = ""
    pacs_source_id: str = "hospital-pacs"
    pacs_base_url: str = ""
    pacs_qido_prefix: str | None = None
    pacs_wado_prefix: str | None = None
    pacs_token_url: str = ""
    pacs_client_id: str = ""
    pacs_client_secret: str = Field(default="", repr=False)
    pacs_scope: str = ""
    pacs_ca_bundle: str | None = None
    pacs_max_instance_bytes: int = Field(default=512 * 1024 * 1024, gt=0)
    pacs_max_import_bytes: int = Field(default=8 * 1024 * 1024 * 1024, gt=0)
    pacs_max_instances: int = Field(default=10000, gt=0)
    pacs_max_series: int = Field(default=100, gt=0)
    pacs_max_pending: int = Field(default=10, gt=0)
    max_upload_file_size_bytes: int = Field(default=2 * 1024 * 1024 * 1024, alias="MAX_UPLOAD_FILE_SIZE_BYTES")
    max_upload_files: int = Field(default=30_000, gt=0, alias="MAX_UPLOAD_FILES")
    max_upload_batch_size_bytes: int = Field(default=512 * 1024 * 1024 * 1024, gt=0, alias="MAX_UPLOAD_BATCH_SIZE_BYTES")
    dicom_zip_max_entries: int = Field(default=30_000, gt=0, alias="DICOM_ZIP_MAX_ENTRIES")
    dicom_zip_max_expanded_bytes: int = Field(default=4 * 1024 * 1024 * 1024, alias="DICOM_ZIP_MAX_EXPANDED_BYTES")
    # CPU threads per workflow run: "auto" shares the tool container's cores
    # among the runs its queue allows at once, or a fixed positive number.
    workflow_threads: str = Field(default="auto", alias="WORKFLOW_THREADS")
    # Longest a command typed into a case terminal may run.
    terminal_command_timeout_s: float = Field(default=3600, gt=0, alias="TERMINAL_COMMAND_TIMEOUT_SECONDS")
    # Caps for one terminal command's container (Docker runtime).
    terminal_memory_mb: int = Field(default=8192, ge=64, alias="TERMINAL_MEMORY_MB")
    terminal_cpus: float = Field(default=2, ge=0.1, le=1024, alias="TERMINAL_CPUS")
    terminal_pids_limit: int = Field(default=512, ge=16, alias="TERMINAL_PIDS_LIMIT")

    @field_validator("workflow_threads", mode="before")
    @classmethod
    def _validate_workflow_threads(cls, value: object) -> str:
        text = str(value if value is not None else "auto").strip().lower() or "auto"
        if text != "auto" and not (text.isascii() and text.isdigit() and int(text) > 0):
            raise ValueError("WORKFLOW_THREADS must be auto or a positive whole number")
        return text

    clerk_publishable_key: str | None = Field(default=None, alias="CLERK_PUBLISHABLE_KEY")
    clerk_jwt_template: str | None = Field(default=None, alias="CLERK_JWT_TEMPLATE")
    clerk_secret_key: str | None = Field(default=None, alias="CLERK_SECRET_KEY")
    clerk_jwks_url: str | None = Field(default=None, alias="CLERK_JWKS_URL")
    clerk_issuer: str | None = Field(default=None, alias="CLERK_ISSUER")
    clerk_audience: str | None = Field(default=None, alias="CLERK_AUDIENCE")
    local_auth_enabled: bool = Field(default=False, alias="LOCAL_AUTH_ENABLED")
    local_auth_user_id: str = Field(default="local-user", alias="LOCAL_AUTH_USER_ID")
    local_auth_email: str = Field(default="local@example.com", alias="LOCAL_AUTH_EMAIL")
    local_auth_name: str = Field(default="Local User", alias="LOCAL_AUTH_NAME")
    chat_rate_limit_window_seconds: int = Field(default=60, alias="CHAT_RATE_LIMIT_WINDOW_SECONDS")
    chat_max_requests_per_window: int = Field(default=30, alias="CHAT_MAX_REQUESTS_PER_WINDOW")
    chat_max_concurrent_requests: int = Field(default=8, alias="CHAT_MAX_CONCURRENT_REQUESTS")
    chat_max_concurrent_per_key: int = Field(default=2, alias="CHAT_MAX_CONCURRENT_PER_KEY")
    job_history_retention_days: int = Field(default=30, alias="JOB_HISTORY_RETENTION_DAYS")
    assistant_turn_timeout_seconds: int = Field(default=600, alias="ASSISTANT_TURN_TIMEOUT_SECONDS", description="Maximum seconds without assistant or image preparation progress")
    assistant_workflow_wait_seconds: float = Field(default=300, gt=0, alias="ASSISTANT_WORKFLOW_WAIT_SECONDS")
    assistant_gui_ack_wait_seconds: float = Field(default=10, gt=0, alias="ASSISTANT_GUI_ACK_WAIT_SECONDS")
    assistant_max_rounds: int = Field(default=0, ge=0, alias="ASSISTANT_MAX_ROUNDS", description="Maximum model/tool rounds; 0 disables the round limit.")
    assistant_history_max_messages: int = Field(default=40, ge=1, alias="ASSISTANT_HISTORY_MAX_MESSAGES")
    assistant_history_max_characters: int = Field(default=120_000, ge=1000, alias="ASSISTANT_HISTORY_MAX_CHARACTERS")
    assistant_history_max_tokens: int = Field(default=30_000, ge=256, alias="ASSISTANT_HISTORY_MAX_TOKENS")
    assistant_history_keep_recent_tokens: int = Field(default=12_000, ge=128, alias="ASSISTANT_HISTORY_KEEP_RECENT_TOKENS")
    assistant_prompt_max_characters: int = Field(default=120_000, ge=20_000, alias="ASSISTANT_PROMPT_MAX_CHARACTERS")
    assistant_prompt_max_tokens: int = Field(default=30_000, ge=256, alias="ASSISTANT_PROMPT_MAX_TOKENS")
    assistant_history_display_limit: int = Field(default=200, alias="ASSISTANT_HISTORY_DISPLAY_LIMIT")
    monitoring_admin_user_ids: str = Field(default="", alias="MONITORING_ADMIN_USER_IDS")
    monitoring_active_window_minutes: int = Field(default=15, alias="MONITORING_ACTIVE_WINDOW_MINUTES")
    monitoring_event_retention_days: int = Field(default=30, alias="MONITORING_EVENT_RETENTION_DAYS")
    llm_backend_url: str = Field(default="", alias="LLM_BACKEND_URL")
    llm_backend_api_key: str | None = Field(default="", alias="LLM_BACKEND_API_KEY")
    llm_backend_model: str = Field(default="Qwen/Qwen3.6-35B-A3B", alias="LLM_BACKEND_MODEL")
    llm_provider_default: str = Field(default="openai-compatible", alias="LLM_PROVIDER_DEFAULT")
    llm_disable_thinking: bool = Field(default=False, alias="LLM_DISABLE_THINKING")
    anthropic_api_key: str | None = Field(default=None, alias="ANTHROPIC_API_KEY")
    anthropic_model: str | None = Field(default=None, alias="ANTHROPIC_MODEL")
    google_api_key: str | None = Field(default=None, alias="GOOGLE_API_KEY")
    google_model: str | None = Field(default=None, alias="GOOGLE_MODEL")
    ollama_base_url: str = Field(default="http://ollama:11434", alias="OLLAMA_BASE_URL")
    ollama_model: str | None = Field(default=None, alias="OLLAMA_MODEL")

    @property
    def outputs_dir(self) -> Path:
        """Directory for generated neuroimaging outputs."""
        return self.fs_data_root / "output"

    @property
    def sqlalchemy_database_url(self) -> str:
        """Return the configured SQLAlchemy URL, defaulting to a local SQLite file."""
        if self.database_url:
            return self.database_url
        return f"sqlite+pysqlite:///{self.fs_data_root / 'neurocade.db'}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings and ensure the output directory exists."""
    settings = Settings()
    settings.outputs_dir.mkdir(parents=True, exist_ok=True)
    return settings
