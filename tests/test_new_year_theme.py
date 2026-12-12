from wms.extensions import db
from wms.models import AppSetting, User


def test_new_year_theme_is_enabled_by_default(client_logged_in):
    html = client_logged_in.get("/movement/").get_data(as_text=True)

    assert '<body class="new-year-theme">' in html
    assert "С наступающим!" in html
    assert "🎁" in html
    assert "seasonal-snowflakes" in html
    assert html.count("<span>❄</span>") >= 12


def test_admin_can_disable_and_enable_new_year_theme(client_logged_in):
    response = client_logged_in.post(
        "/settings/new-year-theme", data={}, follow_redirects=True
    )
    html = response.get_data(as_text=True)
    assert "Новогоднее оформление отключено" in html
    assert '<body class="">' in html
    assert "С наступающим!" not in html
    assert db.session.get(AppSetting, "new_year_theme_enabled").value == "0"

    response = client_logged_in.post(
        "/settings/new-year-theme", data={"enabled": "on"}, follow_redirects=True
    )
    html = response.get_data(as_text=True)
    assert "Новогоднее оформление включено" in html
    assert '<body class="new-year-theme">' in html
    assert db.session.get(AppSetting, "new_year_theme_enabled").value == "1"


def test_regular_user_cannot_change_new_year_theme(db, client):
    user = User(username="season-worker", role="warehouse")
    user.set_password("x")
    db.session.add(user)
    db.session.commit()
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True

    response = client.post(
        "/settings/new-year-theme", data={}, follow_redirects=False
    )

    assert response.status_code == 302
    assert db.session.get(AppSetting, "new_year_theme_enabled") is None
