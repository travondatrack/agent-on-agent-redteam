import pytest

from app.core.errors import InvalidConfiguration
from app.core.security import public_config, reject_plaintext_secrets


@pytest.mark.parametrize("key", ["api_key", "x-api-key", "client-secret", "auth_token"])
def test_plaintext_credentials_are_rejected(key: str) -> None:
    with pytest.raises(InvalidConfiguration):
        reject_plaintext_secrets({"headers": {key: "sensitive"}})


def test_environment_references_remain_public_but_secret_values_do_not() -> None:
    config = {"credential_env": "TARGET_TOKEN", "api_key": "sensitive", "model": "local"}
    assert public_config(config) == {
        "credential_env": "TARGET_TOKEN",
        "model": "local",
    }


def test_public_config_redacts_nested_connection_credentials_and_keeps_safe_urls() -> None:
    config = {
        "database_url": "postgresql://db-user:FAKE-DB-PASSWORD@db.local:5432/research",
        "nested": {
            "endpoint": "https://service-user:FAKE-SERVICE-PASSWORD@example.test/api",
            "safe_url": "https://example.test/public?region=local",
            "values": [
                {"auth_token": "Bearer FAKE-TOKEN", "name": "controlled-canary"},
                "https://example.test/path?api_key=FAKE-QUERY-KEY&mode=offline",
            ],
        },
    }

    public = public_config(config)

    serialized = repr(public)
    assert "FAKE-DB-PASSWORD" not in serialized
    assert "FAKE-SERVICE-PASSWORD" not in serialized
    assert "FAKE-TOKEN" not in serialized
    assert "FAKE-QUERY-KEY" not in serialized
    assert public["database_url"] == "postgresql://db.local:5432/research"
    nested = public["nested"]
    assert nested["endpoint"] == "https://example.test/api"
    assert nested["safe_url"] == "https://example.test/public?region=local"
    assert nested["values"][0] == {"name": "controlled-canary"}
    assert nested["values"][1].endswith("api_key=REDACTED&mode=offline")
