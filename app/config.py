"""Environment-driven configuration.

Ported from v1 `app/config.py` with three deliberate removals:

  * MLflow fields — v1 made the model registry load-bearing at request time
    (`/chat` 503'd when it was unreachable) and model params came *only* from
    run params. v2 reads `configs/model.yaml` plus env, and nothing else.
  * Cloud SQL unix-socket assembly — v2's Postgres is on the same box, reached
    over the Docker network in production and an SSH tunnel in development.
  * The five-provider API-key zoo — v2 talks to provider SDKs directly and
    currently ships one provider. Adding a second is an env var and a branch,
    not an adapter layer.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlencode

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

MODEL_CONFIG_PATH = Path(__file__).resolve().parent.parent / "configs" / "model.yaml"


def build_database_url(
    *,
    user: str,
    password: str,
    dbname: str,
    host: str = "localhost",
    port: str | int = "5432",
    sslmode: str | None = None,
    sslrootcert: str | None = None,
) -> str:
    """Assemble a libpq URL, percent-encoding the password.

    The password is the only component that routinely contains URL-hostile
    characters — the Oracle box's is `openssl rand -base64 24`, which emits
    `+` and `/`.
    """
    encoded_password = quote_plus(password)
    query_params: dict[str, str] = {}

    if sslmode:
        query_params["sslmode"] = sslmode
    if sslrootcert:
        query_params["sslrootcert"] = sslrootcert

    database_url = f"postgresql://{user}:{encoded_password}@{host}:{port}/{dbname}"
    if query_params:
        return f"{database_url}?{urlencode(query_params, quote_via=quote_plus)}"
    return database_url


def resolve_database_url(env: Mapping[str, str | None]) -> str | None:
    """Resolve the database URL from a mapping, or None if it cannot be built.

    `DATABASE_URL` wins outright. The `POSTGRES_*` fallback only fires when
    user, password, and database name are *all* present — a partial set is
    treated as unconfigured rather than filled in with defaults, because
    connecting to the wrong database silently is worse than failing to start.
    """
    explicit = env.get("DATABASE_URL")
    if explicit:
        return explicit

    user = env.get("POSTGRES_USER")
    password = env.get("POSTGRES_PASSWORD")
    dbname = env.get("POSTGRES_DB")

    if not (user and password and dbname):
        return None

    return build_database_url(
        user=user,
        password=password,
        dbname=dbname,
        host=env.get("POSTGRES_HOST") or "localhost",
        port=env.get("POSTGRES_PORT") or "5432",
        sslmode=env.get("POSTGRES_SSLMODE"),
        sslrootcert=env.get("POSTGRES_SSLROOTCERT"),
    )


class EmbeddingConfig(BaseModel):
    provider: str = "openai"
    model: str = "text-embedding-3-small"
    dimensions: int = 1536


class RetrievalConfig(BaseModel):
    # Candidates handed to the composer per slot. Phase 03 declared this and
    # nothing read it; phase 04 gives it its intended meaning rather than
    # adding a second per-slot count beside a dead one. 8 is the phase-04
    # target: enough for the composer to have a real choice and for `repair`
    # to have a substitute, small enough to keep the prompt compact.
    k: int = 8
    # Below this, the relaxation ladder fires for that slot.
    min_candidates: int = 3
    embedding_table: str = "place_embeddings"


class StageConfig(BaseModel):
    """Per-stage overrides. Every field is optional; None means "inherit".

    `04-pipeline-backend.md` specified `parse:`/`compose:` blocks holding a
    full provider/model/temperature each. Phase 03 had already shipped those
    three flat at the top level, wired through `load_model_config` with env
    overrides and tests. Rather than run two config mechanisms, the stage
    blocks became sparse overrides on top of the flat values: a file that
    names no stage behaves exactly as it did in phase 03.
    """

    provider: str | None = None
    model: str | None = None
    temperature: float | None = None


class ResolvedStage(BaseModel):
    """A stage's effective settings after overrides are applied."""

    provider: str
    model: str
    temperature: float


