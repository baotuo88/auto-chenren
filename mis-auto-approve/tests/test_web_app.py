from __future__ import annotations

def csrf(client) -> str:
    client.get("/login")
    with client.session_transaction() as session:
        return session["csrf_token"]


def login(client):
    token = csrf(client)
    return client.post(
        "/login", data={"csrf_token": token, "password": "admin-password"}
    )


def test_overview_requires_login(app_client):
    response = app_client.get("/")
    assert response.status_code == 302
    assert "/login" in response.location


def test_sidebar_pages_require_login(app_client):
    for path in (
        "/approve",
        "/history",
        "/settings",
        "/settings/network",
        "/settings/mis",
        "/settings/mail",
        "/settings/security",
    ):
        response = app_client.get(path)
        assert response.status_code == 302
        assert "/login" in response.location


def test_login_and_submit_manual_task(app_client):
    response = login(app_client)
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")
    assert app_client.get("/").status_code == 200
    assert app_client.get("/approve").status_code == 200
    assert app_client.get("/history").status_code == 200
    settings_index = app_client.get("/settings")
    assert settings_index.status_code == 302
    assert settings_index.headers["Location"].endswith("/settings/network")
    for path in (
        "/settings/network",
        "/settings/mis",
        "/settings/mail",
        "/settings/security",
    ):
        assert app_client.get(path).status_code == 200
    with app_client.session_transaction() as session:
        token = session["csrf_token"]

    response = app_client.post(
        "/tasks",
        data={
            "csrf_token": token,
            "material_code": "wh-a020-cn234",
            "confirmed_code": "WH-A020-CN234",
        },
    )

    assert response.status_code == 202
    task_id = response.get_json()["task_id"]
    task = app_client.get(f"/api/tasks/{task_id}").get_json()["task"]
    assert task["material_code"] == "WH-A020-CN234"
    assert task["status"] == "queued"


def test_settings_section_save_network(app_client):
    login(app_client)
    with app_client.session_transaction() as session:
        token = session["csrf_token"]
    response = app_client.post(
        "/settings/network",
        data={
            "csrf_token": token,
            "deploy_mode": "public",
            "internal_base_url": "http://192.168.9.9",
            "public_base_url": "http://www.cusmade.xyz:8008",
            "public_captcha": "on",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/settings/network")
    page = app_client.get("/settings/network").get_data(as_text=True)
    assert "www.cusmade.xyz:8008" in page
    assert 'value="public"' in page


def test_manual_task_rejects_confirmation_mismatch(app_client):
    login(app_client)
    with app_client.session_transaction() as session:
        token = session["csrf_token"]
    response = app_client.post(
        "/tasks",
        data={
            "csrf_token": token,
            "material_code": "WH-A020-CN234",
            "confirmed_code": "WH-A021-CN234",
        },
    )
    assert response.status_code == 400


def test_csrf_is_required(app_client):
    login(app_client)
    response = app_client.post(
        "/tasks",
        data={"material_code": "WH-A020-CN234", "confirmed_code": "WH-A020-CN234"},
    )
    assert response.status_code == 400
