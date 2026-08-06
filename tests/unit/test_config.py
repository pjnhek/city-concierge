"""Config resolution rules.

`resolve_database_url` decides which database the whole application talks to,
so its precedence and its refusal to guess are both worth pinning down.
"""

from __future__ import annotations

import pytest

from app.config import (
    ModelConfig,
    Settings,
    build_database_url,
    load_model_config,
    resolve_database_url,
)


class TestResolveDatabaseUrl:
    def test_database_url_wins_over_postgres_parts(self):
        url = resolve_database_url(
            {
                "DATABASE_URL": "postgresql://explicit@host/explicit_db",
                "POSTGRES_USER": "ignored",
                "POSTGRES_PASSWORD": "ignored",
                "POSTGRES_DB": "ignored",
            }
        )
        assert url == "postgresql://explicit@host/explicit_db"

    def test_empty_database_url_falls_through_to_parts(self):
        # An exported-but-empty DATABASE_URL is a common shell accident; it
        # must not shadow a working POSTGRES_* set.
        url = resolve_database_url(
            {
                "DATABASE_URL": "",
                "POSTGRES_USER": "cc",
                "POSTGRES_PASSWORD": "pw",
                "POSTGRES_DB": "city_concierge",
            }
        )
        assert url == "postgresql://cc:pw@localhost:5432/city_concierge"

    def test_builds_from_postgres_parts_with_defaults(self):
        url = resolve_database_url(
            {"POSTGRES_USER": "cc", "POSTGRES_PASSWORD": "pw", "POSTGRES_DB": "city_concierge"}
        )
        assert url == "postgresql://cc:pw@localhost:5432/city_concierge"

    def test_honours_explicit_host_and_port(self):
        url = resolve_database_url(
            {
                "POSTGRES_USER": "cc",
                "POSTGRES_PASSWORD": "pw",
                "POSTGRES_DB": "city_concierge",
                "POSTGRES_HOST": "127.0.0.1",
                "POSTGRES_PORT": "5435",
            }
        )
        assert url == "postgresql://cc:pw@127.0.0.1:5435/city_concierge"

    @pytest.mark.parametrize(
        "env",
        [
            {},
            {"POSTGRES_USER": "cc"},
            {"POSTGRES_USER": "cc", "POSTGRES_PASSWORD": "pw"},
            {"POSTGRES_USER": "cc", "POSTGRES_DB": "city_concierge"},
            {"POSTGRES_PASSWORD": "pw", "POSTGRES_DB": "city_concierge"},
            # Present but empty is the same as absent.
            {"POSTGRES_USER": "", "POSTGRES_PASSWORD": "pw", "POSTGRES_DB": "db"},
        ],
    )
    def test_returns_none_on_partial_config(self, env):
        assert resolve_database_url(env) is None

    def test_ssl_params_become_query_string(self):
        url = resolve_database_url(
            {
                "POSTGRES_USER": "cc",
                "POSTGRES_PASSWORD": "pw",
                "POSTGRES_DB": "city_concierge",
                "POSTGRES_SSLMODE": "verify-full",
                "POSTGRES_SSLROOTCERT": "/certs/server-ca.pem",
            }
        )
        assert url == (
            "postgresql://cc:pw@localhost:5432/city_concierge"
            "?sslmode=verify-full&sslrootcert=%2Fcerts%2Fserver-ca.pem"
        )


class TestBuildDatabaseUrl:
    def test_percent_encodes_password(self):
        # `openssl rand -base64 24` (how the Oracle box's password is made)
        # emits +, / and = routinely.
        url = build_database_url(user="cc", password="a+b/c=d@e", dbname="city_concierge")
        assert url == "postgresql://cc:a%2Bb%2Fc%3Dd%40e@localhost:5432/city_concierge"

    def test_no_query_string_when_no_ssl_params(self):
        assert "?" not in build_database_url(user="cc", password="pw", dbname="db")


class TestSettings:
    def test_require_database_url_raises_when_unconfigured(self, monkeypatch):
        # `_env_file=None` skips the .env FILE but pydantic-settings still
        # reads the ambient environment, so this test used to pass only on a
        # machine with no DATABASE_URL exported. Since phase 03b there is a
        # local database and exporting DATABASE_URL is the normal state, which
        # turned a unit test into a coin flip. Clear the vars explicitly.
        for var in (
            "DATABASE_URL",
            "POSTGRES_USER",
            "POSTGRES_PASSWORD",
            "POSTGRES_DB",
        ):
            monkeypatch.delenv(var, raising=False)
        settings = Settings(_env_file=None)
        with pytest.raises(RuntimeError, match="No database configured"):
            settings.require_database_url()

    def test_require_database_url_returns_configured_url(self):
        settings = Settings(_env_file=None, database_url="postgresql://cc:pw@host/db")
        assert settings.require_database_url() == "postgresql://cc:pw@host/db"

    def test_no_mlflow_or_cloud_sql_fields_survive_the_port(self):
        # v1 made MLflow load-bearing at request time and assembled Cloud SQL
        # socket paths. Both are gone by design; a reintroduced field here
        # means the coupling came back.
        leftovers = {
            name
            for name in Settings.model_fields
            if "mlflow" in name or "cloud_sql" in name or "rag_model" in name
        }
        assert leftovers == set()


class TestLoadModelConfig:
    def test_defaults_when_file_missing(self, tmp_path):
        config = load_model_config(env={}, path=tmp_path / "absent.yaml")
        assert config == ModelConfig()

    def test_reads_yaml(self, tmp_path):
        path = tmp_path / "model.yaml"
        path.write_text(
            "provider: openai\n"
            "model: gpt-4o\n"
            "temperature: 0.3\n"
            "retrieval:\n"
            "  k: 12\n"
            "  embedding_table: place_embeddings\n"
        )
        config = load_model_config(env={}, path=path)
        assert (config.model, config.temperature, config.retrieval.k) == ("gpt-4o", 0.3, 12)

    def test_env_overrides_yaml(self, tmp_path):
        path = tmp_path / "model.yaml"
        path.write_text("provider: openai\nmodel: gpt-4o-mini\n")
        config = load_model_config(
            env={"LLM_MODEL": "gpt-5-mini", "LLM_TEMPERATURE": "0.7", "RETRIEVER_K": "3"},
            path=path,
        )
        assert (config.model, config.temperature, config.retrieval.k) == ("gpt-5-mini", 0.7, 3)

    def test_empty_env_var_does_not_override(self, tmp_path):
        path = tmp_path / "model.yaml"
        path.write_text("model: gpt-4o-mini\n")
        config = load_model_config(env={"LLM_MODEL": ""}, path=path)
        assert config.model == "gpt-4o-mini"

    def test_rejects_non_mapping_yaml(self, tmp_path):
        path = tmp_path / "model.yaml"
        path.write_text("- just\n- a\n- list\n")
        with pytest.raises(ValueError, match="must contain a YAML mapping"):
            load_model_config(env={}, path=path)

    def test_shipped_config_file_loads(self):
        # configs/model.yaml is the checked-in default; a typo in it would
        # only surface at runtime otherwise.
        config = load_model_config(env={})
        assert config.retrieval.embedding_table == "place_embeddings"
        assert config.embedding.dimensions == 1536
