from __future__ import annotations

from cryptography.fernet import Fernet

from settings_store import SettingsError, SettingsStore, merge_web_settings


def defaults():
    return {
        "deploy_mode": "auto",
        "profiles": {
            "internal": {"base_url": "http://192.168.9.9", "captcha": False},
            "public": {"base_url": "http://example.com:8008", "captcha": True},
        },
        "credentials": {"username": "user", "password": "secret"},
        "mail": {
            "enabled": False,
            "imap_host": "imap.example.com",
            "imap_port": 993,
            "username": "mail@example.com",
            "password": "mail-secret",
            "folder": "INBOX",
            "poll_interval_sec": 60,
        },
    }


def test_settings_are_encrypted_and_passwords_are_masked(tmp_path):
    path = tmp_path / "settings.enc"
    store = SettingsStore(path, Fernet.generate_key().decode(), defaults())
    store.initialize("admin-password")

    assert b"secret" not in path.read_bytes()
    assert store.verify_admin("admin-password")
    view = store.public_view()
    assert view["credentials"]["password"] == ""
    assert view["credentials"]["password_configured"] is True


def test_empty_password_fields_preserve_saved_passwords():
    current = defaults()
    form = {
        "deploy_mode": "internal",
        "internal_base_url": "http://192.168.9.9/",
        "public_base_url": "http://example.com:8008/",
        "public_captcha": "on",
        "mis_username": "new-user",
        "mis_password": "",
        "imap_host": "imap.example.com",
        "imap_port": "993",
        "mail_username": "mail@example.com",
        "mail_password": "",
        "mail_folder": "INBOX",
        "poll_interval_sec": "30",
    }

    result = merge_web_settings(current, form, section="all")

    assert result["credentials"]["password"] == "secret"
    assert result["mail"]["password"] == "mail-secret"
    assert result["profiles"]["internal"]["base_url"] == "http://192.168.9.9"


def test_section_merge_only_updates_target_group():
    current = defaults()
    result = merge_web_settings(
        current,
        {
            "deploy_mode": "public",
            "internal_base_url": "http://192.168.9.9",
            "public_base_url": "http://www.example.com:8008",
            "public_captcha": "on",
        },
        section="network",
    )
    assert result["deploy_mode"] == "public"
    assert result["credentials"]["username"] == "user"
    assert result["mail"]["enabled"] is False

    mis = merge_web_settings(
        result,
        {"mis_username": "new-user", "mis_password": ""},
        section="mis",
    )
    assert mis["credentials"]["username"] == "new-user"
    assert mis["credentials"]["password"] == "secret"
    assert mis["deploy_mode"] == "public"


def test_enabled_mail_requires_password():
    current = defaults()
    current["mail"]["password"] = ""
    try:
        merge_web_settings(
            current,
            {
                "mail_enabled": "on",
                "imap_host": "imap.example.com",
                "imap_port": "993",
                "mail_username": "mail@example.com",
                "mail_password": "",
                "mail_folder": "INBOX",
                "poll_interval_sec": "60",
            },
            section="mail",
        )
        assert False, "expected SettingsError"
    except SettingsError as exc:
        assert "授权码" in str(exc) or "密码" in str(exc)


def test_mail_poll_interval_custom_and_bounds():
    current = defaults()
    result = merge_web_settings(
        current,
        {
            "mail_enabled": "",
            "imap_host": "imap.example.com",
            "imap_port": "993",
            "mail_username": "mail@example.com",
            "mail_password": "",
            "mail_folder": "INBOX",
            "poll_interval_sec": "120",
        },
        section="mail",
    )
    assert result["mail"]["poll_interval_sec"] == 120

    try:
        merge_web_settings(
            current,
            {
                "imap_host": "imap.example.com",
                "imap_port": "993",
                "mail_username": "mail@example.com",
                "mail_folder": "INBOX",
                "poll_interval_sec": "5",
            },
            section="mail",
        )
        assert False, "expected SettingsError for too small interval"
    except SettingsError as exc:
        assert "轮询间隔" in str(exc)