class ModelConfig(BaseModel):
    """Resolved model configuration: `configs/model.yaml` with env on top."""

    provider: str = "openai"
    model: str = "gpt-5.4-mini"
    temperature: float = 0.0
    parse: StageConfig = Field(default_factory=StageConfig)
    compose: StageConfig = Field(default_factory=StageConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)

    def for_stage(self, stage: str) -> ResolvedStage:
        """Effective provider/model/temperature for one pipeline stage.

        Unknown stage names fall back to the flat defaults rather than
        raising: a stage added later should degrade to the configured model,
        not take the request down.
        """
        override: StageConfig = getattr(self, stage, None) or StageConfig()
        return ResolvedStage(
            provider=override.provider or self.provider,
            model=override.model or self.model,
            temperature=(
                self.temperature if override.temperature is None else override.temperature
            ),
        )


def load_model_config(
    env: Mapping[str, str | None] | None = None,
    path: Path | None = None,
) -> ModelConfig:
    """Read `configs/model.yaml`, then let env vars override it.

    The YAML is the checked-in default so a fresh clone runs without a
    populated `.env`; env wins so a deployment can retarget the model without
    a code change. A missing file is fine — the pydantic defaults are the same
    values the file ships with.
    """
    env = os.environ if env is None else env
    path = MODEL_CONFIG_PATH if path is None else path

    raw: dict[str, Any] = {}
    if path.is_file():
        loaded = yaml.safe_load(path.read_text()) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"{path} must contain a YAML mapping, got {type(loaded).__name__}.")
        raw = loaded

    config = ModelConfig.model_validate(raw)

    if provider := env.get("LLM_PROVIDER"):
        config.provider = provider
    if model := env.get("LLM_MODEL"):
        config.model = model
    if temperature := env.get("LLM_TEMPERATURE"):
        config.temperature = float(temperature)
    if embedding_model := env.get("EMBEDDING_MODEL"):
        config.embedding.model = embedding_model
    if embedding_table := env.get("EMBEDDING_TABLE"):
        config.retrieval.embedding_table = embedding_table
    if retriever_k := env.get("RETRIEVER_K"):
        config.retrieval.k = int(retriever_k)
    if min_candidates := env.get("MIN_CANDIDATES"):
        config.retrieval.min_candidates = int(min_candidates)

    return config


class Settings(BaseSettings):
    """Secrets and connection details. Model choice lives in ModelConfig."""

    database_url: str | None = None
    postgres_db: str | None = None
    postgres_user: str | None = None
    postgres_password: str | None = None
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_sslmode: str | None = None
    postgres_sslrootcert: str | None = None

    api_title: str = "City Concierge API"
    api_version: str = "0.2.0"

    openai_api_key: str = ""
    # Ingest-time only (scripts/ingest_places.py); never read on the request path.
    google_places_api_key: str = ""
    # Routes API v2 for re-timing. Empty => the Directions service falls back to
    # haversine, which is graceful and needs no network.
    google_directions_api_key: str = ""

    db_pool_min_connections: int = 0
    db_pool_max_connections: int = 10

    # Daily caps on the pipeline endpoints. 0 disables a counter; both default
    # to 0 so a laptop run, the eval harness and the smoke script are never
    # refused by a limiter they did not ask for. The deployment sets real
    # numbers -- see app/ratelimit.py and deploy/stack.env.example.
    chat_rate_limit_per_ip_per_day: int = 0
    chat_rate_limit_global_per_day: int = 0
    # Read the client address from X-Forwarded-For. True ONLY behind a reverse
    # proxy that appends it; direct-to-uvicorn this makes the per-IP cap
    # trivially spoofable.
    trust_proxy_headers: bool = False

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def resolved_database_url(self) -> str | None:
        return resolve_database_url(
            {
                "DATABASE_URL": self.database_url,
                "POSTGRES_DB": self.postgres_db,
                "POSTGRES_USER": self.postgres_user,
                "POSTGRES_PASSWORD": self.postgres_password,
                "POSTGRES_HOST": self.postgres_host,
                "POSTGRES_PORT": str(self.postgres_port),
                "POSTGRES_SSLMODE": self.postgres_sslmode,
                "POSTGRES_SSLROOTCERT": self.postgres_sslrootcert,
            }
        )

    def require_database_url(self) -> str:
        """Return the database URL or raise. Use wherever a default is dangerous."""
        url = self.resolved_database_url
        if not url:
            raise RuntimeError(
                "No database configured. Set DATABASE_URL, or all of POSTGRES_USER, "
                "POSTGRES_PASSWORD and POSTGRES_DB (see .env.example)."
            )
        return url


@lru_cache
def get_settings() -> Settings:
    return Settings()


@lru_cache
def get_model_config() -> ModelConfig:
    return load_model_config()
