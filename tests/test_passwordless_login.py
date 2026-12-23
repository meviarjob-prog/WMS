from urllib.parse import urlsplit

from wms.extensions import db
from wms.models import AppSetting, User


def _clear_login(client):
    with client.session_transaction() as sess:
        sess.clear()


def test_admin_can_create_use_and_revoke_passwordless_link(client_logged_in):
    user = User(username="ЛогистИИ", role="warehouse", is_admin=True)
    user.set_password("not-used-by-link")
    db.session.add(user)
    db.session.commit()

    response = client_logged_in.post(f"/users/{user.id}/passwordless-login")
    assert response.status_code == 302
    with client_logged_in.session_transaction() as sess:
        generated = dict(sess["generated_passwordless_login"])
    path = urlsplit(generated["url"]).path
    assert f"/login/passwordless/{user.id}/" in path

    setting = db.session.get(AppSetting, f"passwordless_login_{user.id}")
    token = path.rsplit("/", 1)[-1]
    assert setting is not None
    assert token not in setting.value

    _clear_login(client_logged_in)
    response = client_logged_in.get(path)
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")
    with client_logged_in.session_transaction() as sess:
        assert sess["_user_id"] == str(user.id)
        assert sess["session_version"] == (user.session_version or 0)

    _clear_login(client_logged_in)
    response = client_logged_in.get(f"/login/passwordless/{user.id}/wrong-token")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")
    with client_logged_in.session_transaction() as sess:
        assert "_user_id" not in sess

    # Администратор отключает ссылку — сохраненный URL сразу перестает работать.
    admin = User.query.filter_by(username="admin").first()
    with client_logged_in.session_transaction() as sess:
        sess["_user_id"] = str(admin.id)
        sess["_fresh"] = True
        sess["session_version"] = admin.session_version or 0
    response = client_logged_in.post(
        f"/users/{user.id}/passwordless-login", data={"action": "revoke"}
    )
    assert response.status_code == 302
    assert db.session.get(AppSetting, f"passwordless_login_{user.id}") is None

    _clear_login(client_logged_in)
    response = client_logged_in.get(path)
    assert response.headers["Location"].endswith("/login")


def test_passwordless_link_does_not_open_disabled_user(client_logged_in):
    user = User(username="disabled-link-user", role="warehouse")
    user.set_password("password")
    db.session.add(user)
    db.session.commit()

    client_logged_in.post(f"/users/{user.id}/passwordless-login")
    with client_logged_in.session_transaction() as sess:
        path = urlsplit(sess["generated_passwordless_login"]["url"]).path
    user.is_active_user = False
    db.session.commit()

    _clear_login(client_logged_in)
    response = client_logged_in.get(path)
    assert response.headers["Location"].endswith("/login")
    with client_logged_in.session_transaction() as sess:
        assert "_user_id" not in sess
