from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from amodeling.main import app
from amodeling.secrets import decrypt_secret, encrypt_secret
from amodeling.services.paths import safe_path


def test_secret_roundtrip_is_encrypted_at_rest():
    encrypted = encrypt_secret("test-private-value")
    assert encrypted != "test-private-value"
    assert "test-private-value" not in encrypted
    assert decrypt_secret(encrypted) == "test-private-value"


def test_workspace_path_traversal_is_rejected(tmp_path: Path):
    with pytest.raises(ValueError):
        safe_path(tmp_path, "../outside.txt")


def test_connection_api_never_returns_plaintext_key():
    with TestClient(app) as client:
        response = client.post(
            "/api/connections",
            json={
                "name": "secure profile",
                "base_url": "https://gateway.example/v1",
                "api_key": "test-never-return-this",
                "default_model": "gpt-test",
                "custom_headers": {},
                "timeout": 300,
            },
        )
        assert response.status_code == 200
        serialized = response.text
        assert "test-never-return-this" not in serialized
        assert response.json()["has_api_key"] is True
