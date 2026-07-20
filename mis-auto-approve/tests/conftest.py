from __future__ import annotations

import pytest
from cryptography.fernet import Fernet
from pathlib import Path

from web_app import create_app


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def app_client(tmp_path):
    project_config = tmp_path / "config.yaml"
    project_config.write_text(
        (ROOT / "config.example.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-session-secret",
            "CONFIG_PATH": str(project_config),
            "SETTINGS_PATH": str(tmp_path / "settings.enc"),
            "TASK_DB_PATH": str(tmp_path / "tasks.db"),
            "CONFIG_KEY": Fernet.generate_key().decode(),
            "ADMIN_PASSWORD": "admin-password",
        }
    )
    return app.test_client()
