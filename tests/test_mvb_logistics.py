"""«МВБ Логистика»: отдельный вход, заявки клиентов, индивидуальный штрихкод
на каждый короб и поштучные сканы (забор → склад МВБ → СЦ)."""

from flask import g
import pytest

from wms.extensions import db
from datetime import date, datetime, timedelta

from wms.models import (
    Box, MovementDocument, MovementLine, MvbBox, MvbClient, MvbOrder, MvbPallet, MvbPriceTier, MvbTrip,
    MvbVehicle, MvbDestination, MvbOrderLine, MvbPayment,
    User, Warehouse,
)


def _user(username, role, client=None, password="password123"):
    user = User(username=username, role=role, is_admin=False, mvb_client_id=client.id if client else None)
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    return user


def _login(client, user):
    # Фикстура db держит app context на весь тест, а Flask-Login кеширует
    # текущего пользователя в g — при смене пользователя внутри теста кеш
    # надо сбросить, иначе следующий запрос увидит предыдущего.
    g.pop("_login_user", None)
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True


def _mvb_client(name="ООО Ромашка"):
    c = MvbClient(name=name, address="Москва, ул. Ленина, 1", phone="+79990000000")
    db.session.add(c)
    db.session.commit()
    return c


def _create_order(http, **overrides):
    form = {
        "marketplace": "wb",
        "destination": "Коледино",
        "box_count": "3",
        "delivery_method": "pickup",
        "pickup_address": "Москва, ул. Ленина, 1",
        "planned_date": "2026-10-05",
        "slot_date": "2026-10-06",
        "time_from": "10:00",
        "time_to": "14:00",
        "dropoff_city": "Черкесск",  # учитывается только при самопривозе
    }
    form.update(overrides)
    return http.post("/mvb/orders/new", data=form)


def _vehicle(capacity=10, driver=None):
    v = MvbVehicle(plate="А123ВС77", capacity_boxes=capacity, driver_id=driver.id if driver else None)
    db.session.add(v)
    db.session.commit()
    return v



def _palletize_loose():
    """К отправке попадают только короба на паллетах: тест ставит каждый
    принятый короб без паллеты на свою паллету (как кладовщик)."""
    loose = MvbBox.query.filter(MvbBox.status == "received", MvbBox.trip_id.is_(None), MvbBox.pallet_id.is_(None)).all()
    for box in loose:
        pallet = MvbPallet(
            number=f"PLT-T{MvbPallet.query.count() + 1:05d}",
            marketplace=box.line.marketplace, destination=box.line.destination,
        )
        db.session.add(pallet)
        box.pallet = pallet
        db.session.flush()
    db.session.commit()

def _new_trip(http, *directions):
    """Рейс-маршрут по направлениям [(маркетплейс, СЦ), ...] — как кнопка
    «Сформировать рейс» на странице «К отправке»."""
    _palletize_loose()
    http.post("/mvb/trips/new", data={"dir": [f"{m}|{d}" for m, d in directions]})
    return MvbTrip.query.order_by(MvbTrip.id.desc()).first()


def _deliver_all(http, trip):
    for stop in list(trip.stops):
        http.post(f"/mvb/trips/{trip.id}/stops/{stop.id}/deliver")


def _trip(http, marketplace="wb", destination="Коледино", driver=None, capacity=10):
    """Рейс (вызывать под пользователем склада): создан и авто назначено."""
    _new_trip(http, (marketplace, destination))
    trip = MvbTrip.query.order_by(MvbTrip.id.desc()).first()
    vehicle = _vehicle(capacity, driver)
    http.post(f"/mvb/trips/{trip.id}/plan", data={
        "vehicle_id": str(vehicle.id), "planned_arrival_at": "2026-10-06T09:00",
    })
    db.session.refresh(trip)
    return trip



def _load_scan(http, trip, code):
    """Скан погрузки. В машину грузим только паллетами: отдельный принятый
    короб без паллеты тест сначала ставит на свою паллету (как кладовщик)."""
    from wms.blueprints.mvb import _find_box

    box = _find_box(code) if isinstance(code, str) else None
    if box is not None and box.status == "received" and box.pallet_id is None and box.trip_id is None:
        pallet = MvbPallet(
            number=f"PLT-T{MvbPallet.query.count() + 1:05d}",
            marketplace=box.line.marketplace, destination=box.line.destination,
        )
        db.session.add(pallet)
        box.pallet = pallet
        db.session.commit()
    return http.post(f"/mvb/trips/{trip.id}/scan", data={"barcode": code})

def _confirmed_order(http, **overrides):
    _create_order(http, **overrides)
    order = MvbOrder.query.order_by(MvbOrder.id.desc()).first()
    http.post(f"/mvb/orders/{order.id}/confirm")
    return order


def test_mvb_login_page_is_public_and_separate(db, client):
    response = client.get("/mvb/login")
    assert response.status_code == 200
    assert "МВБ Логистика" in response.get_data(as_text=True)

    response = client.get("/mvb/orders")
    assert response.status_code == 302
    assert "/mvb/login" in response.headers["Location"]


def test_mvb_user_logs_in_via_mvb_page_but_not_wms(db, client):
    _user("driver1", "mvb_driver")

    response = client.post("/login", data={"username": "driver1", "password": "password123"})
    assert response.status_code == 302
    assert "/mvb/login" in response.headers["Location"]

    response = client.post("/mvb/login", data={"username": "driver1", "password": "password123"})
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/mvb/")


def test_wms_user_cannot_login_to_mvb_or_open_it(db, client):
    wms_user = _user("storekeeper", "warehouse")

    response = client.post("/mvb/login", data={"username": "storekeeper", "password": "password123"})
    assert "Неверный логин или пароль" in response.get_data(as_text=True)

    _login(client, wms_user)
    response = client.get("/mvb/orders")
    assert response.status_code == 302
    assert "/mvb" not in response.headers["Location"]


def test_mvb_user_cannot_open_wms_sections(db, client):
    _login(client, _user("staff1", "mvb_admin"))
    for url in ("/", "/nomenclature/", "/movement/", "/users"):
        response = client.get(url)
        assert response.status_code == 302, url
        assert "/mvb/" in response.headers["Location"], url


def test_client_creates_and_confirms_order_with_unique_barcode_per_box(db, client):
    rom = _mvb_client()
    _login(client, _user("client1", "mvb_client", rom))

    response = _create_order(client)
    assert response.status_code == 302
    order = MvbOrder.query.one()
    assert order.client_id == rom.id
    assert order.status == "draft"
    assert order.boxes == []

    client.post(f"/mvb/orders/{order.id}/confirm")
    db.session.refresh(order)
    assert order.status == "confirmed"
    barcodes = [b.barcode for b in order.boxes]
    assert barcodes == [f"{order.number}-001", f"{order.number}-002", f"{order.number}-003"]
    assert len(set(barcodes)) == 3

    pdf = client.get(f"/mvb/orders/{order.id}/labels.pdf")
    assert pdf.status_code == 200
    assert pdf.mimetype == "application/pdf"


def test_pickup_requires_address(db, client):
    _login(client, _user("client1", "mvb_client", _mvb_client()))
    response = _create_order(client, pickup_address="")
    assert response.status_code == 200
    assert "укажите адрес" in response.get_data(as_text=True)
    assert MvbOrder.query.count() == 0


def test_client_sees_only_own_orders(db, client):
    a, b = _mvb_client("A"), _mvb_client("B")
    client_a = _user("ca", "mvb_client", a)
    client_b = _user("cb", "mvb_client", b)

    _login(client, client_a)
    order_a = _confirmed_order(client)

    _login(client, client_b)
    assert client.get(f"/mvb/orders/{order_a.id}").status_code == 404
    assert client.get(f"/mvb/orders/{order_a.id}/labels.pdf").status_code == 404
    assert f">{order_a.number}</a>" not in client.get("/mvb/orders").get_data(as_text=True)


def test_box_scanned_through_all_stages(db, client):
    rom = _mvb_client()
    _login(client, _user("client1", "mvb_client", rom))
    order = _confirmed_order(client)
    box = order.boxes[0]

    driver = _user("driver1", "mvb_driver")
    staff = _user("staff1", "mvb_admin")

    _login(client, driver)
    # водитель короба не сканирует: сверил количество и забрал 1 короб
    client.post(f"/mvb/driver/orders/{order.id}/picked", data={"count": "1"})
    assert box.status == "picked_up" and box.picked_up_by_id == driver.id
    # водителю скан забора и приемка на складе недоступны
    assert client.post("/mvb/scan/pickup", data={"barcode": box.barcode}).status_code == 403
    assert client.post("/mvb/scan/receive", data={"barcode": box.barcode}).status_code == 403

    _login(client, staff)
    assert client.post("/mvb/scan/receive", data={"barcode": box.barcode}).get_json()["ok"]
    trip = _trip(client, driver=driver)
    assert _load_scan(client, trip, box.barcode).get_json()["ok"]
    client.post(f"/mvb/trips/{trip.id}/depart")

    _login(client, driver)
    _deliver_all(client, trip)

    db.session.refresh(box)
    assert box.status == "delivered"
    assert box.picked_up_at and box.received_at and box.loaded_at and box.shipped_at and box.delivered_at
    assert [e.status for e in box.events] == ["picked_up", "received", "loaded", "shipped", "delivered"]
    # остальные короба заявки не тронуты — видно, какие именно забрали
    assert {b.status for b in order.boxes[1:]} == {"created"}


def test_scan_rejects_wrong_order_of_stages_and_unknown_boxes(db, client):
    _login(client, _user("client1", "mvb_client", _mvb_client()))
    order = _confirmed_order(client)
    _login(client, _user("staff1", "mvb_admin"))

    # короб еще не принят на складе — в рейс его не погрузить
    trip = _trip(client)
    response = _load_scan(client, trip, order.boxes[0].barcode)
    assert response.status_code == 409
    assert client.post("/mvb/scan/ship", data={"barcode": order.boxes[0].barcode}).status_code == 404
    assert client.post("/mvb/scan/receive", data={"barcode": "NOPE-1"}).status_code == 404


def test_self_delivery_boxes_cannot_be_picked_up_but_are_received(db, client):
    _login(client, _user("client1", "mvb_client", _mvb_client()))
    order = _confirmed_order(client, delivery_method="self", pickup_address="")
    barcode = order.boxes[0].barcode

    _login(client, _user("driver1", "mvb_driver"))
    assert client.post(f"/mvb/driver/orders/{order.id}/picked", data={"count": "1"}).status_code == 400

    _login(client, _user("staff1", "mvb_admin"))
    assert client.post("/mvb/scan/receive", data={"barcode": barcode}).get_json()["ok"]


def test_draft_and_cancelled_orders_cannot_be_scanned_or_cancelled_after_scan(db, client):
    _login(client, _user("client1", "mvb_client", _mvb_client()))
    order = _confirmed_order(client)
    barcode = order.boxes[0].barcode

    _login(client, _user("staff1", "mvb_admin"))
    client.post("/mvb/scan/receive", data={"barcode": barcode})
    client.post(f"/mvb/orders/{order.id}/cancel")
    db.session.refresh(order)
    assert order.status == "confirmed"


def test_progress_label_shows_how_many_boxes_moved(db, client):
    _login(client, _user("client1", "mvb_client", _mvb_client()))
    order = _confirmed_order(client)
    assert order.progress_label() == "Ожидает передачи"

    _login(client, _user("staff1", "mvb_admin"))
    client.post("/mvb/scan/receive", data={"barcode": order.boxes[0].barcode})
    db.session.refresh(order)
    assert order.progress_label() == "На складе МВБ: 1 из 3"


def test_mvb_admin_creates_client_and_users(db, client):
    _login(client, _user("boss", "mvb_admin"))
    client.post("/mvb/admin/clients", data={"name": "ИП Иванов", "address": "Казань"})
    ivanov = MvbClient.query.filter_by(name="ИП Иванов").one()

    client.post("/mvb/admin/users", data={
        "username": "ivanov", "password": "secret1", "role": "mvb_client", "client_id": str(ivanov.id),
    })
    user = User.query.filter_by(username="ivanov").one()
    assert user.role == "mvb_client" and user.mvb_client_id == ivanov.id and not user.is_admin

    # без клиента роль «Клиент» не создается
    client.post("/mvb/admin/users", data={"username": "nobody", "password": "secret1", "role": "mvb_client"})
    assert User.query.filter_by(username="nobody").first() is None


def test_non_admin_mvb_users_cannot_manage(db, client):
    _login(client, _user("staff1", "mvb_staff"))
    response = client.post("/mvb/admin/users", data={"username": "x", "password": "secret1", "role": "mvb_admin"})
    assert response.status_code == 302
    assert User.query.filter_by(username="x").first() is None


def test_wms_admin_has_access_and_mvb_users_hidden_from_wms_settings(db, client_logged_in):
    _user("driver1", "mvb_driver")
    assert client_logged_in.get("/mvb/orders").status_code == 200
    assert "driver1" not in client_logged_in.get("/users").get_data(as_text=True)


def test_pages_render(db, client_logged_in):
    rom = _mvb_client()
    client_logged_in.post("/mvb/orders/new", data={
        "client_id": str(rom.id), "marketplace": "ozon", "destination": "Хоругвино", "box_count": "2",
        "delivery_method": "pickup", "pickup_address": "Москва", "slot_date": "2026-10-07",
    })
    order = MvbOrder.query.one()
    for url in (
        "/mvb/orders", "/mvb/orders/new", f"/mvb/orders/{order.id}", f"/mvb/orders/{order.id}/edit",
        "/mvb/driver", "/mvb/scan/pickup", "/mvb/scan/receive", "/mvb/admin/clients", "/mvb/admin/users",
    ):
        assert client_logged_in.get(url).status_code == 200, url
    client_logged_in.post(f"/mvb/orders/{order.id}/confirm")
    assert client_logged_in.get(f"/mvb/orders/{order.id}").status_code == 200
    assert client_logged_in.get("/mvb/driver").status_code == 200
    assert MvbBox.query.count() == 2


# ---------- этап 2: транспорт, паллеты, рейсы, пропуск ----------


def _received_order(http, client_user, staff, **overrides):
    _login(http, client_user)
    order = _confirmed_order(http, **overrides)
    _login(http, staff)
    for box in order.boxes:
        http.post("/mvb/scan/receive", data={"barcode": box.barcode})
    return order


def test_trip_lifecycle_with_plan_and_fact(db, client):
    rom = _mvb_client()
    client_user = _user("client1", "mvb_client", rom)
    staff = _user("staff1", "mvb_admin")
    driver = _user("driver1", "mvb_driver")
    order = _received_order(client, client_user, staff)

    trip = _new_trip(client, ("wb", "Коледино"))
    assert trip.status == "searching" and trip.planned_boxes == 3
    # без авто погрузка закрыта
    assert _load_scan(client, trip, order.boxes[0].barcode).status_code == 409

    vehicle = _vehicle(capacity=2, driver=driver)
    client.post(f"/mvb/trips/{trip.id}/plan", data={
        "vehicle_id": str(vehicle.id), "planned_arrival_at": "2026-10-06T09:00",
        "planned_load_start_at": "2026-10-06T09:15", "planned_load_end_at": "2026-10-06T10:00",
    })
    db.session.refresh(trip)
    assert trip.status == "assigned"
    assert trip.driver_id == driver.id  # водитель подставлен из авто
    assert trip.planned_arrival_at.hour == 6  # 09:00 МСК хранится как 06:00 UTC

    client.post(f"/mvb/trips/{trip.id}/arrive")
    db.session.refresh(trip)
    assert trip.status == "arrived" and trip.arrived_at

    r1 = _load_scan(client, trip, order.boxes[0].barcode).get_json()
    assert r1["ok"] and r1["count"] == 1 and r1["warning"] is None
    db.session.refresh(trip)
    assert trip.status == "loading" and trip.load_started_at
    _load_scan(client, trip, order.boxes[1].barcode)
    r3 = _load_scan(client, trip, order.boxes[2].barcode).get_json()
    assert r3["ok"] and "вместимости" in r3["warning"]

    client.post(f"/mvb/trips/{trip.id}/depart")
    db.session.refresh(trip)
    assert trip.status == "departed" and trip.load_finished_at and trip.departed_at
    assert {b.status for b in order.boxes} == {"shipped"}

    _login(client, driver)
    assert client.get("/mvb/driver").status_code == 200
    _deliver_all(client, trip)
    db.session.refresh(trip)
    assert trip.status == "delivered"
    assert {b.status for b in order.boxes} == {"delivered"}


def test_driver_cannot_operate_other_trips_or_staff_actions(db, client):
    staff = _user("staff1", "mvb_admin")
    driver = _user("driver1", "mvb_driver")
    other = _user("driver2", "mvb_driver")
    _login(client, staff)
    trip = _trip(client, driver=driver)

    _login(client, other)
    assert client.get(f"/mvb/trips/{trip.id}").status_code == 404
    _login(client, driver)
    assert client.post(f"/mvb/trips/{trip.id}/start_loading").status_code == 403
    assert _load_scan(client, trip, "x").status_code == 403


def test_trip_rejects_other_direction_and_cancel_returns_boxes(db, client):
    client_user = _user("client1", "mvb_client", _mvb_client())
    staff = _user("staff1", "mvb_admin")
    order = _received_order(client, client_user, staff, marketplace="ozon", destination="Хоругвино")
    trip = _trip(client, marketplace="wb", destination="Коледино")
    assert _load_scan(client, trip, order.boxes[0].barcode).status_code == 409

    ozon_trip = _trip(client, marketplace="ozon", destination="хоругвино")
    data = _load_scan(client, ozon_trip, order.boxes[0].barcode).get_json()
    assert data["ok"], data
    client.post(f"/mvb/trips/{ozon_trip.id}/cancel")
    box = db.session.get(MvbBox, order.boxes[0].id)
    assert box.status == "received" and box.trip_id is None and box.loaded_at is None


