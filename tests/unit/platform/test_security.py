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
