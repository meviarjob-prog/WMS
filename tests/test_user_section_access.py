"""Точечный доступ к разделам для пользователей (User.allowed_sections,
см. auth.update_sections) — админ может ограничить не-админа конкретными
разделами верхнего меню; без настройки доступ остается полным (обратная
совместимость для уже существующих пользователей)."""

from wms.extensions import db
from wms.models import User


def _make_staff_user(allowed_sections=None):
    user = User(username="staffer", full_name="Складской", role="warehouse", allowed_sections=allowed_sections)
    user.set_password("x")
    db.session.add(user)
    db.session.commit()
    return user


def _login_as(client, user):
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True


def test_no_restriction_means_full_access(db, client):
    user = _make_staff_user(allowed_sections=None)
    _login_as(client, user)

    assert client.get("/movement/").status_code == 200
    assert client.get("/receiving/").status_code == 200
    assert client.get("/shipment-plan/").status_code == 200


def test_restricted_user_blocked_from_other_sections(db, client):
    user = _make_staff_user(allowed_sections="movement")
    _login_as(client, user)

    resp_ok = client.get("/movement/")
    assert resp_ok.status_code == 200

    resp_blocked = client.get("/receiving/", follow_redirects=True)
    html = resp_blocked.get_data(as_text=True)
    assert "не доступен" in html


def test_none_restriction_blocks_all_configurable_sections(db, client):
    user = _make_staff_user(allowed_sections="none")
    _login_as(client, user)

    for path in ("/movement/", "/receiving/", "/placement/", "/inventory/", "/shipment-plan/"):
        resp = client.get(path, follow_redirects=True)
        assert "не доступен" in resp.get_data(as_text=True)


def test_admin_bypasses_section_restriction(db, client, admin_user):
    admin_user.allowed_sections = "none"
    db.session.commit()
    _login_as(client, admin_user)

    assert client.get("/movement/").status_code == 200


def test_marketplace_returns_available_to_admin_developer_and_warehouse(db, client, admin_user):
    """Возвраты доступны администратору, разработчику и складским сотрудникам."""
    _login_as(client, admin_user)
    admin_response = client.get("/marketplace-returns/")
    assert admin_response.status_code == 200

    developer = User.query.filter_by(role="developer").first()
    assert developer is not None
    assert developer.has_section_access("marketplace_returns")
    assert developer.has_section_access("movement")
    assert developer.can_view_movements()

    warehouse_user = _make_staff_user()
    assert warehouse_user.has_section_access("marketplace_returns")
    _login_as(client, warehouse_user)
    warehouse_response = client.get("/marketplace-returns/")
    assert warehouse_response.status_code == 200


def test_restricted_warehouse_still_sees_marketplace_returns(db, client):
    """Доступ к возвратам не пропадает из-за точечного списка разделов."""
    user = _make_staff_user(allowed_sections="movement")
    _login_as(client, user)

    response = client.get("/marketplace-returns/")
    assert response.status_code == 200


def test_developer_role_is_not_assignable_from_role_update(db, client_logged_in):
    user = _make_staff_user()
    response = client_logged_in.post(
        f"/users/{user.id}/role", data={"role": "developer"}, follow_redirects=True
    )
    assert response.status_code == 200
    assert User.query.get(user.id).role == "warehouse"
    assert "Некорректная роль" in response.get_data(as_text=True)


def test_nav_hides_restricted_sections(db, client):
    user = _make_staff_user(allowed_sections="movement")
    _login_as(client, user)

    html = client.get("/movement/").get_data(as_text=True)
    assert 'class="navbar navbar-expand-lg navbar-dark bg-dark mb-4 sticky-top shadow-sm"' in html
    assert 'href="/movement/">Перемещение</a>' in html
    assert 'href="/receiving/">Приемка</a>' not in html
    assert 'href="/inventory/">Инвентаризация</a>' not in html


def test_update_sections_route_sets_restriction(db, client_logged_in):
    user = _make_staff_user(allowed_sections=None)

    resp = client_logged_in.post(
        f"/users/{user.id}/sections",
        data={"mode": "restricted", "section_movement": "on", "section_receiving": "on"},
    )
    assert resp.status_code == 302

    user = User.query.get(user.id)
    assert user.allowed_sections in ("movement,receiving", "receiving,movement")
    assert user.has_section_access("movement")
    assert not user.has_section_access("placement")


def test_update_sections_route_full_access_clears_restriction(db, client_logged_in):
    user = _make_staff_user(allowed_sections="movement")

    client_logged_in.post(f"/users/{user.id}/sections", data={"mode": "full"})

    user = User.query.get(user.id)
    assert user.allowed_sections is None
    assert user.has_section_access("placement")


def test_onboarding_guide_link_visible_regardless_of_section_access(db, client_logged_in):
    """Значок «🎓 Обучение» — ссылка на внутреннюю страницу сайта с
    инструкцией для новых сотрудников, не связана с section access —
    должна быть видна вообще любому вошедшему пользователю, включая
    жестко ограниченного по разделам, у которого большая часть меню
    скрыта."""
    user = _make_staff_user(allowed_sections="none")
    _login_as(client_logged_in, user)

    html = client_logged_in.get("/movement/", follow_redirects=True).get_data(as_text=True)
    assert "Обучение" in html
    assert 'href="/onboarding/"' in html