def test_pallet_scan_and_load_whole_pallet(db, client):
    client_user = _user("client1", "mvb_client", _mvb_client())
    staff = _user("staff1", "mvb_admin")
    order = _received_order(client, client_user, staff)
    other = _received_order(client, client_user, staff, marketplace="ozon", box_count="1")

    client.post("/mvb/pallets", data={"count": "1"})
    pallet = MvbPallet.query.one()
    for box in order.boxes[:2]:
        assert client.post(f"/mvb/pallets/{pallet.id}/scan", data={"barcode": box.barcode}).get_json()["ok"]
    assert client.get(f"/mvb/pallets/{pallet.id}/label.pdf").mimetype == "application/pdf"
    assert client.get("/mvb/pallets").status_code == 200
    assert client.get(f"/mvb/pallets/{pallet.id}").status_code == 200

    trip = _trip(client)
    data = _load_scan(client, trip, pallet.number).get_json()
    assert data["ok"] and data["count"] == 2
    assert {b.status for b in order.boxes[:2]} == {"loaded"}
    assert order.boxes[2].status == "received"


def test_dispatch_groups_ready_boxes_by_direction_fifo(db, client):
    client_user = _user("client1", "mvb_client", _mvb_client())
    staff = _user("staff1", "mvb_admin")
    _received_order(client, client_user, staff)
    _received_order(client, client_user, staff, marketplace="ozon", destination="Хоругвино", box_count="2")
    _palletize_loose()
    html = client.get("/mvb/dispatch").get_data(as_text=True)
    assert "Коледино" in html and "Хоругвино" in html
    assert html.index("Коледино") < html.index("Хоругвино")  # раньше принятые — выше


def test_driver_sees_assigned_and_unassigned_pickups_only(db, client):
    client_user = _user("client1", "mvb_client", _mvb_client())
    staff = _user("staff1", "mvb_admin")
    d1, d2 = _user("driver1", "mvb_driver"), _user("driver2", "mvb_driver")
    _login(client, client_user)
    mine = _confirmed_order(client)
    theirs = _confirmed_order(client)
    free = _confirmed_order(client)

    _login(client, staff)
    client.post(f"/mvb/orders/{mine.id}/driver", data={"driver_id": str(d1.id)})
    client.post(f"/mvb/orders/{theirs.id}/driver", data={"driver_id": str(d2.id)})

    _login(client, d1)
    client.get("/mvb/driver")  # первый показ забирает накопившиеся flash-сообщения
    html = client.get("/mvb/driver").get_data(as_text=True)
    assert mine.number in html and free.number in html and theirs.number not in html
    # водитель не может назначать
    client.post(f"/mvb/orders/{free.id}/driver", data={"driver_id": str(d1.id)})
    assert db.session.get(MvbOrder, free.id).driver_id is None


def test_vehicles_page_staff_only(db, client):
    _login(client, _user("staff1", "mvb_admin"))
    # ФИО обязательно, телефон водителя на СЦ — нет.
    client.post("/mvb/vehicles", data={"plate": "а001аа77", "capacity_boxes": "40"})
    assert MvbVehicle.query.count() == 0
    client.post("/mvb/vehicles", data={
        "plate": "а001аа77", "capacity_boxes": "40",
        "driver_name": "Петров П.П.",
    })
    v = MvbVehicle.query.one()
    assert v.plate == "А001АА77" and not v.driver_phone and v.driver_name == "Петров П.П."
    _login(client, _user("client1", "mvb_client", _mvb_client()))
    assert client.get("/mvb/vehicles").status_code == 302


def test_trip_takes_driver_from_vehicle(db, client_logged_in):
    """ФИО и телефон водителя машины для СЦ подтягиваются в рейс."""
    _new_trip(client_logged_in, ("wb", "Коледино"))
    trip = MvbTrip.query.order_by(MvbTrip.id.desc()).first()
    v = MvbVehicle(plate="В777ВВ09", capacity_boxes=30, driver_name="Сидоров С.С.", driver_phone="+79281112233")
    db.session.add(v)
    db.session.commit()
    html = client_logged_in.get(f"/mvb/trips/{trip.id}").get_data(as_text=True)
    assert 'data-phone="+79281112233"' in html
    client_logged_in.post(f"/mvb/trips/{trip.id}/plan", data={"vehicle_id": str(v.id)})
    db.session.refresh(trip)
    assert trip.driver_name == "Сидоров С.С." and trip.driver_phone == "+79281112233"
    assert trip.car_plate == "В777ВВ09"


def test_stage2_pages_render(db, client_logged_in):
    _palletize_loose()
    for url in ("/mvb/dispatch", "/mvb/trips", "/mvb/trips?status=all", "/mvb/pallets", "/mvb/vehicles"):
        assert client_logged_in.get(url).status_code == 200, url
    trip = _new_trip(client_logged_in, ("wb", "Коледино"), ("ozon", "Хоругвино"))
    assert len(trip.stops) == 2
    assert client_logged_in.get(f"/mvb/trips/{trip.id}").status_code == 200


# ---------- этап 3: маршрут по точкам, лента водителя, короба из WMS ----------


def test_multi_stop_route_driver_delivers_each_point(db, client):
    client_user = _user("client1", "mvb_client", _mvb_client())
    staff = _user("staff1", "mvb_admin")
    driver = _user("driver1", "mvb_driver")
    wb = _received_order(client, client_user, staff, box_count="2")
    oz = _received_order(client, client_user, staff, marketplace="ozon", destination="Хоругвино", box_count="1")
    other = _received_order(client, client_user, staff, marketplace="wb", destination="Казань", box_count="1")

    trip = _new_trip(client, ("wb", "Коледино"), ("ozon", "Хоругвино"))
    assert [s.label() for s in trip.stops] == ["Wildberries · Коледино", "Ozon · Хоругвино"]
    vehicle = _vehicle(10, driver)
    client.post(f"/mvb/trips/{trip.id}/plan", data={"vehicle_id": str(vehicle.id)})
    for box in wb.boxes + oz.boxes:
        assert _load_scan(client, trip, box.barcode).get_json()["ok"]
    # Паллета не относится к рейсу — отказ до проверки маршрута.
    r = _load_scan(client, trip, other.boxes[0].barcode)
    assert r.status_code == 409 and "не в рейс" in r.get_json()["message"]
    # точку можно добавить и тогда короб грузится; пустая точка убирается при отправке
    client.post(f"/mvb/trips/{trip.id}/stops", data={"marketplace": "wb", "destination": "Электросталь"})
    db.session.refresh(trip)
    assert len(trip.stops) == 3
    client.post(f"/mvb/trips/{trip.id}/depart")
    db.session.refresh(trip)
    assert len(trip.stops) == 2 and trip.status == "departed"

    first, second = trip.stops
    _login(client, driver)
    client.get("/mvb/driver")
    client.post(f"/mvb/trips/{trip.id}/stops/{first.id}/deliver")
    db.session.refresh(trip)
    assert trip.status == "departed"
    assert {b.status for b in wb.boxes} == {"delivered"} and oz.boxes[0].status == "shipped"
    client.post(f"/mvb/trips/{trip.id}/stops/{second.id}/deliver")
    db.session.refresh(trip)
    assert trip.status == "delivered" and oz.boxes[0].status == "delivered"


def test_stop_order_can_be_changed(db, client):
    _login(client, _user("staff1", "mvb_admin"))
    trip = _new_trip(client, ("wb", "Коледино"), ("ozon", "Хоругвино"))
    second = trip.stops[1]
    client.post(f"/mvb/trips/{trip.id}/stops/{second.id}/up")
    db.session.refresh(trip)
    assert trip.stops[0].id == second.id


def test_driver_feed_shows_free_space_and_take(db, client):
    client_user = _user("client1", "mvb_client", _mvb_client())
    driver = _user("driver1", "mvb_driver")
    _vehicle(capacity=5, driver=driver)
    _login(client, client_user)
    small = _confirmed_order(client, box_count="2")
    big = _confirmed_order(client, box_count="8")

    _login(client, driver)
    client.get("/mvb/driver")
    html = client.get("/mvb/driver").get_data(as_text=True)
    assert "свободно <b>5</b>" in html
    assert "✓ помещается" in html and "✗ не помещается" in html
    assert "новая" in html

    client.post(f"/mvb/driver/orders/{small.id}/take")
    assert db.session.get(MvbOrder, small.id).driver_id == driver.id
    client.post(f"/mvb/driver/orders/{small.id}/picked", data={"count": "2"})
    assert {b.status for b in small.boxes} == {"picked_up"}
    client.get("/mvb/driver")
    assert "свободно <b>3</b>" in client.get("/mvb/driver").get_data(as_text=True)
    assert big.number in html


def test_driver_picks_free_order_by_count_and_it_is_assigned(db, client):
    _login(client, _user("client1", "mvb_client", _mvb_client()))
    order = _confirmed_order(client)
    driver = _user("driver1", "mvb_driver")
    _login(client, driver)
    # больше, чем в заявке, — отказ; ровно сколько есть — забор завершен
    client.post(f"/mvb/driver/orders/{order.id}/picked", data={"count": str(len(order.boxes) + 1)})
    assert {b.status for b in order.boxes} == {"created"}
    client.post(f"/mvb/driver/orders/{order.id}/picked", data={"count": str(len(order.boxes))})
    order = db.session.get(MvbOrder, order.id)
    assert order.driver_id == driver.id and order.pickup_done_at is not None
    assert {b.status for b in order.boxes} == {"picked_up"}


def _wms_movement(number="PER-000777", boxes=2, request_number="WB-1"):
    sender = Warehouse(code=f"S-{number}", name="Основной склад", address="Москва, Складская 5")
    dest = Warehouse(code=f"D-{number}", name="WB Коледино", marketplace="wb", marketplace_city="Коледино")
    db.session.add_all([sender, dest])
    db.session.flush()
    doc = MovementDocument(
        number=number, from_warehouse_id=sender.id, to_warehouse_id=dest.id, status="completed",
        completed_at=datetime.utcnow(),
        marketplace_request_number=request_number,
        marketplace_request_created_at=datetime.utcnow() if request_number else None,
    )
    db.session.add(doc)
    db.session.flush()
    wms_boxes = []
    for i in range(boxes):
        box = Box(box_number=f"BOX-{number[-3:]}{i:03d}", warehouse_id=sender.id)
        db.session.add(box)
        db.session.flush()
        db.session.add(MovementLine(document_id=doc.id, box_id=box.id))
        wms_boxes.append(box)
    db.session.commit()
    return doc, wms_boxes


def test_wms_movement_import_keeps_wms_barcodes(db, client):
    _login(client, _user("staff1", "mvb_admin"))
    doc, wms_boxes = _wms_movement()
    assert doc.number in client.get("/mvb/wms").get_data(as_text=True)

    client.post("/mvb/wms/import", data={"doc_id": str(doc.id), "delivery_method": "self"})
    order = MvbOrder.query.filter_by(wms_movement_id=doc.id).one()
    assert order.client.is_internal and order.marketplace == "wb" and order.destination == "Коледино"
    assert [b.barcode for b in order.boxes] == [b.barcode_value for b in wms_boxes]
    # повторно не импортируется
    client.post("/mvb/wms/import", data={"doc_id": str(doc.id)})
    assert MvbOrder.query.filter_by(wms_movement_id=doc.id).count() == 1
    # скан этикетки WMS (цифры) и ручной ввод номера BOX- находят короб МВБ
    assert client.post("/mvb/scan/receive", data={"barcode": wms_boxes[0].barcode_value}).get_json()["ok"]
    assert client.post("/mvb/scan/receive", data={"barcode": wms_boxes[1].box_number}).get_json()["ok"]


def test_receive_scan_of_wms_box_auto_imports_movement_and_trip_marks_wms_shipped(db, client):
    staff = _user("staff1", "mvb_admin")
    _login(client, staff)
    doc, wms_boxes = _wms_movement()

    data = client.post("/mvb/scan/receive", data={"barcode": wms_boxes[0].barcode_value}).get_json()
    assert data["ok"] and doc.number in data["message"]
    order = MvbOrder.query.filter_by(wms_movement_id=doc.id).one()
    client.post("/mvb/scan/receive", data={"barcode": wms_boxes[1].barcode_value})

    trip = _trip(client)
    for box in wms_boxes:
        assert _load_scan(client, trip, box.barcode_value).get_json()["ok"]
    client.post(f"/mvb/trips/{trip.id}/depart")
    assert db.session.get(MovementDocument, doc.id).shipped_at is not None
    assert {b.status for b in order.boxes} == {"shipped"}


def test_wms_shipped_not_set_without_marketplace_request_or_partial(db, client):
    _login(client, _user("staff1", "mvb_admin"))
    doc, wms_boxes = _wms_movement(request_number=None)
    client.post("/mvb/wms/import", data={"doc_id": str(doc.id)})
    for box in wms_boxes:
        client.post("/mvb/scan/receive", data={"barcode": box.barcode_value})
    trip = _trip(client)
    for box in wms_boxes:
        _load_scan(client, trip, box.barcode_value)
    client.post(f"/mvb/trips/{trip.id}/depart")
    assert db.session.get(MovementDocument, doc.id).shipped_at is None

    doc2, boxes2 = _wms_movement(number="PER-000888")
    client.post(f"/mvb/wms/{doc2.id}/import")
    for box in boxes2:
        client.post("/mvb/scan/receive", data={"barcode": box.barcode_value})
    trip2 = _trip(client)
    _load_scan(client, trip2, boxes2[0].barcode_value)
    client.post(f"/mvb/trips/{trip2.id}/depart")
    assert db.session.get(MovementDocument, doc2.id).shipped_at is None  # уехал не весь


# ---------- сквозная цепочка (как описал владелец) ----------


def test_full_chain_seller_to_sc(db, client):
    """Селлер создает заявку → оператор видит её и назначает водителя из
    списка → водитель по дороге видит другие заявки и берет ту, что влезает
    → короба сканируются при заборе → приемка на складе → программа считает
    машины и формирует рейсы по наполненности (статус «Поиск авто») →
    погрузка сканом каждого короба → водитель на точках отмечает
    «Сдано» / «Не сдано»."""
    seller = _user("seller", "mvb_client", _mvb_client("ИП Селлер"))
    seller2 = _user("seller2", "mvb_client", _mvb_client("ООО Второй"))
    operator = _user("operator", "mvb_staff")
    keeper = _user("keeper", "mvb_storekeeper")
    driver = _user("driver", "mvb_driver")
    _vehicle(capacity=6, driver=driver)

    # 1. селлеры создают заявки на забор
    _login(client, seller)
    first = _confirmed_order(client, box_count="3", destination="Коледино")
    _login(client, seller2)
    second = _confirmed_order(client, box_count="2", marketplace="ozon", destination="Хоругвино")
    too_big = _confirmed_order(client, box_count="9", destination="Коледино")

    # 2. оператор видит заявки без водителя и назначает водителя из списка
    _login(client, operator)
    client.get("/mvb/orders")
    html = client.get("/mvb/orders").get_data(as_text=True)
    assert "без водителя: <b>3</b>" in html and driver.display_name() in html
    client.post(f"/mvb/orders/{first.id}/driver", data={"driver_id": str(driver.id), "back": "orders"})
    assert db.session.get(MvbOrder, first.id).driver_id == driver.id

    # 3. водитель в пути: видит свою и чужие свободные заявки, что влезает
    _login(client, driver)
    client.get("/mvb/driver")
    feed = client.get("/mvb/driver").get_data(as_text=True)
    assert first.number in feed and second.number in feed and too_big.number in feed
    # короба не сканирует — сверяет количество и жмет «Забрал»
    assert "✓ Забрал" in feed and "Сканировать" not in feed
    client.post(f"/mvb/driver/orders/{first.id}/picked", data={"count": "3"})
    client.get("/mvb/driver")
    feed = client.get("/mvb/driver").get_data(as_text=True)
    assert "свободно <b>3</b>" in feed  # 3 из 6 заняты
    # вторая заявка (2 кор.) помещается — берет её по дороге
    client.post(f"/mvb/driver/orders/{second.id}/take")
    client.post(f"/mvb/driver/orders/{second.id}/picked", data={"count": "2"})
    feed = client.get("/mvb/driver").get_data(as_text=True)
    assert "У меня забрано: <b>5</b>" in feed and "приемщику" in feed
    # приемка — у кладовщика, оператору и водителю она не нужна
    assert client.post("/mvb/scan/receive", data={"barcode": first.boxes[0].barcode}).status_code == 403

    # 4. приемщик сканирует каждый привезенный короб — только тогда он на складе
    _login(client, keeper)
    page = client.get("/mvb/scan/receive").get_data(as_text=True)
    assert "Ждут приемки" in page and first.number in page and second.number in page
    assert {b.status for b in first.boxes + second.boxes} == {"picked_up"}
    for box in first.boxes + second.boxes:
        assert client.post("/mvb/scan/receive", data={"barcode": box.barcode}).get_json()["ok"]
    assert {b.status for b in first.boxes + second.boxes} == {"received"}
    _login(client, operator)
    assert client.post("/mvb/scan/receive", data={"barcode": first.boxes[0].barcode}).status_code == 403

    # 5. программа считает машины и компонует рейсы по наполненности,
    # не разбивая заявки: 3 + 2 кор. в машины по 4 — две машины
    _palletize_loose()
    html = client.get("/mvb/dispatch?capacity=4").get_data(as_text=True)
    assert "нужно машин по 4 кор.: <b>2</b>" in html
    _palletize_loose()
    client.post("/mvb/trips/new", data={
        "dir": ["wb|Коледино", "ozon|Хоругвино"], "mode": "fill", "capacity": "4",
    })
    trips = MvbTrip.query.order_by(MvbTrip.id).all()
    assert len(trips) == 2 and {t.status for t in trips} == {"searching"}
    assert [t.planned_boxes for t in trips] == [3, 2]
    assert [[s.label() for s in t.stops] for t in trips] == [["Wildberries · Коледино"], ["Ozon · Хоругвино"]]
    assert db.session.get(MvbOrder, first.id).lines[0].planned_trip_id == trips[0].id
    assert db.session.get(MvbOrder, second.id).lines[0].planned_trip_id == trips[1].id
    assert "Поиск авто: 2" in client.get("/mvb/trips").get_data(as_text=True)

    # 6. авто найдено — наемный водитель без регистрации, погрузка сканом
    # каждого короба; водителю уходит ссылка
    links = []
    for trip, order in zip(trips, (first, second)):
        client.post(f"/mvb/trips/{trip.id}/plan", data={
            "car_plate": "в777ор77", "driver_name": "Случайный Водитель", "driver_phone": "+79990000000",
        })
        db.session.refresh(trip)
        assert trip.status == "assigned" and trip.car_plate == "В777ОР77" and trip.driver_id is None
        links.append(f"/mvb/t/{trip.access_token}")
    # погрузка и отправка — кладовщик
    _login(client, keeper)
    for trip, order in zip(trips, (first, second)):
        for box in order.boxes:
            assert _load_scan(client, trip, box.barcode).get_json()["ok"]
        client.post(f"/mvb/trips/{trip.id}/depart")

    # 7. водитель по ссылке (без входа): Коледино сдано, Хоругвино не сдано
    client.post("/mvb/logout")
    wb_trip, oz_trip = trips
    page = client.get(links[0]).get_data(as_text=True)
    assert wb_trip.number in page and "Сдан на СЦ" in page
    client.post(f"{links[0]}/stops/{wb_trip.stops[0].id}/deliver")
    client.post(f"{links[1]}/stops/{oz_trip.stops[0].id}/reject", data={"comment": "СЦ не принял: нет слота"})
    db.session.refresh(wb_trip)
    db.session.refresh(oz_trip)
    assert wb_trip.status == "delivered" and oz_trip.status == "delivered"
    assert {b.status for b in first.boxes} == {"delivered"}
    assert {b.status for b in second.boxes} == {"not_delivered"}
    oz_stop = oz_trip.stops[0]
    assert oz_stop.result == "rejected" and oz_stop.delivery_comment == "СЦ не принял: нет слота"

    # не сданный короб возвращается на склад (приемка кладовщиком) и снова
    # готов к отправке
    _login(client, keeper)
    assert client.post("/mvb/scan/receive", data={"barcode": second.boxes[0].barcode}).get_json()["ok"]
    box = db.session.get(MvbBox, second.boxes[0].id)
    assert box.status == "received" and box.trip_id is None
    _login(client, operator)
    _palletize_loose()
    assert "Хоругвино" in client.get("/mvb/dispatch").get_data(as_text=True)


def test_driver_on_sc_trip_does_not_see_free_pickups(db, client):
    """Водителя можно назначить и на забор, и на рейс на СЦ; в рейсе на СЦ
    функция «забрать по дороге» ему не нужна."""
    staff = _user("staff1", "mvb_admin")
    driver = _user("driver1", "mvb_driver")
    client_user = _user("client1", "mvb_client", _mvb_client())
    received = _received_order(client, client_user, staff, box_count="1")
    _login(client, client_user)
    free = _confirmed_order(client, box_count="2")
    mine = _confirmed_order(client, box_count="1")

    _login(client, staff)
    client.post(f"/mvb/orders/{mine.id}/driver", data={"driver_id": str(driver.id)})
    trip = _trip(client, driver=driver)
    assert trip.driver_id == driver.id
    _load_scan(client, trip, received.boxes[0].barcode)
    client.post(f"/mvb/trips/{trip.id}/depart")

    _login(client, driver)
    client.get("/mvb/driver")
    html = client.get("/mvb/driver").get_data(as_text=True)
    assert trip.number in html and "Сдан на СЦ" in html
    assert mine.number in html and free.number not in html and "Заберу" not in html
    client.post(f"/mvb/driver/orders/{free.id}/take")
    assert db.session.get(MvbOrder, free.id).driver_id is None

    # рейс закрыт — снова видит свободные заявки и может взять
    _deliver_all(client, trip)
    client.get("/mvb/driver")
    html = client.get("/mvb/driver").get_data(as_text=True)
    assert free.number in html and "Заберу" in html
    client.post(f"/mvb/driver/orders/{free.id}/take")
    assert db.session.get(MvbOrder, free.id).driver_id == driver.id


def test_reject_requires_reason(db, client):
    client_user = _user("client1", "mvb_client", _mvb_client())
    staff = _user("staff1", "mvb_admin")
    order = _received_order(client, client_user, staff, box_count="1")
    trip = _trip(client)
    _load_scan(client, trip, order.boxes[0].barcode)
    client.post(f"/mvb/trips/{trip.id}/depart")
    db.session.refresh(trip)
    client.post(f"/mvb/trips/{trip.id}/stops/{trip.stops[0].id}/reject", data={"comment": ""})
    db.session.refresh(trip)
    assert trip.stops[0].result is None and order.boxes[0].status == "shipped"


def test_fill_mode_packs_whole_orders(db, client):
    """Компоновка рейсов не разбивает заявки: 3 + 3 + 2 кор. в машины по 5 —
    [3 + 2] и [3]; заявка больше машины едет отдельно целиком."""
    client_user = _user("client1", "mvb_client", _mvb_client())
    staff = _user("staff1", "mvb_admin")
    a = _received_order(client, client_user, staff, box_count="3")
    b = _received_order(client, client_user, staff, box_count="3")
    c = _received_order(client, client_user, staff, marketplace="ozon", destination="Хоругвино", box_count="2")
    _palletize_loose()
    html = client.get("/mvb/dispatch?capacity=5").get_data(as_text=True)
    assert "нужно машин по 5 кор.: <b>2</b>" in html and "Предложение по рейсам" in html
    _palletize_loose()
    client.post("/mvb/trips/new", data={"dir": ["wb|Коледино", "ozon|Хоругвино"], "mode": "fill", "capacity": "5"})
    trips = MvbTrip.query.order_by(MvbTrip.id).all()
    assert [t.planned_boxes for t in trips] == [5, 3]
    assert [l.order.number for l in trips[0].planned_lines] == [a.number, c.number]
    assert [l.order.number for l in trips[1].planned_lines] == [b.number]

    # Паллета другого рейса в это авто не грузится.
    client.post(f"/mvb/trips/{trips[1].id}/plan", data={"car_plate": "А1"})
    response = _load_scan(client, trips[1], a.boxes[0].barcode)
    data = response.get_json()
    assert response.status_code == 409 and not data["ok"] and trips[0].number in data["message"]

    # отмена рейса освобождает заявки
    client.post(f"/mvb/trips/{trips[0].id}/cancel")
    assert db.session.get(MvbOrder, c.id).lines[0].planned_trip_id is None


def test_slot_date_required_and_separates_trips(db, client):
    """Дата слота на СЦ обязательна; заявки с разными слотами в одну машину
    не компонуются, ближайший слот — первым."""
    client_user = _user("client1", "mvb_client", _mvb_client())
    _login(client, client_user)
    html = _create_order(client, slot_date="").get_data(as_text=True)
    assert "Укажите дату слота" in html and MvbOrder.query.count() == 0

    staff = _user("staff1", "mvb_admin")
    late = _received_order(client, client_user, staff, box_count="2", slot_date="2026-10-09")
    early = _received_order(client, client_user, staff, box_count="1", slot_date="2026-10-07")
    assert early.slot_date.isoformat() == "2026-10-07"
    _palletize_loose()
    html = client.get("/mvb/dispatch?capacity=10").get_data(as_text=True)
    assert html.index("07.10.2026") < html.index("09.10.2026")
    assert "нужно машин по 10 кор.: <b>2</b>" in html  # 3 кор. влезли бы в одну, но слоты разные
    _palletize_loose()
    client.post("/mvb/trips/new", data={"dir": ["wb|Коледино"], "mode": "fill", "capacity": "10"})
    trips = MvbTrip.query.order_by(MvbTrip.id).all()
    assert [(t.slot_date.isoformat(), t.planned_boxes) for t in trips] == [("2026-10-07", 1), ("2026-10-09", 2)]

    # Паллета с другим слотом назначена в другой рейс и блокируется.
    client.post(f"/mvb/trips/{trips[0].id}/plan", data={"car_plate": "А1"})
    response = _load_scan(client, trips[0], late.boxes[0].barcode)
    data = response.get_json()
    assert response.status_code == 409 and not data["ok"] and trips[1].number in data["message"]
    assert "07.10.2026" in client.get(f"/mvb/t/{trips[0].access_token}").get_data(as_text=True)

    # слот оформленной заявки можно перенести, пока короба не уехали на СЦ
    client.post(f"/mvb/orders/{late.id}/slot", data={"slot_date": "2026-10-12"})
    assert db.session.get(MvbOrder, late.id).slot_date.isoformat() == "2026-10-12"


def test_order_bigger_than_truck_goes_whole(db, client):
    client_user = _user("client1", "mvb_client", _mvb_client())
    staff = _user("staff1", "mvb_admin")
    _received_order(client, client_user, staff, box_count="7")
    _palletize_loose()
    client.post("/mvb/trips/new", data={"dir": ["wb|Коледино"], "mode": "fill", "capacity": "3"})
    trips = MvbTrip.query.order_by(MvbTrip.id).all()
    assert [t.planned_boxes for t in trips] == [7]


def test_sc_driver_link_without_login(db, client):
    """Наемный водитель на СЦ не регистрируется: по ссылке он отмечает подачу
    и итог на точках; по чужому/неверному токену — 404, служебное закрыто."""
    client_user = _user("client1", "mvb_client", _mvb_client())
    staff = _user("staff1", "mvb_admin")
    order = _received_order(client, client_user, staff, box_count="2")
    trip = _new_trip(client, ("wb", "Коледино"))
    client.post(f"/mvb/trips/{trip.id}/plan", data={"car_plate": "е555кх77", "capacity_boxes": "10"})
    db.session.refresh(trip)
    assert trip.status == "assigned" and trip.capacity() == 10
    detail = client.get(f"/mvb/trips/{trip.id}").get_data(as_text=True)
    link = f"/mvb/t/{trip.access_token}"
    assert link in detail and "wa.me" not in detail

    client.post("/mvb/logout")
    assert client.get("/mvb/t/wrong-token").status_code == 404
    assert client.get(link).status_code == 200
    assert client.get(f"/mvb/trips/{trip.id}").status_code == 302  # служебное — только со входом
    client.post(f"{link}/arrive")
    assert db.session.get(MvbTrip, trip.id).status == "arrived"
    # до отправки «Сдано» не принимается
    client.post(f"{link}/stops/{trip.stops[0].id}/deliver")
    assert db.session.get(MvbTrip, trip.id).stops[0].result is None

    _login(client, staff)
    for box in order.boxes:
        _load_scan(client, trip, box.barcode)
    client.post(f"/mvb/trips/{trip.id}/depart")
    client.post("/mvb/logout")
    client.post(f"{link}/stops/{trip.stops[0].id}/reject", data={"comment": ""})
    assert db.session.get(MvbTrip, trip.id).stops[0].result is None  # без причины нельзя
    client.post(f"{link}/stops/{trip.stops[0].id}/deliver")
    trip = db.session.get(MvbTrip, trip.id)
    assert trip.status == "delivered" and trip.stops[0].delivered_by_id is None
    assert {b.status for b in order.boxes} == {"delivered"}
    assert "Рейс завершен" in client.get(link).get_data(as_text=True)


# ---------- прайс, стоимость, отчет ----------


def _set_prices(http):
    for kind, min_boxes, price in [("pickup", 1, "50"), ("sc", 1, "120"), ("sc", 10, "100"), ("sc", 50, "80,5")]:
        http.post("/mvb/prices", data={"kind": kind, "min_boxes": str(min_boxes), "price_per_box": price})


def test_price_tiers_and_order_cost(db, client):
    staff = _user("staff1", "mvb_admin")
    client_user = _user("client1", "mvb_client", _mvb_client())
    _login(client, staff)
    _set_prices(client)
    assert MvbPriceTier.price_for("sc", 9) == 120
    assert MvbPriceTier.price_for("sc", 10) == 100
    assert MvbPriceTier.price_for("sc", 60) == 80.5
    # та же ступень второй раз не дублируется, а обновляется
    client.post("/mvb/prices", data={"kind": "sc", "min_boxes": "10", "price_per_box": "95"})
    assert MvbPriceTier.query.filter_by(kind="sc", min_boxes=10).one().price_per_box == 95
    assert "Отправка на СЦ" in client.get("/mvb/prices").get_data(as_text=True)

    _login(client, client_user)
    pickup = _confirmed_order(client, box_count="12")
    self_order = _confirmed_order(client, box_count="3", delivery_method="self", pickup_address="")
    db.session.refresh(pickup)
    assert pickup.pickup_cost == 600 and pickup.sc_cost == 1140 and pickup.total_cost == 1740
    db.session.refresh(self_order)
    assert self_order.pickup_cost is None and self_order.sc_cost == 360

    # клиент видит стоимость, но поправить не может
    assert "1740.00" in client.get(f"/mvb/orders/{pickup.id}").get_data(as_text=True)
    client.post(f"/mvb/orders/{pickup.id}/costs", data={"pickup_cost": "0", "sc_cost": "0"})
    assert db.session.get(MvbOrder, pickup.id).total_cost == 1740

    _login(client, staff)
    client.post(f"/mvb/orders/{pickup.id}/costs", data={"pickup_cost": "500", "sc_cost": "1 000,50"})
    order = db.session.get(MvbOrder, pickup.id)
    assert order.pickup_cost == 500 and order.sc_cost == 1000.5
    client.post(f"/mvb/orders/{pickup.id}/costs", data={"action": "recalc"})
    assert db.session.get(MvbOrder, pickup.id).sc_cost == 1140
    client.post(f"/mvb/orders/{pickup.id}/costs", data={"pickup_cost": "-5"})
    assert db.session.get(MvbOrder, pickup.id).pickup_cost == 600


def test_prices_page_staff_only(db, client):
    _login(client, _user("client1", "mvb_client", _mvb_client()))
    client.post("/mvb/prices", data={"kind": "sc", "min_boxes": "1", "price_per_box": "1"})
    assert MvbPriceTier.query.count() == 0
    assert client.get("/mvb/reports").status_code == 302


def test_client_report_for_period(db, client):
    staff = _user("staff1", "mvb_admin")
    a = _user("ca", "mvb_client", _mvb_client("Альфа"))
    b = _user("cb", "mvb_client", _mvb_client("Бета"))
    _login(client, staff)
    _set_prices(client)
    order_a = _received_order(client, a, staff, box_count="3")
    _received_order(client, b, staff, box_count="2", delivery_method="self", pickup_address="")

    trip = _trip(client)
    for box in order_a.boxes[:2]:
        _load_scan(client, trip, box.barcode)
    client.post(f"/mvb/trips/{trip.id}/depart")
    db.session.refresh(trip)
    client.post(f"/mvb/trips/{trip.id}/stops/{trip.stops[0].id}/deliver")

    today = (datetime.utcnow() + timedelta(hours=3)).date()  # дата по Москве, см. MOSCOW_OFFSET
    html = client.get(f"/mvb/reports?date_from={today.isoformat()}&date_to={today.isoformat()}").get_data(as_text=True)
    assert "Альфа" in html and "Бета" in html
    assert "Дата заявки" in html and order_a.number in html
    from wms.blueprints.mvb import _report_rows

    rows, totals, order_rows = _report_rows(today, today)
    by_number = {r["order"].number: r for r in order_rows}
    assert by_number[order_a.number]["date"] is not None and by_number[order_a.number]["shipped"] == 2
    by_name = {r["client"].name: r for r in rows}
    assert by_name["Альфа"]["boxes"] == 3 and by_name["Альфа"]["shipped"] == 2 and by_name["Альфа"]["delivered"] == 2
    assert by_name["Альфа"]["total"] == 3 * 50 + 3 * 120
    assert by_name["Бета"]["shipped"] == 0 and by_name["Бета"]["pickup_cost"] == 0
    assert totals["boxes"] == 5

    xlsx = client.get(f"/mvb/reports.xlsx?date_from={today}&date_to={today}")
    assert xlsx.status_code == 200 and xlsx.data[:2] == b"PK"
    import io

    from openpyxl import load_workbook

    sheet = load_workbook(io.BytesIO(xlsx.data))["По заявкам"]
    assert sheet["A1"].value == "Дата заявки" and sheet["B2"].value == order_a.number
    # другой период — пусто
    assert _report_rows(datetime(2020, 1, 1).date(), datetime(2020, 1, 31).date())[0] == []


def test_order_payments_reduce_debt_and_are_visible(db, client):
    staff = _user("payments-staff", "mvb_admin")
    client_user = _user("payments-client", "mvb_client", _mvb_client("Клиент оплаты"))
    _login(client, client_user)
    order = _confirmed_order(client, box_count="2")
    order.pickup_cost = 100
    order.sc_cost = 200
    db.session.commit()

    _login(client, staff)
    response = client.post(
        f"/mvb/orders/{order.id}/payments",
        data={"paid_on": "2026-11-26", "amount": "120,50", "comment": "Перевод"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    db.session.refresh(order)
    assert order.paid_amount == 120.5
    assert order.debt_amount == 179.5
    html = response.get_data(as_text=True)
    assert "Оплаты по заявке" in html and "120.50" in html and "179.50" in html

    _login(client, client_user)
    client.post(
        f"/mvb/orders/{order.id}/payments",
        data={"paid_on": "2026-11-26", "amount": "10"},
    )
    assert MvbPayment.query.filter_by(order_id=order.id).count() == 1


def test_report_includes_payments_and_total_client_debt(db, client):
    staff = _user("balance-staff", "mvb_admin")
    client_user = _user("balance-client", "mvb_client", _mvb_client("Клиент взаиморасчетов"))
    _login(client, client_user)
    order = _confirmed_order(client, box_count="1")
    order.pickup_cost = 100
    order.sc_cost = 200
    db.session.add(MvbPayment(order=order, amount=125, paid_on=date.today(), created_by_id=staff.id))
    db.session.commit()

    _login(client, staff)
    today = date.today()
    html = client.get(f"/mvb/reports?date_from={today}&date_to={today}").get_data(as_text=True)
    assert "Взаиморасчеты с клиентами" in html
    assert "Клиент взаиморасчетов" in html
    assert "175.00" in html

    from wms.blueprints.mvb import _client_balance_rows, _report_rows

    rows, totals, _ = _report_rows(today, today)
    row = next(r for r in rows if r["client"].id == order.client_id)
    assert row["paid"] == 125 and row["debt_change"] == 175
    balances, balance_totals = _client_balance_rows(today)
    balance = next(r for r in balances if r["client"].id == order.client_id)
    assert balance["accrued"] == 300 and balance["paid"] == 125 and balance["debt"] == 175
    assert balance_totals["debt"] == 175

    import io
    from openpyxl import load_workbook

    xlsx = client.get(f"/mvb/reports.xlsx?date_from={today}&date_to={today}")
    workbook = load_workbook(io.BytesIO(xlsx.data))
    assert "Взаиморасчеты" in workbook.sheetnames
    assert workbook["Взаиморасчеты"]["E2"].value == 175


def test_pickup_orders_have_column_filters(db, client):
    staff = _user("filters-staff", "mvb_admin")
    client_user = _user("filters-client", "mvb_client", _mvb_client("Клиент фильтров"))
    _login(client, client_user)
    first = _confirmed_order(client, destination="Коледино", box_count="2", planned_date="2026-10-05")
    second = _confirmed_order(client, destination="Тула", box_count="8", planned_date="2026-10-07")
    first.pickup_cost = first.sc_cost = 100
    second.pickup_cost = second.sc_cost = 100
    db.session.add(MvbPayment(order=first, amount=200, paid_on=date.today(), created_by_id=staff.id))
    db.session.commit()

    _login(client, staff)
    html = client.get(f"/mvb/orders?method=pickup&number={first.number}").get_data(as_text=True)
    assert f">{first.number}</a>" in html and f">{second.number}</a>" not in html
    assert 'name="destination"' in html and 'name="slot_date"' in html and 'name="boxes_min"' in html

    html = client.get("/mvb/orders?method=pickup&destination=Тула&boxes_min=5").get_data(as_text=True)
    assert f">{second.number}</a>" in html and f">{first.number}</a>" not in html

    html = client.get("/mvb/orders?method=pickup&settlement=paid").get_data(as_text=True)
    assert f">{first.number}</a>" in html and f">{second.number}</a>" not in html


def test_driver_report_counts_boxes_per_order_per_driver(db, client):
    """Отчет по водителям (см. чат: "кто сколько коробов забрал по какой
    заявке") — только оператору, считает по дате скана забора."""
    staff = _user("staff1", "mvb_admin")
    ca = _user("ca", "mvb_client", _mvb_client("Альфа"))
    cb = _user("cb", "mvb_client", _mvb_client("Бета"))
    driver1 = _user("driver1", "mvb_driver")
    driver2 = _user("driver2", "mvb_driver")

    _login(client, ca)
    order_a = _confirmed_order(client, box_count="3")
    _login(client, cb)
    order_b = _confirmed_order(client, box_count="2")

    _login(client, driver1)
    client.post(f"/mvb/driver/orders/{order_a.id}/picked", data={"count": "2"})
    _login(client, driver2)
    client.post(f"/mvb/driver/orders/{order_b.id}/picked", data={"count": "1"})

    assert client.get("/mvb/reports").status_code == 302  # водителю недоступно

    _login(client, staff)
    today = (datetime.utcnow() + timedelta(hours=3)).date()  # дата по Москве, см. MOSCOW_OFFSET
    html = client.get(f"/mvb/reports?date_from={today.isoformat()}&date_to={today.isoformat()}").get_data(as_text=True)
    assert "По водителям" in html
    assert driver1.display_name() in html and driver2.display_name() in html
    assert order_a.number in html and order_b.number in html

    from wms.blueprints.mvb import _driver_report_rows

    rows, totals = _driver_report_rows(today, today)
    by_key = {(r["driver"].id if r["driver"] else None, r["order"].number): r["boxes"] for r in rows}
    assert by_key[(driver1.id, order_a.number)] == 2
    assert by_key[(driver2.id, order_b.number)] == 1
    assert dict(totals)[driver1.display_name()] == 2
    assert dict(totals)[driver2.display_name()] == 1
    # необзабранные короба не в отчете
    assert sum(by_key.values()) == 3

    xlsx = client.get(f"/mvb/reports.xlsx?date_from={today.isoformat()}&date_to={today.isoformat()}")
    assert xlsx.status_code == 200 and xlsx.data[:2] == b"PK"
    import io

    from openpyxl import load_workbook

    sheet = load_workbook(io.BytesIO(xlsx.data))["По водителям"]
    assert sheet["A1"].value == "Водитель" and sheet["B1"].value == "Заявка"

    # другой период — пусто
    assert _driver_report_rows(datetime(2020, 1, 1).date(), datetime(2020, 1, 31).date())[0] == []


def test_driver_report_hidden_from_clients_drivers_keepers(db, client):
    """Отчет по водителям живет внутри общего "Отчета" (см. чат: "положить
    в отчет, что логично") — доступ к нему для клиента/водителя/кладовщика
    закрыт тем же _require_operator(), что и у остального /mvb/reports."""
    seller = _user("seller", "mvb_client", _mvb_client())
    driver = _user("driver", "mvb_driver")
    keeper = _user("keeper", "mvb_storekeeper")
    for user in (seller, driver, keeper):
        _login(client, user)
        assert client.get("/mvb/reports").status_code == 302


# ---------- регистрация клиента ----------


def _register(http, **overrides):
    data = {
        "name": "ИП Новый", "address": "Москва, ул. Ленина 1", "phone": "+7 900 123-45-67",
        "username": "newclient", "password": "secret1",
    }
    data.update(overrides)
    return http.post("/mvb/register", data=data)


def test_client_self_registration_needs_operator_approval(db, client):
    assert client.get("/mvb/register").status_code == 200
    assert "Зарегистрироваться" in client.get("/mvb/login").get_data(as_text=True)
    response = _register(client)
    assert response.status_code == 302 and response.headers["Location"].endswith("/mvb/login")
    new = MvbClient.query.filter_by(name="ИП Новый").one()
    assert new.approval == "pending" and new.users[0].username == "newclient"

    # до подтверждения войти нельзя
    html = client.post("/mvb/login", data={"username": "newclient", "password": "secret1"}).get_data(as_text=True)
    assert "на проверке" in html
    assert client.get("/mvb/orders").status_code == 302

    # оператор видит новую регистрацию и подтверждает
    staff = _user("staff1", "mvb_admin")
    _login(client, staff)
    client.get("/mvb/admin/clients")
    page = client.get("/mvb/admin/clients").get_data(as_text=True)
    assert "ИП Новый" in page and "+7 900 123-45-67" in page
    assert "Клиенты <span" in page
    client.post(f"/mvb/registrations/{new.id}/approve")
    assert db.session.get(MvbClient, new.id).approval == "approved"

    client.post("/mvb/logout")
    response = client.post("/mvb/login", data={"username": "newclient", "password": "secret1"})
    assert response.status_code == 302
    form = client.get("/mvb/orders/new").get_data(as_text=True)
    assert "Москва, ул. Ленина 1" in form  # адрес из регистрации подставляется в заявку


def test_registration_validation_and_reject(db, client):
    _user("taken", "mvb_client", _mvb_client())
    for overrides, message in [
        ({"address": ""}, "адрес забора"),
        ({"username": "Taken"}, "логин уже занят"),
        ({"password": "123"}, "не короче 6"),
        ({"phone": "12"}, "телефон"),
    ]:
        html = _register(client, **overrides).get_data(as_text=True)
        assert message in html
    assert MvbClient.query.filter_by(name="ИП Новый").count() == 0

    _register(client)
    new = MvbClient.query.filter_by(name="ИП Новый").one()
    staff = _user("staff1", "mvb_admin")
    _login(client, staff)
    client.post(f"/mvb/registrations/{new.id}/reject")
    client.post("/mvb/logout")
    html = client.post("/mvb/login", data={"username": "newclient", "password": "secret1"}).get_data(as_text=True)
    assert "отклонена" in html

    # клиент не может подтверждать регистрации
    other = _user("client2", "mvb_client", _mvb_client("Другой"))
    _login(client, other)
    client.post(f"/mvb/registrations/{new.id}/approve")
    assert db.session.get(MvbClient, new.id).approval == "rejected"


def test_wms_login_page_links_to_mvb(db, client):
    html = client.get("/login").get_data(as_text=True)
    assert "МВБ Логистика" in html and 'href="/mvb/login"' in html


def _multi_order_form(**overrides):
    form = {
        "direction_count": "2",
        "line_marketplace": ["wb", "ozon"],
        "line_destination": ["Коледино", "Хоругвино"],
        "line_slot": ["2026-10-06", "2026-10-08"],
        "line_boxes": ["3", "2"],
        "delivery_method": "pickup",
        "pickup_address": "Москва, ул. Ленина, 1",
    }
    form.update(overrides)
    return form


def test_one_order_many_directions_with_own_box_counters(db, client):
    """Одна заявка на несколько направлений: у каждого направления свой
    СЦ, слот, количество, свой список коробов и счетчик 1…N."""
    seller = _user("seller", "mvb_client", _mvb_client())
    _login(client, seller)
    form = client.get("/mvb/orders/new").get_data(as_text=True)
    assert "Сколько направлений" in form
    client.post("/mvb/orders/new", data=_multi_order_form())
    order = MvbOrder.query.one()
    assert [l.short_label() for l in order.lines] == ["WB Коледино", "OZON Хоругвино"]
    assert order.box_count == 5 and order.slot_date.isoformat() == "2026-10-06"
    client.post(f"/mvb/orders/{order.id}/confirm")
    wb, oz = order.lines
    assert [b.barcode for b in wb.boxes] == [f"{order.number}-1-001", f"{order.number}-1-002", f"{order.number}-1-003"]
    assert [b.barcode for b in oz.boxes] == [f"{order.number}-2-001", f"{order.number}-2-002"]
    assert [(b.line_position, b.line_total) for b in oz.boxes] == [(1, 2), (2, 2)]
    client.get(f"/mvb/orders/{order.id}")
    page = client.get(f"/mvb/orders/{order.id}").get_data(as_text=True)
    assert "OZON Хоругвино" in page and "сдано на СЦ 0 / 2" in page and "Этикетки направления" in page
    # этикетки одного направления
    response = client.get(f"/mvb/orders/{order.id}/labels.pdf?line={oz.id}")
    assert response.status_code == 200 and response.mimetype == "application/pdf"
    # слот меняется по направлению
    client.post(f"/mvb/orders/{order.id}/slot", data={"line_id": str(oz.id), "slot_date": "2026-10-09"})
    assert db.session.get(MvbOrder, order.id).lines[1].slot_date.isoformat() == "2026-10-09"
    # водитель видит одну заявку с общим количеством коробов
    _login(client, _user("driver", "mvb_driver"))
    client.get("/mvb/driver")
    feed = client.get("/mvb/driver").get_data(as_text=True)
    assert order.number in feed and "<b>Коробов:</b> 5" in feed and "<b>Телефон:</b> +79990000000" in feed
    # скан короба: номер внутри своего направления
    _login(client, _user("keeper", "mvb_storekeeper"))
    data = client.post("/mvb/scan/receive", data={"barcode": oz.boxes[1].barcode}).get_json()
    assert data["seq"] == 2 and data["total"] == 2 and data["direction"] == "OZON Хоругвино"


def test_multi_direction_form_validates_each_row(db, client):
    _login(client, _user("seller", "mvb_client", _mvb_client()))
    html = client.post("/mvb/orders/new", data=_multi_order_form(
        line_destination=["Коледино", ""],
    )).get_data(as_text=True)
    assert "Направление 2: выберите город" in html and MvbOrder.query.count() == 0
    # лишние строки сверх выбранного количества не учитываются
    client.post("/mvb/orders/new", data=_multi_order_form(direction_count="1"))
    assert len(MvbOrder.query.one().lines) == 1


def test_wms_movements_from_one_warehouse_become_one_order_for_drivers(db, client):
    _login(client, _user("operator", "mvb_staff"))
    doc1, boxes1 = _wms_movement("PER-000701", boxes=2)
    doc2, boxes2 = _wms_movement("PER-000702", boxes=1)
    from datetime import date as _date

    doc1.delivery_slot_date = _date(2026, 10, 9)
    doc2.from_warehouse_id = doc1.from_warehouse_id
    doc2.to_warehouse.marketplace = "ozon"
    doc2.to_warehouse.marketplace_city = "Хоругвино"
    db.session.commit()
    client.post("/mvb/wms/import", data={"doc_id": [str(doc1.id), str(doc2.id)]})
    order = MvbOrder.query.one()
    assert order.delivery_method == "pickup" and order.pickup_address == "Москва, Складская 5"
    assert [(l.short_label(), l.box_count) for l in order.lines] == [("WB Коледино", 2), ("OZON Хоругвино", 1)]
    assert [b.barcode for b in order.lines[1].boxes] == [boxes2[0].barcode_value]
    assert order.lines[0].slot_date == doc1.delivery_slot_date
    # заявка из WMS падает в заявки водителям
    _login(client, _user("driver", "mvb_driver"))
    assert order.number in client.get("/mvb/driver").get_data(as_text=True)


def test_wms_movements_from_different_warehouses_are_not_merged(db, client):
    _login(client, _user("operator", "mvb_staff"))
    doc1, _ = _wms_movement("PER-000711")
    doc2, _ = _wms_movement("PER-000712")
    client.post("/mvb/wms/import", data={"doc_id": [str(doc1.id), str(doc2.id)]})
    assert MvbOrder.query.count() == 0


def test_menu_by_role(db, client):
    seller = _user("seller", "mvb_client", _mvb_client())
    roles = {
        "seller": (seller, ["Мои заявки"], ["Заявки в работе", "Приемка", "Скан забора", "Настройки"]),
        "driver": (_user("driver", "mvb_driver"), ["Заявки на забор"], ["Скан забора", "Заявки в работе", "Приемка", "Паллеты"]),
        "operator": (_user("operator", "mvb_staff"), ["Заявки в работе", "Клиенты", "Настройки", "Прайс", "Машины для СЦ", "Пользователи", "Рейсы", "Паллеты", "Проверка паллеты", "График поставок"], ["Приемка", "Скан забора", "Заявки на забор"]),
        "keeper": (_user("keeper", "mvb_storekeeper"), ["Приемка", "Паллеты", "Погрузка"], ["Заявки в работе", "Скан забора", "Настройки", "Клиенты", "Рейсы"]),
    }
    for name, (user, visible, hidden) in roles.items():
        _login(client, user)
        page = client.get({"operator": "/mvb/trips", "keeper": "/mvb/pallets"}.get(name, "/mvb/")).get_data(as_text=True)
        if name in ("seller", "driver"):
            page = client.get(client.get("/mvb/").headers["Location"]).get_data(as_text=True)
        nav = page.split("</nav>")[0]
        for item in visible:
            assert item in nav, (name, item)
        for item in hidden:
            assert item not in nav, (name, item)
    # кладовщик попадает сразу на приемку, оператору приемка недоступна
    _login(client, roles["keeper"][0])
    assert client.get("/mvb/").headers["Location"].endswith("/mvb/scan/receive")
    _login(client, roles["operator"][0])
    assert client.get("/mvb/scan/receive").status_code == 302
    assert client.get("/mvb/scan/pickup").status_code == 302


def test_storekeeper_cannot_do_operator_work(db, client):
    _login(client, _user("keeper", "mvb_storekeeper"))
    assert client.get("/mvb/prices").status_code == 302
    assert client.get("/mvb/admin/clients").status_code == 302
    _palletize_loose()
    client.post("/mvb/trips/new", data={"dir": ["wb|Коледино"]})
    assert MvbTrip.query.count() == 0


def test_clients_and_registrations_in_one_section_for_operator(db, client):
    pending = MvbClient(name="ИП Ждет", approval="pending")
    db.session.add(pending)
    db.session.commit()
    _login(client, _user("operator", "mvb_staff"))
    page = client.get("/mvb/admin/clients").get_data(as_text=True)
    assert "Новые регистрации" in page and "ИП Ждет" in page
    client.post(f"/mvb/registrations/{pending.id}/approve")
    assert db.session.get(MvbClient, pending.id).approval == "approved"
    assert client.get("/mvb/registrations").headers["Location"].endswith("/mvb/admin/clients")


def test_operator_manages_users_except_mvb_admins(db, client):
    admin = _user("boss", "mvb_admin")
    _login(client, _user("operator", "mvb_staff"))
    page = client.get("/mvb/admin/users").get_data(as_text=True)
    assert "Кладовщик МВБ" in page and 'value="mvb_admin"' not in page
    client.post("/mvb/admin/users", data={"username": "k1", "password": "secret1", "role": "mvb_storekeeper"})
    assert User.query.filter_by(username="k1").one().role == "mvb_storekeeper"
    assert client.post(f"/mvb/admin/users/{admin.id}/password", data={"password": "hacked1"}).status_code == 403
    assert client.post(f"/mvb/admin/users/{admin.id}/toggle").status_code == 403
    assert "Создать тестовых пользователей" not in page


def test_test_accounts_one_per_role(db, client):
    _login(client, _user("boss", "mvb_admin"))
    client.post("/mvb/admin/users/test-accounts")
    page = client.get("/mvb/admin/users").get_data(as_text=True)
    users = {u.username: u for u in User.query.filter(User.username.like("test_%")).all()}
    assert {u.role for u in users.values()} == {"mvb_client", "mvb_driver", "mvb_staff", "mvb_storekeeper", "mvb_admin"}
    assert users["test_client"].mvb_client.is_approved()
    assert "сохраните пароли" in page
    # пароль показан один раз и подходит для входа
    import re
    password = re.search(r"test_driver</td><td class=\"font-monospace\">([^<]+)<", page).group(1)
    assert "сохраните пароли" not in client.get("/mvb/admin/users").get_data(as_text=True)
    client.post("/mvb/logout")
    g.pop("_login_user", None)
    response = client.post("/mvb/login", data={"username": "test_driver", "password": password})
    assert response.status_code == 302 and response.headers["Location"].endswith("/mvb/")
    # повторное нажатие — новые пароли, без дублей
    _login(client, User.query.filter_by(username="boss").one())
    client.post("/mvb/admin/users/test-accounts")
    assert User.query.filter(User.username.like("test_%")).count() == 5
    assert MvbClient.query.filter_by(name="Тестовый клиент").count() == 1


def test_old_orders_get_one_direction_on_startup(db, client):
    from wms import _ensure_mvb_lines

    rom = _mvb_client()
    order = MvbOrder(number="MVB-OLD", client_id=rom.id, marketplace="wb", destination="Коледино", box_count=2,
                     delivery_method="self", status="confirmed")
    order.boxes = [MvbBox(seq=1, barcode="MVB-OLD-001"), MvbBox(seq=2, barcode="MVB-OLD-002")]
    db.session.add(order)
    db.session.commit()
    assert not order.lines
    _ensure_mvb_lines()
    _ensure_mvb_lines()
    order = db.session.get(MvbOrder, order.id)
    assert len(order.lines) == 1 and order.lines[0].short_label() == "WB Коледино"
    assert all(b.line_id == order.lines[0].id for b in order.boxes)


def test_fulfillment_as_destination_for_orders_pallets_and_trips(db, client):
    """Кроме складов маркетплейсов, короба и паллеты едут на фулфилменты."""
    client_user = _user("client1", "mvb_client", _mvb_client())
    staff = _user("staff1", "mvb_admin")
    order = _received_order(client, client_user, staff, marketplace="ff", destination="Север", box_count="2")
    assert order.lines[0].short_label() == "ФФ Север"
    client.post("/mvb/pallets", data={"count": "1"})
    pallet = MvbPallet.query.one()
    for box in order.boxes:
        assert client.post(f"/mvb/pallets/{pallet.id}/scan", data={"barcode": box.barcode}).get_json()["ok"]
    _palletize_loose()
    assert "Фулфилмент" in client.get("/mvb/dispatch").get_data(as_text=True)
    trip = _trip(client, marketplace="ff", destination="Север")
    data = _load_scan(client, trip, pallet.number).get_json()
    assert data["ok"] and data["count"] == 2
    assert [s.label() for s in trip.stops] == ["Фулфилмент · Север"]


def _first_slot(marketplace, city):
    from wms.blueprints.mvb import _nearest_delivery_dates

    return _nearest_delivery_dates(MvbDestination.find(marketplace, city), 1)[0].isoformat()


def test_cities_with_prices_and_destinations(db, client):
    """Справочник городов в прайсе: у города свой прайс отправки на СЦ —
    одинаковый для WB, Ozon и ФФ этого города. Пункты назначения: WB / Ozon /
    ФФ → город из справочника → (для ФФ) название; в заявке выбирают из
    списка."""
    from wms.models import MvbCity, MvbDestination

    _login(client, _user("operator", "mvb_staff"))
    for name in ("Коледино", "Казань", "Москва"):
        client.post("/mvb/prices", data={"action": "city_add", "name": name})
    client.post("/mvb/prices", data={"action": "city_add", "name": "казань"})  # дубль
    assert sorted(c.name for c in MvbCity.active()) == ["Казань", "Коледино", "Москва"]
    for mp, city, ff in [("wb", "Коледино", ""), ("wb", "Казань", ""), ("ozon", "Казань", ""), ("ff", "Москва", "ФФ Север")]:
        client.post("/mvb/prices", data={"action": "dest_add", "marketplace": mp, "city": city, "ff_name": ff})
    client.post("/mvb/prices", data={"action": "dest_add", "marketplace": "wb", "city": "коледино"})  # дубль
    client.post("/mvb/prices", data={"action": "dest_add", "marketplace": "ff", "city": "Москва"})  # без названия ФФ
    client.post("/mvb/prices", data={"action": "dest_add", "marketplace": "wb", "city": "Тула"})  # нет в справочнике
    assert sorted(d.label() for d in MvbDestination.active()) == [
        "OZON Казань", "WB Казань", "WB Коледино", "ФФ ФФ Север (Москва)",
    ]
    assert MvbDestination.find("ozon", "Казань").schedule_json == '{"0": 3, "1": 5, "2": 0, "3": 0}'
    kazan = MvbCity.find("казань")
    client.post("/mvb/prices", data={"kind": "pickup", "min_boxes": "1", "price_per_box": "50"})
    client.post("/mvb/prices", data={"kind": "sc", "min_boxes": "1", "price_per_box": "100"})
    client.post("/mvb/prices", data={"kind": "sc", "min_boxes": "1", "price_per_box": "300", "city_id": str(kazan.id)})
    page = client.get("/mvb/prices").get_data(as_text=True)
    assert "Города и прайс отправки" in page and "Пункты назначения" in page
    assert 'data-testid="city-price-rows"' in page
    assert page.count('data-city-id="') == 3  # один компактный ряд на город
    assert MvbPriceTier.price_for("sc", 5, kazan.id) == 300
    assert MvbPriceTier.price_for("sc", 5, MvbCity.find("Москва").id) == 100

    _login(client, _user("seller", "mvb_client", _mvb_client()))
    form = client.get("/mvb/orders/new").get_data(as_text=True)
    import json as _json
    dests = _json.loads(form.split("const DESTS = ", 1)[1].split(";", 1)[0])
    assert {"mp": "ff", "city": "Москва", "value": "ФФ Север"} in dests
    slots = [_first_slot("wb", "Коледино"), _first_slot("ozon", "Казань")]
    # Ozon Коледино в списке нет — нельзя
    html = client.post("/mvb/orders/new", data=_multi_order_form(
        line_slot=slots, line_marketplace=["wb", "ozon"], line_destination=["Коледино", "Коледино"])).get_data(as_text=True)
    assert "нет в списке пунктов назначения" in html and MvbOrder.query.count() == 0
    client.post("/mvb/orders/new", data=_multi_order_form(
        line_slot=slots[::-1], line_marketplace=["ozon", "ff"], line_destination=["казань", "ФФ Север"]))
    order = MvbOrder.query.one()
    assert [l.short_label() for l in order.lines] == ["OZON Казань", "ФФ ФФ Север"]
    client.post(f"/mvb/orders/{order.id}/confirm")
    order = db.session.get(MvbOrder, order.id)
    # Ozon Казань — по прайсу Казани, ФФ в Москве — по общему
    assert order.sc_cost == 3 * 300 + 2 * 100 and order.pickup_cost == 5 * 50

    _login(client, User.query.filter_by(username="operator").one())
    # переименование города переносится в его пункты
    client.post("/mvb/prices", data={"action": "city_save", "city_id": str(kazan.id), "name": "Казань-2"})
    assert {d.city for d in MvbDestination.query.filter_by(marketplace="ozon")} == {"Казань-2"}
    # скрытый город и его пункты из списка пропадают
    client.post("/mvb/prices", data={"action": "city_toggle", "city_id": str(kazan.id)})
    assert not any(d.city == "Казань-2" for d in MvbDestination.active())


def test_old_cities_and_destination_prices_migrate(db, client):
    from wms import _ensure_mvb_destinations
    from wms.models import MvbCity, MvbDestination

    city = MvbCity(name="Казань", address_wb="Казань, ул. WB 1", address_ozon="Казань, ул. Ozon 2")
    db.session.add(city)
    db.session.flush()
    db.session.add(MvbPriceTier(kind="sc", min_boxes=1, price_per_box=250, city_id=city.id))
    # прайс, заведенный на пункт назначения (предыдущая версия), — на его город
    ff = MvbDestination(marketplace="ff", city="Москва", ff_name="ФФ Север")
    db.session.add(ff)
    db.session.flush()
    db.session.add(MvbPriceTier(kind="sc", min_boxes=1, price_per_box=180, destination_id=ff.id))
    db.session.commit()
    _ensure_mvb_destinations()
    _ensure_mvb_destinations()
    wb, oz = MvbDestination.find("wb", "Казань"), MvbDestination.find("ozon", "Казань")
    assert wb.address == "Казань, ул. WB 1" and oz.address == "Казань, ул. Ozon 2"
    assert MvbDestination.query.count() == 3
    kazan, moscow = MvbCity.find("Казань"), MvbCity.find("Москва")
    assert kazan.address_wb is None
    assert MvbPriceTier.price_for("sc", 3, kazan.id) == 250 and MvbPriceTier.price_for("sc", 3, moscow.id) == 180


def test_driver_boxes_and_self_delivery_reach_warehouse_only_after_scan(db, client):
    """Приемка только сканом: короба от водителя и самопривоз видны в
    «Ждут приемки», на склад встают после скана приемщика."""
    seller = _user("seller", "mvb_client", _mvb_client())
    _login(client, seller)
    order = _confirmed_order(client, box_count="3")
    self_order = _confirmed_order(client, box_count="1", delivery_method="self", pickup_address="")
    driver = _user("driver", "mvb_driver")
    _login(client, driver)
    client.post(f"/mvb/driver/orders/{order.id}/take")
    client.post(f"/mvb/driver/orders/{order.id}/picked", data={"count": "3"})
    assert client.post("/mvb/driver/handover").status_code in (404, 405)

    _login(client, _user("keeper", "mvb_storekeeper"))
    assert client.get("/mvb/handover").status_code == 404
    page = client.get("/mvb/scan/receive").get_data(as_text=True)
    assert 'data-mvb-badge="handover" title="Коробов ждут приемки">4</span>' in page
    assert "Приемка от водителей" not in page and "От водителя" in page and "Самопривоз" in page
    client.post("/mvb/scan/receive", data={"barcode": order.boxes[0].barcode})
    assert sorted(b.status for b in order.boxes) == ["picked_up", "picked_up", "received"]
    for box in order.boxes[1:] + self_order.boxes:
        client.post("/mvb/scan/receive", data={"barcode": box.barcode})
    assert {b.status for b in order.boxes + self_order.boxes} == {"received"}
    assert "Нет коробов, ожидающих приемки" in client.get("/mvb/scan/receive").get_data(as_text=True)


def test_sc_addresses_route_and_driver_sees_only_address_and_count(db, client):
    """Адреса СЦ в списке городов — маршрут водителю; на точке — адрес,
    сколько сдать и «Сдан на СЦ»."""
    from wms.models import MvbDestination

    staff = _user("staff1", "mvb_admin")
    _login(client, staff)
    client.post("/mvb/prices", data={"action": "city_add", "name": "Коледино"})
    client.post("/mvb/prices", data={
        "action": "dest_add", "marketplace": "wb", "city": "Коледино", "address": "Подольск, Коледино, ул. Троицкая 20",
    })
    assert MvbDestination.find("wb", "Коледино").address == "Подольск, Коледино, ул. Троицкая 20"
    slot = _first_slot("wb", "Коледино")
    a = _received_order(client, _user("c1", "mvb_client", _mvb_client("ИП А")), staff, slot_date=slot, box_count="2")
    b = _received_order(client, _user("c2", "mvb_client", _mvb_client("ИП Б")), staff, slot_date=slot, box_count="1")
    driver = _user("driver", "mvb_driver")
    trip = _trip(client, driver=driver)
    client.post("/mvb/pallets", data={"count": "1"})
    pallet = MvbPallet.query.order_by(MvbPallet.id.desc()).first()
    for box in a.boxes + b.boxes:
        client.post(f"/mvb/pallets/{pallet.id}/scan", data={"barcode": box.barcode})
    assert _load_scan(client, trip, pallet.number).get_json()["ok"]
    client.post(f"/mvb/trips/{trip.id}/depart")
    db.session.refresh(trip)
    stop = trip.stops[0]
    assert stop.address == "Подольск, Коледино, ул. Троицкая 20"
    assert "rtext=~" in trip.route_url() and "%D0%9F%D0%BE%D0%B4%D0%BE%D0%BB%D1%8C%D1%81%D0%BA" in trip.route_url()

    _login(client, driver)
    client.get("/mvb/driver")
    page = client.get("/mvb/driver").get_data(as_text=True)
    # водителю — адрес, сколько паллет/коробов сдать и «Сдан на СЦ», без клиентов
    assert "Маршрут по точкам" in page and "Подольск, Коледино" in page and "<b>1</b> пал." in page
    assert "ИП А" not in page and page.count("Сдан на СЦ</button>") == 1
    client.post(f"/mvb/trips/{trip.id}/stops/{stop.id}/deliver")
    db.session.refresh(trip)
    assert trip.status == "delivered" and {x.status for x in a.boxes + b.boxes} == {"delivered"}


def test_pallet_page_lists_direction_boxes_and_highlights_scanned(db, client):
    staff = _user("staff1", "mvb_admin")
    order = _received_order(client, _user("c1", "mvb_client", _mvb_client()), staff, box_count="3")
    other = _received_order(client, User.query.filter_by(username="c1").one(), staff,
                            marketplace="ozon", destination="Хоругвино", box_count="1")
    _login(client, staff)
    client.post("/mvb/pallets", data={"count": "1"})
    pallet = MvbPallet.query.one()
    data = client.post(f"/mvb/pallets/{pallet.id}/scan", data={"barcode": order.boxes[0].barcode}).get_json()
    assert data["barcode"] == order.boxes[0].barcode
    page = client.get(f"/mvb/pallets/{pallet.id}").get_data(as_text=True)
    assert "на паллете <span id=\"palletCount\">1</span> из 3" in page
    assert f'data-barcode="{order.boxes[0].barcode}" data-code="{order.boxes[0].barcode}" class="table-success"' in page
    # короба не на паллете ставятся двойным нажатием
    assert f'data-code="{order.boxes[1].barcode}" title="Двойное нажатие — поставить на паллету"' in page
    assert "mvbScanSend" in page
    assert other.boxes[0].barcode not in page  # другое направление не показываем


def test_operator_assigns_car_and_storekeeper_loads_by_plate(db, client):
    """Оператор вносит авто (госномер, модель, ФИО, телефон, план) и жмет
    «Назначить на рейс»; кладовщик выбирает авто по госномеру, «Начать
    погрузку», сканирует паллету, «Завершить погрузку»."""
    admin = _user("staff1", "mvb_admin")
    order = _received_order(client, _user("c1", "mvb_client", _mvb_client()), admin, box_count="2")
    client.post("/mvb/pallets", data={"count": "1"})
    pallet = MvbPallet.query.one()
    for box in order.boxes:
        client.post(f"/mvb/pallets/{pallet.id}/scan", data={"barcode": box.barcode})

    _login(client, _user("operator", "mvb_staff"))
    trip = _new_trip(client, ("wb", "Коледино"))
    page = client.get(f"/mvb/trips/{trip.id}").get_data(as_text=True)
    assert "Назначить на рейс" in page and "WhatsApp" not in page and "Telegram" not in page
    client.post(f"/mvb/trips/{trip.id}/plan", data={
        "car_plate": "в123ор77", "car_model": "ГАЗель Next", "driver_name": "Иванов И.", "driver_phone": "+79990001122",
        "planned_arrival_at": "2026-10-06T08:00", "planned_load_start_at": "2026-10-06T08:30",
        "planned_load_end_at": "2026-10-06T09:00",
    })
    db.session.refresh(trip)
    assert trip.status == "assigned" and trip.transport_label() == "В123ОР77 · ГАЗель Next"

    _login(client, _user("keeper", "mvb_storekeeper"))
    page = client.get("/mvb/loading").get_data(as_text=True)
    assert "В123ОР77" in page and "Начать погрузку" in page
    response = client.post("/mvb/loading", data={"trip_id": str(trip.id)})
    assert response.headers["Location"].endswith(f"/mvb/loading/{trip.id}")
    db.session.refresh(trip)
    assert trip.status == "loading" and trip.load_started_at is not None
    data = _load_scan(client, trip, pallet.number).get_json()
    assert data["ok"] and data["loaded"] == 2
    assert "Завершить погрузку" in client.get(f"/mvb/loading/{trip.id}").get_data(as_text=True)
    response = client.post(f"/mvb/trips/{trip.id}/depart", data={"back": "loading"})
    assert response.headers["Location"].endswith("/mvb/loading")
    db.session.refresh(trip)
    assert trip.status == "departed" and {b.status for b in order.boxes} == {"shipped"}
    # водитель по ссылке видит, сколько паллет сдать на точке
    client.post("/mvb/logout")
    page = client.get(f"/mvb/t/{trip.access_token}").get_data(as_text=True)
    assert "Сдать: <b>1</b> пал." in page and "Сдан на СЦ" in page


def test_admin_deletes_orders_trips_and_pallets(db, client):
    client_user = _user("client1", "mvb_client", _mvb_client())
    operator = _user("oper1", "mvb_staff")
    admin = _user("boss1", "mvb_admin")
    order = _received_order(client, client_user, admin)
    second = _received_order(client, client_user, admin, box_count="2")
    client.post("/mvb/pallets", data={"count": "1"})
    pallet = MvbPallet.query.one()
    for box in second.boxes:
        client.post(f"/mvb/pallets/{pallet.id}/scan", data={"barcode": box.barcode})
    trip = _trip(client)
    _load_scan(client, trip, order.boxes[0].barcode)
    client.post(f"/mvb/trips/{trip.id}/depart")
    assert order.boxes[0].status == "shipped"
    assert "🗑 Удалить" in client.get(f"/mvb/trips/{trip.id}").get_data(as_text=True)

    # оператор и клиент удалять не могут
    for user in (operator, client_user):
        _login(client, user)
        client.post(f"/mvb/orders/{order.id}/delete")
        client.post(f"/mvb/trips/{trip.id}/delete")
        client.post(f"/mvb/pallets/{pallet.id}/delete")
    assert db.session.get(MvbOrder, order.id) and db.session.get(MvbTrip, trip.id) and db.session.get(MvbPallet, pallet.id)
    _login(client, operator)
    assert "🗑 Удалить" not in client.get(f"/mvb/orders/{order.id}").get_data(as_text=True)

    _login(client, admin)
    client.post(f"/mvb/trips/{trip.id}/delete")
    db.session.expire_all()
    assert db.session.get(MvbTrip, trip.id) is None
    box = db.session.get(MvbBox, order.boxes[0].id)
    assert box.status == "received" and box.trip_id is None and box.trip_stop_id is None

    client.post(f"/mvb/pallets/{pallet.id}/delete")
    db.session.expire_all()
    assert db.session.get(MvbPallet, pallet.id) is None
    assert {b.pallet_id for b in second.boxes} == {None}

    box_ids = [b.id for b in order.boxes]
    client.post(f"/mvb/orders/{order.id}/delete")
    db.session.expire_all()
    assert db.session.get(MvbOrder, order.id) is None
    assert MvbBox.query.filter(MvbBox.id.in_(box_ids)).count() == 0
    assert "удалена" in client.get("/mvb/orders").get_data(as_text=True)


def test_default_prices_seeded_once_and_pickup_zones(db, client):
    """Прайс MWB по умолчанию: города с прайсом, пункты WB/Ozon, зоны
    забора; заносится один раз и не трогает уже заведенное."""
    from wms import _seed_mvb_default_prices
    from wms.models import MvbCity, MvbDestination, MvbPickupZone

    db.session.add(MvbCity(name="казань"))
    db.session.commit()
    _seed_mvb_default_prices()
    kazan = MvbCity.find("Казань")
    assert MvbCity.query.filter(db.func.lower(MvbCity.name) == "казань").count() == 1
    assert MvbPriceTier.price_for("sc", 1, kazan.id) == 600 and MvbPriceTier.price_for("sc", 11, kazan.id) == 420
    novosib = MvbCity.find("Новосибирск")
    assert [MvbPriceTier.price_for("sc", n, novosib.id) for n in (1, 11, 16)] == [1050, 870, 790]
    assert MvbDestination.find("ozon", "Хоругвино") and MvbDestination.find("wb", "Подольск 4")
    assert MvbDestination.find("wb", "Хоругвино") is None
    assert {(z.name, z.price) for z in MvbPickupZone.active()} == {
        ("Черкесск", 1000), ("Регионы", 1500), ("Хабез", 1800), ("Отрадная", 2800),
    }
    # второй раз не срабатывает: удаленное оператором не возвращается
    MvbPriceTier.query.filter_by(city_id=kazan.id).delete()
    db.session.commit()
    _seed_mvb_default_prices()
    assert MvbPriceTier.query.filter_by(city_id=kazan.id).count() == 0

    # заявка: зона забора обязательна, цена забора — по зоне
    seller = _user("seller", "mvb_client", _mvb_client())
    _login(client, seller)
    html = client.post("/mvb/orders/new", data=_multi_order_form(
        line_marketplace=["ozon", "wb"], line_destination=["Хоругвино", "Подольск 4"])).get_data(as_text=True)
    assert "Выберите зону забора" in html and MvbOrder.query.count() == 0
    zone = MvbPickupZone.query.filter_by(name="Регионы").one()
    client.post("/mvb/orders/new", data=_multi_order_form(
        line_marketplace=["ozon", "wb"], line_destination=["Хоругвино", "Подольск 4"], pickup_zone_id=str(zone.id)))
    order = MvbOrder.query.one()
    client.post(f"/mvb/orders/{order.id}/confirm")
    order = db.session.get(MvbOrder, order.id)
    assert order.pickup_cost == 1500 and order.sc_cost == 3 * 550 + 2 * 550
    assert "Зона забора" in client.get(f"/mvb/orders/{order.id}").get_data(as_text=True)

    # оператор правит зону
    _login(client, _user("operator", "mvb_staff"))
    client.post("/mvb/prices", data={"action": "zone_save", "zone_id": str(zone.id), "name": "Регионы", "price": "1600"})
    assert db.session.get(MvbPickupZone, zone.id).price == 1600
    assert "Зона *" in client.get("/mvb/prices").get_data(as_text=True)


def test_reference_tariffs_update_existing_prices_once(db):
    from wms import MVB_DEFAULT_PICKUP_ZONES, _seed_mvb_default_prices
    from wms.models import MvbCity, MvbPickupZone
    from wms.utils.mvb_tariffs import apply_reference_tariffs

    _seed_mvb_default_prices()
    city = MvbCity(name="Краснодар Южный 1 РФЦ")
    db.session.add(city)
    db.session.flush()
    db.session.add_all([
        MvbPriceTier(kind="sc", city_id=city.id, min_boxes=1, price_per_box=350),
        MvbPriceTier(kind="sc", city_id=city.id, min_boxes=11, price_per_box=280),
    ])
    zone = MvbPickupZone.query.filter_by(name="Хабез").one()
    zone.price = 1700
    db.session.commit()

    apply_reference_tariffs(db, MVB_DEFAULT_PICKUP_ZONES)
    assert MvbPriceTier.price_for("sc", 20, city.id) == 300
    assert [MvbPriceTier.price_for("sc", n, MvbCity.find("Уфа").id) for n in (1, 11, 16)] == [1050, 870, 790]
    assert MvbPriceTier.price_for("sc", 11, MvbCity.find("Софьино Быково").id) == 420
    assert MvbPriceTier.price_for("sc", 1, MvbCity.find("Крыловская").id) == 330
    assert zone.price == 1800

    zone.price = 1850
    db.session.commit()
    apply_reference_tariffs(db, MVB_DEFAULT_PICKUP_ZONES)
    assert zone.price == 1850


def test_reference_destinations_include_obukhovo_with_tariff_and_schedule(db, client):
    from wms import MVB_DEFAULT_PICKUP_ZONES, _mvb_preset_schedule
    from wms.models import MvbCity
    from wms.utils.mvb_destinations import REFERENCE_DESTINATIONS, seed_reference_destinations
    from wms.utils.mvb_tariffs import apply_reference_tariffs, tariff_city_key

    db.session.add_all([
        MvbCity(name="Радумля СЦ"),
        MvbDestination(marketplace="wb", city="Радумля СЦ", is_active=False),
    ])
    db.session.commit()
    apply_reference_tariffs(db, MVB_DEFAULT_PICKUP_ZONES)
    seed_reference_destinations(db, _mvb_preset_schedule)
    seed_reference_destinations(db, _mvb_preset_schedule)

    destinations = MvbDestination.query.all()
    assert len(destinations) == 60
    assert {(d.marketplace, tariff_city_key(d.value)) for d in destinations} == {
        (marketplace, tariff_city_key(name))
        for marketplace, names in REFERENCE_DESTINATIONS.items() for name in names
    }
    assert all(d.schedule_json for d in destinations if d.is_active)
    assert MvbDestination.find("wb", "Радумля СЦ").is_active is False

    dest = MvbDestination.find("wb", "Обухово")
    city = MvbCity.find(dest.city)
    assert [MvbPriceTier.price_for("sc", n, city.id) for n in (1, 11)] == [550, 420]
    _login(client, _user("obukhovo_client", "mvb_client", _mvb_client()))
    assert "Обухово" in client.get("/mvb/orders/new").get_data(as_text=True)


def test_pallet_cost_uses_marketplace_and_destination_rate(db, client):
    from wms.blueprints.mvb import _recalc_pallet_costs

    staff = _user("tariff_staff", "mvb_admin")
    buyer = _user("tariff_buyer", "mvb_client", _mvb_client())
    _login(client, buyer)
    client.post("/mvb/orders/new", data=_multi_order_form(
        line_marketplace=["wb", "ozon"], line_destination=["СПБ Шушары 2", "Шушары РФЦ"],
        line_boxes=["6", "6"],
    ))
    order = MvbOrder.query.one()
    client.post(f"/mvb/orders/{order.id}/confirm")
    _login(client, staff)
    client.post("/mvb/pallets", data={"count": "2"})
    for line, pallet in zip(order.lines, MvbPallet.query.order_by(MvbPallet.id)):
        for box in line.boxes:
            box.pallet_id = pallet.id
    _recalc_pallet_costs([order])
    assert order.pallet_cost == 550 + 500


def test_pallet_cost_from_threshold_and_pallet_limit(db, client):
    """Палетирование: клиенту — только от порога коробов (по умолчанию 10),
    цена × число паллет по максимуму коробов (по умолчанию 20); больше
    максимума на паллету не сканируется. Здесь порог 3, максимум 4."""
    staff = _user("staff1", "mvb_admin")
    a = _received_order(client, _user("c1", "mvb_client", _mvb_client("ИП А")), staff, box_count="3")
    b = _received_order(client, _user("c2", "mvb_client", _mvb_client("ИП Б")), staff, box_count="1")
    c = _received_order(client, _user("c3", "mvb_client", _mvb_client("ИП В")), staff, box_count="5")
    page = client.get("/mvb/prices").get_data(as_text=True)
    assert 'name="pallet_min" type="number" min="1" class="form-control w-auto" value="10"' in page
    assert 'name="pallet_max" type="number" min="1" class="form-control w-auto" value="20"' in page
    client.post("/mvb/prices", data={"action": "pallet_price", "pallet_price": "500", "pallet_min": "3", "pallet_max": "4"})
    for _ in range(3):
        client.post("/mvb/pallets", data={"count": "1"})
    p1, p2, p3 = MvbPallet.query.order_by(MvbPallet.id).all()
    for box in a.boxes:
        client.post(f"/mvb/pallets/{p1.id}/scan", data={"barcode": box.barcode})
    client.post(f"/mvb/pallets/{p1.id}/scan", data={"barcode": b.boxes[0].barcode})
    full = client.post(f"/mvb/pallets/{p1.id}/scan", data={"barcode": c.boxes[0].barcode})
    assert full.status_code == 409 and "максимум 4" in full.get_json()["message"]
    for box in c.boxes[:4]:
        client.post(f"/mvb/pallets/{p2.id}/scan", data={"barcode": box.barcode})
    client.post(f"/mvb/pallets/{p3.id}/scan", data={"barcode": c.boxes[4].barcode})
    db.session.expire_all()
    a, b, c = (db.session.get(MvbOrder, o.id) for o in (a, b, c))
    assert a.pallet_cost == 500  # 3 кор. — порог, одна паллета
    assert b.pallet_cost == 0  # 1 кор. — меньше порога, бесплатно
    assert c.pallet_cost == 1000  # 5 кор. — две паллеты по 4
    assert "палетирование 500.00" in client.get(f"/mvb/orders/{a.id}").get_data(as_text=True)

    # короб снят с паллеты — меньше порога, палетирование не выставляется
    client.post(f"/mvb/pallets/{p1.id}/remove/{a.boxes[0].id}")
    db.session.expire_all()
    assert db.session.get(MvbOrder, a.id).pallet_cost == 0
    page = client.get("/mvb/reports?date_from=2000-01-01&date_to=2100-01-01").get_data(as_text=True)
    assert "Палетирование" in page


def test_lamoda_and_yandex_market_destinations(db, client):
    _login(client, _user("staff1", "mvb_admin"))
    client.post("/mvb/prices", data={"action": "city_add", "name": "Подольск"})
    for mp in ("lamoda", "yandex"):
        client.post("/mvb/prices", data={"action": "dest_add", "marketplace": mp, "city": "Подольск", "address": "ул. Складская, 1"})
    assert {d.marketplace for d in MvbDestination.query.filter_by(city="Подольск")} == {"lamoda", "yandex"}
    page = client.get("/mvb/prices").get_data(as_text=True)
    assert "Lamoda" in page and "Яндекс Маркет" in page
    assert MvbOrderLine.make_short_label("yandex", "Подольск") == "ЯМ Подольск"


def test_vehicles_page_has_no_drivers_and_users_page_hides_drivers(db, client):
    _login(client, _user("staff2", "mvb_admin"))
    driver = _user("drv_x", "mvb_driver")
    own = _vehicle(10, driver)
    page = client.get("/mvb/vehicles").get_data(as_text=True)
    assert own.plate not in page and 'name="driver_id"' not in page
    assert client.post("/mvb/vehicles", data={"vehicle_id": str(own.id), "plate": "X1", "capacity_boxes": "5"}).status_code == 404
    assert "drv_x" not in client.get("/mvb/admin/users").get_data(as_text=True)
    assert "drv_x" in client.get("/mvb/drivers").get_data(as_text=True)


def test_client_sees_driver_data_for_pass(db, client):
    """В заявке клиента — данные водителя для пропуска; пока рейс не
    назначен — заглушка."""
    seller = _user("seller", "mvb_client", _mvb_client())
    staff = _user("staff1", "mvb_admin")
    order = _received_order(client, seller, staff, box_count="2")
    _login(client, seller)
    page = client.get(f"/mvb/orders/{order.id}").get_data(as_text=True)
    assert "Здесь появятся данные водителя для пропуска" in page

    _login(client, staff)
    trip = _new_trip(client, ("wb", "Коледино"))
    client.post(f"/mvb/trips/{trip.id}/plan", data={
        "car_plate": "А777АА09", "car_model": "Газель", "driver_name": "Иванов Иван", "driver_phone": "+79991112233",
        "planned_arrival_at": "2026-10-06T09:00",
    })
    _login(client, seller)
    page = client.get(f"/mvb/orders/{order.id}").get_data(as_text=True)
    assert "Здесь появятся данные водителя" not in page
    assert "Иванов Иван" in page and "А777АА09" in page and "Газель" in page
    assert "+79991112233" not in page


def test_mvb_guide_for_every_role(db, client):
    import os
    for name, role in [("c", "mvb_client"), ("d", "mvb_driver"), ("o", "mvb_staff"), ("k", "mvb_storekeeper")]:
        _login(client, _user(name, role, _mvb_client(name) if role == "mvb_client" else None))
        page = client.get("/mvb/guide").get_data(as_text=True)
        assert "Как работает доставка коробов на СЦ" in page and "🎓 Обучение" in page
        assert 'class="mine"' in page
    static = os.path.join(os.path.dirname(__file__), "..", "wms", "static", "mvb_onboarding")
    import re
    for img in set(re.findall(r"mvb_onboarding/([\w.]+\.png)", page)):
        assert os.path.exists(os.path.join(static, img)), img


def test_direction_cannot_be_planned_into_two_trips(db, client):
    """Направление, уже запланированное в рейс, пропадает из «К отправке» и
    второй рейс на него не создается (баг: одна заявка — два водителя)."""
    staff = _user("staff1", "mvb_admin")
    order = _received_order(client, _user("c1", "mvb_client", _mvb_client()), staff,
                            marketplace="ozon", destination="Волгоград", box_count="1")
    key = f"ozon|Волгоград|{order.lines[0].slot_date.isoformat()}"
    _palletize_loose()
    client.post("/mvb/trips/new", data={"dir": [key]})
    _palletize_loose()
    client.post("/mvb/trips/new", data={"dir": [key]})
    assert MvbTrip.query.count() == 1
    _palletize_loose()
    client.get("/mvb/dispatch")
    _palletize_loose()
    page = client.get("/mvb/dispatch").get_data(as_text=True)
    # паллета видна (она еще на складе), но второй раз в рейс ее не отметить
    trip = MvbTrip.query.one()
    assert f"в рейсе {trip.number}" in page and 'class="form-check-input mvb-pal"' not in page
    # рейс отменен — направление снова можно отправить
    trip = MvbTrip.query.one()
    client.post(f"/mvb/trips/{trip.id}/cancel")
    _palletize_loose()
    client.post("/mvb/trips/new", data={"dir": [key]})
    assert MvbTrip.query.count() == 2


def test_sc_driver_link_expires_day_after_route_finished(db, client):
    from datetime import timedelta
    staff = _user("staff1", "mvb_admin")
    _login(client, staff)
    trip = _new_trip(client, ("wb", "Коледино"))
    url = f"/mvb/t/{trip.access_token}"
    assert client.get(url).status_code == 200
    trip.status, trip.delivered_at = "delivered", datetime.utcnow() - timedelta(hours=2)
    db.session.commit()
    assert client.get(url).status_code == 200
    trip.delivered_at = datetime.utcnow() - timedelta(days=2)
    db.session.commit()
    resp = client.get(url)
    assert resp.status_code == 410 and "Ссылка больше не действует" in resp.get_data(as_text=True)


def test_screens_by_role_driver_and_keeper_do_not_see_orders(db, client):
    """Водитель не видит раздел заявок (свои экраны забора); кладовщик
    смотрит карточку заявки без стоимости, но не список и не правку."""
    seller = _user("seller", "mvb_client", _mvb_client())
    _login(client, seller)
    order = _confirmed_order(client)
    driver, keeper = _user("drv", "mvb_driver"), _user("kpr", "mvb_storekeeper")
    _login(client, driver)
    for url in ("/mvb/orders", f"/mvb/orders/{order.id}", "/mvb/orders/new", f"/mvb/orders/{order.id}/labels.pdf"):
        assert client.get(url).status_code == 302, url
    assert client.post(f"/mvb/orders/{order.id}/cancel").status_code == 302
    assert db.session.get(MvbOrder, order.id).status == "confirmed"
    _login(client, keeper)
    assert client.get("/mvb/orders").status_code == 302
    page = client.get(f"/mvb/orders/{order.id}").get_data(as_text=True)
    assert order.number in page and "Стоимость:" not in page and "Отменить</button>" not in page


def test_partial_pickup_when_boxes_do_not_fit(db, client):
    """Все короба не влезли: водитель забирает часть, остаток возвращается
    в ленту забора и его берет другой водитель."""
    _login(client, _user("seller", "mvb_client", _mvb_client()))
    order = _confirmed_order(client, box_count="5")
    d1, d2 = _user("driver1", "mvb_driver"), _user("driver2", "mvb_driver")
    _login(client, d1)
    client.post(f"/mvb/driver/orders/{order.id}/take")
    # влезло только 3 из 5 — водитель указывает, сколько забрал
    resp = client.post(f"/mvb/driver/orders/{order.id}/picked", data={"count": "3"})
    assert resp.headers["Location"].endswith("/mvb/driver")
    order = db.session.get(MvbOrder, order.id)
    assert order.driver_id is None and order.pickup_done_at is None
    assert sum(1 for b in order.boxes if b.status == "picked_up") == 3

    _login(client, d2)
    feed = client.get("/mvb/driver").get_data(as_text=True)
    assert order.number in feed or order.client.name in feed
    assert "2 (из 5)" in feed
    client.post(f"/mvb/driver/orders/{order.id}/take")
    client.post(f"/mvb/driver/orders/{order.id}/picked", data={"count": "2"})
    assert db.session.get(MvbOrder, order.id).pickup_done_at is not None


def test_operator_creates_pickup_driver_with_vehicle(db, client):
    _login(client, _user("oper_drv", "mvb_staff"))
    assert client.get("/mvb/drivers").status_code == 200
    # Роль «Водитель» в «Пользователях» больше не выдается — только через «Водители».
    client.post("/mvb/admin/users", data={"username": "d0", "password": "secret1", "role": "mvb_driver"})
    assert User.query.filter_by(username="d0").first() is None
    # Без авто водителя не создать.
    client.post("/mvb/drivers", data={"full_name": "Иванов И.И.", "username": "ivanov", "password": "secret1"})
    assert User.query.filter_by(username="ivanov").first() is None
    client.post("/mvb/drivers", data={
        "full_name": "Иванов Иван", "model": "ГАЗель", "plate": "а001аа09", "capacity_boxes": "120",
        "username": "ivanov", "password": "secret1",
    })
    driver = User.query.filter_by(username="ivanov").one()
    assert driver.role == "mvb_driver" and driver.check_password("secret1")
    vehicle = MvbVehicle.query.filter_by(driver_id=driver.id).one()
    assert (vehicle.plate, vehicle.model, vehicle.capacity_boxes) == ("А001АА09", "ГАЗель", 120)
    page = client.get("/mvb/drivers").get_data(as_text=True)
    assert "Иванов Иван" in page and "А001АА09" in page
    # Правка авто, новый пароль, отключение.
    client.post("/mvb/drivers", data={
        "driver_id": str(driver.id), "full_name": "Иванов Иван", "model": "Ford Transit", "plate": "в002вв09",
        "capacity_boxes": "150", "password": "newpass1",
    })
    db.session.refresh(driver)
    db.session.refresh(vehicle)
    assert vehicle.plate == "В002ВВ09" and vehicle.capacity_boxes == 150
    assert driver.check_password("newpass1") and not driver.is_active_user and not vehicle.is_active
    # Водитель сам сюда не попадает.
    _login(client, _user("drv_other", "mvb_driver"))
    assert client.get("/mvb/drivers").status_code == 302


def test_self_delivery_needs_dropoff_city_and_date(db, client):
    seller = _user("seller_self", "mvb_client", _mvb_client())
    _login(client, seller)
    page = client.get("/mvb/orders/new").get_data(as_text=True)
    assert "Город сдачи" in page and "Учкекен" in page and "Пятигорск" in page
    _create_order(client, delivery_method="self", pickup_address="", planned_date="2026-10-15", dropoff_city="")
    assert MvbOrder.query.count() == 0  # без города
    _create_order(client, delivery_method="self", pickup_address="", planned_date="", dropoff_city="Черкесск")
    assert MvbOrder.query.count() == 0  # без даты
    _create_order(client, delivery_method="self", pickup_address="ул. Мира 1", planned_date="2026-10-15", dropoff_city="Учкекен")
    order = MvbOrder.query.one()
    assert order.dropoff_city == "Учкекен" and str(order.planned_date) == "2026-10-15" and order.pickup_address is None
    detail = client.get(f"/mvb/orders/{order.id}").get_data(as_text=True)
    assert "Город сдачи:</b> Учкекен" in detail


def test_loading_only_by_pallets(db, client):
    """Без паллеты короб в машину не грузится; скан короба с паллеты грузит
    всю паллету."""
    admin = _user("staff1", "mvb_admin")
    order = _received_order(client, _user("c1", "mvb_client", _mvb_client()), admin, box_count="3")
    trip = _trip(client)
    for box in order.boxes:  # тестовые паллеты рейса убираем — короба снова без паллеты
        box.pallet_id = None
    db.session.commit()
    loose = order.boxes[2]
    response = client.post(f"/mvb/trips/{trip.id}/scan", data={"barcode": loose.barcode})
    assert response.status_code == 409 and "не на паллете" in response.get_json()["message"]
    assert loose.trip_id is None and loose.status == "received"

    client.post("/mvb/pallets", data={"count": "1"})
    pallet = MvbPallet.query.order_by(MvbPallet.id.desc()).first()
    for box in order.boxes[:2]:
        client.post(f"/mvb/pallets/{pallet.id}/scan", data={"barcode": box.barcode})
    data = client.post(f"/mvb/trips/{trip.id}/scan", data={"barcode": order.boxes[0].barcode}).get_json()
    assert data["ok"] and data["loaded"] == 2 and pallet.number in data["message"]
    assert {b.status for b in order.boxes[:2]} == {"loaded"} and loose.status == "received"


def test_trip_vehicle_picked_from_sc_cars(db, client):
    """На рейс СЦ машина выбирается из «Машин для СЦ»: машины штатных
    водителей в списке нет, госномер/модель/вместимость подставляются."""
    _login(client, _user("operator", "mvb_admin"))
    sc_car = MvbVehicle(plate="е777кх09", model="ГАЗель", capacity_boxes=150)
    own_car = MvbVehicle(plate="Т001ТТ09", capacity_boxes=40, driver_id=_user("drv", "mvb_driver").id)
    db.session.add_all([sc_car, own_car])
    db.session.commit()
    trip = _new_trip(client, ("wb", "Коледино"))
    page = client.get(f"/mvb/trips/{trip.id}").get_data(as_text=True)
    assert 'name="vehicle_id"' in page and 'data-plate="е777кх09"' in page and "Т001ТТ09" not in page
    client.post(f"/mvb/trips/{trip.id}/plan", data={"vehicle_id": str(sc_car.id), "car_plate": "", "driver_name": "Петров"})
    db.session.refresh(trip)
    assert trip.vehicle_id == sc_car.id and trip.car_plate == "Е777КХ09"
    assert trip.car_model == "ГАЗель" and trip.capacity() == 150 and trip.status == "assigned"


def test_operator_receives_all_boxes_if_driver_forgot_to_scan(db, client):
    """Водитель забыл отсканировать — оператор принимает все короба заявки на
    склад одной кнопкой."""
    client_user = _user("client1", "mvb_client", _mvb_client())
    _login(client, client_user)
    order = _confirmed_order(client)
    driver = _user("driver", "mvb_driver")
    _login(client, driver)
    client.post(f"/mvb/driver/orders/{order.id}/picked", data={"count": "1"})

    _login(client, client_user)
    assert client.post(f"/mvb/orders/{order.id}/receive-all").status_code == 302
    assert order.boxes[1].status == "created"  # клиенту кнопка не доступна

    _login(client, _user("operator", "mvb_staff"))
    page = client.get(f"/mvb/orders/{order.id}").get_data(as_text=True)
    assert f"Принять все короба на склад ({len(order.boxes)})" in page
    client.post(f"/mvb/orders/{order.id}/receive-all")
    db.session.refresh(order)
    assert {b.status for b in order.boxes} == {"received"}
    assert all(b.received_at for b in order.boxes) and order.pickup_done_at is not None
    assert "Принять все короба на склад" not in client.get(f"/mvb/orders/{order.id}").get_data(as_text=True)


def test_badge_near_pickup_section_when_new_pickup_order_appears(db, client):
    """Появилась заявка на забор — значок с количеством у «Заявок на забор»
    водителя и у «Заявок в работе» оператора (без водителя)."""
    driver = _user("driver", "mvb_driver")
    operator = _user("operator", "mvb_staff")
    _login(client, driver)
    nav = client.get("/mvb/driver").get_data(as_text=True).split("</nav>")[0]
    assert 'data-mvb-badge="pickup" title="Заявок ждут забора">0</span>' in nav

    _login(client, _user("seller", "mvb_client", _mvb_client()))
    order = _confirmed_order(client)
    _confirmed_order(client, delivery_method="self", pickup_address="")  # самопривоз не считается

    _login(client, driver)
    nav = client.get("/mvb/driver").get_data(as_text=True).split("</nav>")[0]
    assert 'Заявки на забор <span class="badge bg-warning text-dark" data-mvb-badge="pickup" title="Заявок ждут забора">1</span>' in nav
    # значок обновляется без перезагрузки страницы — по запросу /mvb/badges
    assert client.get("/mvb/badges").get_json()["pickup"] == 1 and "mvb/badges" in nav + client.get("/mvb/driver").get_data(as_text=True)
    _login(client, operator)
    nav = client.get("/mvb/orders").get_data(as_text=True).split("</nav>")[0]
    assert 'title="Забор без водителя">1</span>' in nav
    assert client.get("/mvb/badges").get_json()["need_driver"] == 1

    # забрал — значок пропал
    _login(client, driver)
    client.post(f"/mvb/driver/orders/{order.id}/picked", data={"count": str(len(order.boxes))})
    assert client.get("/mvb/badges").get_json()["pickup"] == 0


def test_received_boxes_without_pallet_are_flagged_for_palletizing(db, client):
    """Принятые короба обязательно собираются в паллеты: значок у «Паллет»
    и список направлений с коробами без паллеты."""
    keeper = _user("keeper", "mvb_storekeeper")
    order = _received_order(client, _user("c1", "mvb_client", _mvb_client()), keeper, box_count="2")
    page = client.get("/mvb/pallets").get_data(as_text=True)
    assert 'data-mvb-badge="unpalletized" title="Короба на складе без паллеты">2</span>' in page
    assert "Короба без паллеты" in page and "<b>2</b> кор." in page
    client.post("/mvb/pallets", data={"count": "1"})
    pallet = MvbPallet.query.one()
    for box in order.boxes:
        client.post(f"/mvb/pallets/{pallet.id}/scan", data={"barcode": box.barcode})
    assert client.get("/mvb/badges").get_json()["unpalletized"] == 0
    assert "Короба без паллеты" not in client.get("/mvb/pallets").get_data(as_text=True)


def test_driver_filters_pickup_orders_by_zone(db, client):
    """В «Заявках на забор» фильтр по типу забора (зоне)."""
    from wms.models import MvbPickupZone

    _login(client, _user("seller", "mvb_client", _mvb_client()))
    a = _confirmed_order(client)
    b = _confirmed_order(client)
    town = MvbPickupZone.query.filter_by(name="Черкесск").first() or MvbPickupZone(name="Черкесск", price=1000)
    region = MvbPickupZone.query.filter_by(name="Регионы").first() or MvbPickupZone(name="Регионы", price=1500)
    db.session.add_all([town, region])
    db.session.commit()
    a.pickup_zone_id, b.pickup_zone_id = town.id, region.id
    db.session.commit()

    _login(client, _user("driver", "mvb_driver"))
    page = client.get("/mvb/driver").get_data(as_text=True)
    assert "Тип забора:" in page and a.number in page and b.number in page
    assert f"/mvb/driver?zone={town.id}" in page and f"/mvb/driver?zone={region.id}" in page
    page = client.get(f"/mvb/driver?zone={region.id}").get_data(as_text=True)
    assert b.number in page and a.number not in page and "<b>Тип забора:</b> Регионы" in page


def test_dispatch_shows_only_palletized_boxes_and_admin_removes_row(db, client):
    """В «К отправке» — только короба на паллетах; администратор убирает
    строку: короба снимаются с паллет и остаются на складе."""
    admin = _user("admin1", "mvb_admin")
    order = _received_order(client, _user("c1", "mvb_client", _mvb_client()), admin, box_count="2")
    page = client.get("/mvb/dispatch").get_data(as_text=True)
    assert "Нет коробов, ожидающих отправки" in page and "<b>2</b> кор. без паллеты" in page

    client.post("/mvb/pallets", data={"count": "1"})
    pallet = MvbPallet.query.one()
    for box in order.boxes:
        client.post(f"/mvb/pallets/{pallet.id}/scan", data={"barcode": box.barcode})
    page = client.get("/mvb/dispatch").get_data(as_text=True)
    assert pallet.number in page and "/mvb/dispatch/remove" in page

    key = f"wb|Коледино|{order.lines[0].slot_date.isoformat() if order.lines[0].slot_date else ''}"
    _login(client, _user("operator", "mvb_staff"))
    client.post("/mvb/dispatch/remove", data={"key": key})
    assert MvbPallet.query.count() == 1  # оператору удалять нельзя
    assert "/mvb/dispatch/remove" not in client.get("/mvb/dispatch").get_data(as_text=True)

    _login(client, admin)
    client.post("/mvb/dispatch/remove", data={"key": key})
    assert {b.status for b in order.boxes} == {"received"} and all(b.pallet_id is None for b in order.boxes)
    assert MvbPallet.query.count() == 0
    assert "Нет коробов, ожидающих отправки" in client.get("/mvb/dispatch").get_data(as_text=True)


def test_orders_filter_by_delivery_type(db, client):
    """В заявках фильтр по типу забора: самопривоз или забор ТК."""
    _login(client, _user("seller", "mvb_client", _mvb_client()))
    pick = _confirmed_order(client)
    self_ = _confirmed_order(client, delivery_method="self", pickup_address="")
    _login(client, _user("operator", "mvb_staff"))
    page = client.get("/mvb/orders").get_data(as_text=True)
    # вкладки «Забор ТК» (по умолчанию) и «Самопривоз»
    assert "nav-tabs" in page and "Забор ТК" in page and f'>{pick.number}</a>' in page and f'>{self_.number}</a>' not in page
    page = client.get("/mvb/orders?method=self").get_data(as_text=True)
    assert f'>{self_.number}</a>' in page and f'>{pick.number}</a>' not in page
    # назначение водителя без перезагрузки — JSON-ответ
    driver = _user("drv", "mvb_driver")
    data = client.post(f"/mvb/orders/{pick.id}/driver", data={"driver_id": str(driver.id)},
                       headers={"X-Requested-With": "fetch"}).get_json()
    assert data["ok"] and data["assigned"] and db.session.get(MvbOrder, pick.id).driver_id == driver.id
    assert "js-assign" in client.get("/mvb/orders").get_data(as_text=True)
    assert "mvb-ajax.js" in page


def test_pallet_stickers_without_direction(db, client):
    """«Создать стикеры паллет»: N пустых паллет и PDF стикеров; направление
    паллета получает от первого отсканированного короба."""
    keeper = _user("keeper", "mvb_admin")
    _login(client, keeper)
    order = _received_order(client, _user("c1", "mvb_client", _mvb_client()), keeper, box_count="3")
    other = _received_order(client, _user("c2", "mvb_client", _mvb_client("ИП Б")), keeper,
                            box_count="1", destination="Электросталь")
    page = client.get("/mvb/pallets").get_data(as_text=True)
    assert "нужно паллет" in page and "Создать стикеры" in page
    assert "Новая паллета" not in page and "create_n" not in page
    resp = client.post("/mvb/pallets", data={"count": "3"})
    assert resp.mimetype == "application/pdf"
    pallets = MvbPallet.query.order_by(MvbPallet.id).all()
    assert len(pallets) == 3 and all(p.marketplace == "" and not p.boxes for p in pallets)
    client.post("/mvb/pallets", data={"count": "0"})
    assert MvbPallet.query.count() == 3
    # скан стикера открывает паллету
    resp = client.get(f"/mvb/pallets?code={pallets[0].number.lower()}")
    assert resp.status_code == 302 and resp.headers["Location"].endswith(f"/mvb/pallets/{pallets[0].id}")
    assert "Паллета пустая" in client.get(f"/mvb/pallets/{pallets[0].id}").get_data(as_text=True)
    # первый короб задает направление, короб другого направления не встает
    data = client.post(f"/mvb/pallets/{pallets[0].id}/scan", data={"barcode": order.boxes[0].barcode}).get_json()
    assert data["ok"] and data["assigned"]
    db.session.refresh(pallets[0])
    assert pallets[0].marketplace == "wb" and pallets[0].destination == "Коледино"
    data = client.post(f"/mvb/pallets/{pallets[0].id}/scan", data={"barcode": order.boxes[1].barcode}).get_json()
    assert data["ok"] and not data["assigned"]
    # скан стикера другой паллеты в поле коробов — переход к ней
    data = client.post(f"/mvb/pallets/{pallets[0].id}/scan", data={"barcode": pallets[1].number}).get_json()
    assert data["goto"].endswith(f"/mvb/pallets/{pallets[1].id}")
    # короб другого направления тоже встает на паллету
    data = client.post(f"/mvb/pallets/{pallets[0].id}/scan", data={"barcode": other.boxes[0].barcode}).get_json()
    assert data["ok"]
    client.post(f"/mvb/pallets/{pallets[0].id}/scan", data={"barcode": order.boxes[2].barcode})
    assert client.get(f"/mvb/pallets/{pallets[2].id}/label.pdf").status_code == 200
    # рейс по смешанной паллете: точка на каждое направление, на погрузке
    # каждый короб встает на свою точку
    page = client.get("/mvb/dispatch").get_data(as_text=True)
    assert "+" in page and pallets[0].number in page
    client.post("/mvb/trips/new", data={"pallet_id": [str(pallets[0].id)]})
    trip = MvbTrip.query.one()
    assert sorted((st.destination, st.planned_boxes) for st in trip.stops) == [("Коледино", 3), ("Электросталь", 1)]
    client.post(f"/mvb/trips/{trip.id}/plan", data={"vehicle_id": str(_vehicle(10).id)})
    data = client.post(f"/mvb/trips/{trip.id}/scan", data={"barcode": pallets[0].number}).get_json()
    assert data["ok"] and data["loaded"] == 4
    db.session.refresh(other.boxes[0])
    assert other.boxes[0].trip_stop.destination == "Электросталь"
    assert order.boxes[0].trip_stop.destination == "Коледино"


def test_dispatch_pallets_to_trip_and_loading_list(db, client):
    """«К отправке» — список паллет: отмечаем и «Создать рейс»; на погрузке
    кладовщик видит паллеты своего авто и сканирует их."""
    admin = _user("admin1", "mvb_admin")
    order = _received_order(client, _user("c1", "mvb_client", _mvb_client()), admin, box_count="2")
    other = _received_order(client, _user("c2", "mvb_client", _mvb_client("ИП Б")), admin, box_count="1")
    for o in (order, other):
        client.post("/mvb/pallets", data={"count": "1"})
        pallet = MvbPallet.query.order_by(MvbPallet.id.desc()).first()
        for box in o.boxes:
            client.post(f"/mvb/pallets/{pallet.id}/scan", data={"barcode": box.barcode})
    p1, p2 = MvbPallet.query.order_by(MvbPallet.id).all()
    page = client.get("/mvb/dispatch").get_data(as_text=True)
    assert "Паллеты на складе к отправке: 2" in page and p1.number in page and p2.number in page
    client.post("/mvb/trips/new", data={"pallet_id": [str(p1.id)]})
    trip = MvbTrip.query.one()
    assert trip.planned_boxes == 2 and p1.planned_trip_id == trip.id and p2.planned_trip_id is None
    # паллета в рейсе остается на складе, пока ее не отсканируют в машину
    page = client.get("/mvb/dispatch").get_data(as_text=True)
    assert "Паллеты на складе к отправке: 2" in page and "ждут погрузки: 1" in page
    assert f"в рейсе {trip.number}" in page and f'name="pallet_id" value="{p1.id}"' not in page
    # повторно ту же паллету в рейс не взять
    client.post("/mvb/trips/new", data={"pallet_id": [str(p1.id)]})
    assert MvbTrip.query.count() == 1

    vehicle = _vehicle(10)
    client.post(f"/mvb/trips/{trip.id}/plan", data={"vehicle_id": str(vehicle.id)})
    page = client.get(f"/mvb/loading/{trip.id}").get_data(as_text=True)
    assert f'data-pallet="{p1.number}"' in page and "погружено <span id=\"palLoaded\">0</span> из 1" in page
    data = client.post(f"/mvb/trips/{trip.id}/scan", data={"barcode": p1.number}).get_json()
    assert data["ok"] and data["pallet"] == p1.number and data["loaded"] == 2
    assert "погружено <span id=\"palLoaded\">1</span> из 1" in client.get(f"/mvb/loading/{trip.id}").get_data(as_text=True)
    page = client.get("/mvb/dispatch").get_data(as_text=True)
    assert "Паллеты на складе к отправке: 1" in page and p1.number not in page
    # кладовщик не нажал «Завершить погрузку» — у водителя по ссылке уже
    # есть «Сдан на СЦ», и первая отметка сама отправляет рейс
    assert trip.status == "loading"
    g.pop("_login_user", None)
    client.post("/mvb/logout")
    page = client.get(f"/mvb/t/{trip.access_token}").get_data(as_text=True)
    assert "Сдан на СЦ" in page
    stop = trip.stops[0]
    client.post(f"/mvb/t/{trip.access_token}/stops/{stop.id}/deliver")
    db.session.refresh(trip)
    assert trip.departed_at is not None and stop.result == "delivered"
    assert all(b.status == "delivered" for b in p1.boxes)


def test_operator_sees_and_checks_pallet_contents(db, client):
    admin = _user("admin_check", "mvb_admin")
    order = _received_order(client, _user("c_check", "mvb_client", _mvb_client()), admin, box_count="2")
    _palletize_loose()
    pallet = MvbPallet.query.order_by(MvbPallet.id).first()
    pallet_boxes = list(pallet.boxes)

    operator = _user("operator_check", "mvb_staff")
    _login(client, operator)
    page = client.get("/mvb/orders").get_data(as_text=True)
    assert "Паллеты" in page and "Проверка паллеты" in page
    assert client.get("/mvb/pallets").status_code == 200
    page = client.post("/mvb/pallet-check", data={"code": pallet.number}).get_data(as_text=True)
    assert pallet.number in page and order.number in page
    assert all(box.barcode in page for box in pallet_boxes)


def test_cannot_load_pallet_from_another_trip(db, client):
    admin = _user("admin_foreign", "mvb_admin")
    first = _received_order(client, _user("c_foreign1", "mvb_client", _mvb_client()), admin, box_count="1")
    second = _received_order(client, _user("c_foreign2", "mvb_client", _mvb_client("ИП Второй")), admin, box_count="1")
    _palletize_loose()
    p1, p2 = MvbPallet.query.order_by(MvbPallet.id).all()
    client.post("/mvb/trips/new", data={"pallet_id": [str(p1.id)]})
    trip1 = MvbTrip.query.order_by(MvbTrip.id).first()
    client.post("/mvb/trips/new", data={"pallet_id": [str(p2.id)]})
    trip2 = MvbTrip.query.order_by(MvbTrip.id.desc()).first()
    client.post(f"/mvb/trips/{trip1.id}/plan", data={"vehicle_id": str(_vehicle(10).id)})

    response = client.post(f"/mvb/trips/{trip1.id}/scan", data={"barcode": p2.number})
    data = response.get_json()
    assert response.status_code == 409 and not data["ok"] and trip2.number in data["message"]
    db.session.refresh(second.boxes[0])
    assert second.boxes[0].status == "received" and second.boxes[0].trip_id is None
    assert first.boxes[0].trip_id is None


def test_admin_bulk_deletes_selected_orders(db, client):
    admin = _user("admin_bulk", "mvb_admin")
    seller = _user("seller_bulk", "mvb_client", _mvb_client())
    _login(client, seller)
    _create_order(client)
    _create_order(client, destination="Электросталь")
    ids = [o.id for o in MvbOrder.query.order_by(MvbOrder.id).all()]

    _login(client, admin)
    page = client.get("/mvb/orders").get_data(as_text=True)
    assert "Удалить выбранные" in page and 'name="order_id"' in page
    client.post("/mvb/orders/delete-selected", data={"order_id": [str(i) for i in ids]})
    assert MvbOrder.query.count() == 0


def test_delivery_schedule_shows_nearest_dates_and_validates_slot(db, client):
    admin = _user("admin_schedule", "mvb_admin")
    destination = MvbDestination(marketplace="wb", city="Коледино", is_active=True)
    db.session.add(destination)
    db.session.commit()
    _login(client, admin)
    # Отправка в понедельник, выгрузка в четверг.
    response = client.post("/mvb/delivery-schedule", data={
        "destination_id": str(destination.id), "ship_day": "0", "delivery_day": "3",
    })
    assert response.status_code == 302
    db.session.refresh(destination)
    assert '"0": 3' in destination.schedule_json
    schedule_page = client.get("/mvb/delivery-schedule").get_data(as_text=True)
    assert "Коледино" in schedule_page and 'name="ship_day"' in schedule_page and 'name="delivery_day"' in schedule_page

    seller = _user("seller_schedule", "mvb_client", _mvb_client())
    _login(client, seller)
    page = client.get("/mvb/orders/new").get_data(as_text=True)
    today = (datetime.utcnow() + timedelta(hours=3)).date()
    monday = today + timedelta(days=(0 - today.weekday()) % 7)
    thursday = monday + timedelta(days=3)
    assert thursday.strftime("%d.%m") in page and "Ближайшая выгрузка по графику" in page

    wrong = thursday + timedelta(days=1)
    page = _create_order(client, slot_date=wrong.isoformat()).get_data(as_text=True)
    assert "по графику эта дата недоступна" in page.lower() and MvbOrder.query.count() == 0
    _create_order(client, slot_date=thursday.isoformat())
    assert MvbOrder.query.count() == 1


def test_delivery_schedule_presets_from_reference_images(db):
    from wms import _seed_mvb_default_schedules
    from wms.models import AppSetting

    wb = MvbDestination(marketplace="wb", city="Коледино", is_active=True)
    ozon = MvbDestination(marketplace="ozon", city="Невинномысск РФЦ", is_active=True)
    yandex = MvbDestination(marketplace="yandex", city="Софьино", is_active=True)
    custom = MvbDestination(marketplace="wb", city="СЦ Истра", is_active=True, schedule_json='{"2": 4}')
    old_auto = MvbDestination(
        marketplace="ozon", city="Ростов РФЦ 2", is_active=True,
        schedule_json='{"0": 3, "1": 3, "2": 5, "3": 5}',
    )
    removed_auto = MvbDestination(
        marketplace="wb", city="Щеглово", is_active=True,
        schedule_json='{"0": 3, "1": 5, "2": 5, "3": 0, "4": 0}',
    )
    unknown = MvbDestination(
        marketplace="wb", city="Новое направление", is_active=True,
        schedule_json='{"6": 6}',
    )
    db.session.add_all([wb, ozon, yandex, custom, old_auto, removed_auto, unknown])
    # Имитируем сервер, на котором предыдущая версия уже запускалась.
    db.session.add(AppSetting(key="mvb_default_delivery_schedules_v2", value="1"))
    db.session.commit()

    _seed_mvb_default_schedules()
    db.session.refresh(wb)
    db.session.refresh(ozon)
    db.session.refresh(yandex)
    db.session.refresh(custom)
    db.session.refresh(old_auto)
    db.session.refresh(removed_auto)
    db.session.refresh(unknown)
    assert wb.schedule_json == '{"0": 3, "1": 5, "2": 5, "3": 0, "4": 0, "5": 2}'
    assert ozon.schedule_json == '{"0": 1, "1": 2, "2": 3, "3": 4, "4": 5, "5": 6}'
    assert yandex.schedule_json == '{"0": 4, "1": 4}'
    assert custom.schedule_json == '{"0": 3, "1": 5, "2": 5, "3": 0, "4": 0, "5": 2}'
    assert old_auto.schedule_json == '{"0": 2, "1": 3, "2": 4}'
    assert removed_auto.schedule_json is None
    assert unknown.schedule_json == '{"6": 6}'  # направления вне файла остаются ручными


def test_delivery_schedule_upgrade_from_v3_runs_once(db):
    from wms import _seed_mvb_default_schedules
    from wms.models import AppSetting

    dest = MvbDestination(marketplace="ozon", city="Колпино РФЦ", schedule_json='{"2": 1, "3": 1}')
    db.session.add_all([dest, AppSetting(key="mvb_default_delivery_schedules_v3", value="1")])
    db.session.commit()
    _seed_mvb_default_schedules()
    assert dest.schedule_json == '{"0": 6, "1": 6, "2": 1, "3": 1}'
    dest.schedule_json = '{"1": 5}'
    db.session.commit()
    _seed_mvb_default_schedules()
    assert dest.schedule_json == '{"1": 5}'


@pytest.mark.parametrize(("marketplace", "destination", "expected"), [
    ("ozon", "Ватутинки РФЦ", {0: 3, 1: 5, 2: 5, 3: 0, 4: 0, 5: 2}),
    ("ozon", "Казань РФЦ", {0: 3, 1: 5, 2: 0, 3: 0}),
    ("ozon", "Самара РФЦ", {0: 3, 1: 5, 2: 0, 3: 0}),
    ("ozon", "СПБ Софийская", {0: 6, 1: 6, 2: 1, 3: 1}),
    ("ozon", "Колпино РФЦ", {0: 6, 1: 6, 2: 1, 3: 1}),
    ("ozon", "Порошкино РФЦ", {0: 6, 1: 6, 2: 1, 3: 1}),
    ("wb", "Софьино СЦ", {0: 3, 1: 5, 2: 5, 3: 0, 4: 0, 5: 2}),
    ("wb", "Адыгея СЦ", {0: 1, 2: 3, 4: 5}),
    ("wb", "Красный Бор", {0: 6, 1: 6, 2: 1, 3: 1}),
    ("ozon", "Краснодар 2 РФЦ", {0: 1, 2: 3, 4: 5}),
    ("ozon", "Екатеринбург РФЦ Новый", {0: 1, 1: 1, 2: 1, 3: 4, 4: 4, 5: 4}),
    ("ozon", "Воронеж 2 РФЦ", {0: 2, 1: 4, 3: 6, 4: 6, 5: 1}),
    ("ozon", "Нижний Новгород 2 РФЦ", {0: 4, 1: 4, 2: 0, 3: 0}),
    ("ozon", "Уфа РФЦ", {0: 3, 1: 3, 2: 3, 3: 3, 4: 3}),
    ("wb", "Обухово СЦ", {0: 3, 1: 5, 2: 5, 3: 0, 4: 0, 5: 2}),
    ("wb", "СЦ Владимир", {0: 4, 1: 4, 2: 0, 3: 0}),
    ("wb", "Казань Столбище", {0: 3, 1: 5, 2: 0, 3: 0}),
    ("wb", "Крыловская СЦ", {0: 2, 1: 3, 2: 4}),
    ("wb", "Невинномысск FBO/FBS", {0: 1, 1: 2, 2: 3, 3: 4, 4: 5, 5: 6}),
    ("wb", "ЕКБ Перспективный", {0: 1, 1: 1, 2: 1, 3: 4, 4: 4, 5: 4}),
    ("wb", "СПБ Шушары", {0: 6, 1: 6, 2: 1, 3: 1}),
    ("yandex", "Софино", {0: 4, 1: 4}),
    ("lamoda", "Софино Быково", {0: 4, 1: 4}),
])
def test_delivery_schedule_matches_reference_images(marketplace, destination, expected):
    from wms import _mvb_preset_schedule

    assert _mvb_preset_schedule(marketplace, destination) == expected


def test_client_legal_entities_under_one_login(db, client):
    """Несколько юрлиц под одним входом: новое юрлицо из кабинета ждет
    подтверждения оператора, после — клиент выбирает его в заявке и видит
    заявки всех своих юрлиц. Повторная регистрация на тот же телефон —
    с подсказкой добавить юрлицо в кабинете."""
    main = _mvb_client("ИП Иванов")
    me = _user("ivanov", "mvb_client", main)
    other = _mvb_client("ООО Чужое")
    other.phone = "+79995554433"
    _user("stranger", "mvb_client", other)
    db.session.commit()

    _login(client, me)
    client.post("/mvb/my-companies", data={"name": "ООО Иванов-Трейд", "inn": "0901234567"})
    extra = MvbClient.query.filter_by(name="ООО Иванов-Трейд").one()
    assert extra.approval == "pending" and extra.account_user_id == me.id and extra.phone == main.phone
    html = client.get("/mvb/my-companies").get_data(as_text=True)
    assert "ООО Иванов-Трейд" in html and "на проверке" in html
    # пока не подтверждено — выбора нет, на него заявку не оформить
    assert 'name="client_id"' not in client.get("/mvb/orders/new").get_data(as_text=True)
    _create_order(client, client_id=str(extra.id))
    assert MvbOrder.query.one().client_id == main.id

    _login(client, _user("op1", "mvb_admin"))
    assert "доп. юрлицо клиента" in client.get("/mvb/admin/clients").get_data(as_text=True)
    client.post(f"/mvb/registrations/{extra.id}/approve")
    assert db.session.get(MvbClient, extra.id).approval == "approved"

    _login(client, me)
    html = client.get("/mvb/orders/new").get_data(as_text=True)
    assert 'name="client_id"' in html and "ООО Иванов-Трейд" in html and "ООО Чужое" not in html
    _create_order(client, client_id=str(extra.id))
    assert MvbOrder.query.order_by(MvbOrder.id.desc()).first().client_id == extra.id
    # чужое юрлицо выбрать нельзя
    _create_order(client, client_id=str(other.id))
    assert MvbOrder.query.filter_by(client_id=other.id).count() == 0
    assert MvbOrder.query.count() == 2
    # видит заявки обоих своих юрлиц
    orders_html = client.get("/mvb/orders").get_data(as_text=True)
    for o in MvbOrder.query.all():
        assert o.number in orders_html

    # повторная регистрация с тем же телефоном (8 вместо +7) — отказ с подсказкой
    g.pop("_login_user", None)
    client.post("/mvb/logout")
    resp = client.post("/mvb/register", data={
        "name": "ООО Новое", "address": "Черкесск", "phone": "8 (999) 000-00-00",
        "username": "ivanov2", "password": "secret12",
    })
    assert "Мои юрлица" in resp.get_data(as_text=True)
    assert User.query.filter_by(username="ivanov2").first() is None


def test_change_and_recover_password(db, client):
    """Смена своего пароля и восстановление через оператора."""
    c = _mvb_client("ИП Пароль")
    c.phone = "+7 928 555-66-77"
    db.session.commit()
    me = _user("pwuser", "mvb_client", c)
    _login(client, me)
    assert client.get("/mvb/password").status_code == 200
    client.post("/mvb/password", data={"current_password": "wrong", "new_password": "newpass1", "new_password2": "newpass1"})
    assert db.session.get(User, me.id).check_password("password123")
    client.post("/mvb/password", data={"current_password": "password123", "new_password": "newpass1", "new_password2": "newpass2"})
    assert db.session.get(User, me.id).check_password("password123")
    client.post("/mvb/password", data={"current_password": "password123", "new_password": "newpass1", "new_password2": "newpass1"})
    assert db.session.get(User, me.id).check_password("newpass1")
    assert client.get("/mvb/orders").status_code == 200  # текущий вход не сброшен

    # восстановление: по телефону (8 вместо +7), без входа
    g.pop("_login_user", None)
    client.post("/mvb/logout")
    login_page = client.get("/mvb/login").get_data(as_text=True)
    assert "Забыли пароль?" in login_page
    resp = client.post("/mvb/forgot", data={"login": "8 (928) 555-66-77"}, follow_redirects=True)
    assert "Запрос отправлен" in resp.get_data(as_text=True)
    assert db.session.get(User, me.id).password_reset_requested_at is not None
    # неизвестный логин — тот же ответ
    resp = client.post("/mvb/forgot", data={"login": "nobody"}, follow_redirects=True)
    assert "Запрос отправлен" in resp.get_data(as_text=True)

    op = _user("op_pw", "mvb_admin")
    _login(client, op)
    with client.session_transaction() as sess:
        sess.pop("session_version", None)  # версия сессии осталась от прошлого пользователя
    page = client.get("/mvb/admin/users").get_data(as_text=True)
    assert "Просят восстановить пароль" in page and "pwuser" in page
    assert client.get("/mvb/badges").get_json()["pwreset"] == 1
    client.post(f"/mvb/admin/users/{me.id}/password", data={"password": "fresh12"})
    user = db.session.get(User, me.id)
    assert user.check_password("fresh12") and user.password_reset_requested_at is None
    assert "Задать</button>" not in client.get("/mvb/admin/users").get_data(as_text=True)
