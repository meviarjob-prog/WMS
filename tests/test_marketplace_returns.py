from datetime import datetime
import base64
import json
import re
from unittest.mock import patch

import pytest

from wms.blueprints.integration_1c import _marketplace_return_movement_payload
from wms.blueprints.marketplace_returns import (
    _RETURNS_CUTOFF_UTC, _ozon_normalized, _upsert_rows, _wb_normalized,
)
from wms.extensions import db
from wms.models import (
    AppSetting,
    MarketplaceReturn,
    MarketplaceReturnAccount,
    MarketplaceReturnMovement,
    MarketplaceReturnSync,
    MovementDocument,
    Nomenclature,
    OzonArticleMapping,
    UnplacedStock,
    User,
    Warehouse,
)
from wms.utils.wb_api import fetch_wb_returns_at_pickup_points
from wms.utils.ozon_api import fetch_returns_at_pickup_points


@pytest.fixture
def client_logged_in(client, db):
    """Раздел возвратов закрыт даже для администраторов: тестируем его от
    имени автоматически созданной технической учетной записи разработчика."""
    developer = User.query.filter_by(role="developer").first()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(developer.id)
        sess["_fresh"] = True
    return client


def _item():
    item = Nomenclature(sku="RET-SKU", barcode="2045928210177", name="Товар возврата", size="S")
    db.session.add(item)
    db.session.commit()
    return item


def _return(item=None):
    record = MarketplaceReturn(
        marketplace="wb",
        external_id="return-1",
        sticker_code="STICKER-1",
        order_number="ORDER-1",
        product_name="Товар возврата",
        product_barcode="2045928210177",
        quantity=1,
        status_name="Готов к выдаче в ПВЗ",
        pickup_point="ПВЗ Москва",
        nomenclature=item,
    )
    db.session.add(record)
    db.session.commit()
    return record


def test_return_warehouses_are_bootstrapped(app):
    with app.app_context():
        names = {
            row.code: row.name
            for row in Warehouse.query.filter(Warehouse.code.like("RETURN_%")).all()
        }
        assert names == {
            "RETURN_PVZ": "Возврат из ПВЗ",
            "RETURN_CHARITY": "Благотворительность",
            "RETURN_DISPOSAL": "Утилизация",
        }


def test_wb_upsert_does_not_duplicate(db):
    _item()
    row = {
        "sku": "2045928210177",
        "nmId": 529427009,
        "orderId": 5662461427,
        "readyToReturnDt": "2026-12-20 09:14:04",
        "expiredDt": "2026-12-28 22:17:14",
        "returnReason": "Цвет",
        "returnStatus": "Готов к выдаче в ПВЗ",
        "stickerId": "STICKER-1",
        "srid": "return-1",
        "subjectName": "Футболки",
        "techSize": "S",
        "dstOfficeAddress": "Москва",
    }
    assert _upsert_rows("wb", [row], _wb_normalized) == (1, 0)
    db.session.commit()
    assert _upsert_rows("wb", [row], _wb_normalized) == (0, 1)
    db.session.commit()
    assert MarketplaceReturn.query.count() == 1
    record = MarketplaceReturn.query.one()
    assert record.sticker_code == "STICKER-1"
    assert record.nomenclature.name == "Товар возврата"


def test_loaded_return_stays_active_when_marketplace_stops_returning_it(db):
    item = _item()
    row = {
        "sku": item.barcode,
        "orderId": 901,
        "readyToReturnDt": "2026-12-20 09:14:04",
        "returnStatus": "Готов к выдаче в ПВЗ",
        "stickerId": "STICKER-KEEP",
        "srid": "keep-1",
        "subjectName": item.name,
        "techSize": item.size,
    }
    _upsert_rows("wb", [row], _wb_normalized)
    db.session.commit()
    _upsert_rows("wb", [], _wb_normalized)
    db.session.commit()
    record = MarketplaceReturn.query.filter_by(external_id="keep-1").one()
    assert record.is_active is True


@patch("wms.utils.wb_api.wb_request")
def test_wb_api_keeps_only_returns_already_at_pickup_point(mock_request):
    mock_request.return_value = {
        "count": 5,
        "report": [
            {"returnStatus": "В пути в ПВЗ", "stickerId": "1"},
            {"returnStatus": "Готов к выдаче в ПВЗ", "stickerId": "2"},
            {"returnStatus": "На хранении в ПВЗ", "stickerId": "3"},
            {"returnStatus": "Ожидает получения", "stickerId": "4"},
            {"returnStatus": "Получен продавцом", "stickerId": "5"},
        ],
    }
    rows = fetch_wb_returns_at_pickup_points("token", "2026-01-01", "2026-12-31")
    assert [row["stickerId"] for row in rows] == ["5"]


@patch("wms.utils.ozon_api.ozon_request")
def test_ozon_api_requests_only_returns_arrived_at_return_place(mock_request):
    mock_request.return_value = {"returns": [{"id": "100"}], "has_next": False}
    rows = fetch_returns_at_pickup_points("client", "key")
    assert rows == [{"id": "100"}]
    payload = mock_request.call_args.args[3]
    assert payload["filter"]["visual_status_name"] == "ReceivedBySeller"
    assert "visual_status_change_moment" in payload["filter"]


def test_ozon_uses_return_label_barcode_for_tsd_scan(app):
    row = {
        "id": "ozon-return-1",
        "order_number": "OZ-100",
        "return_label_barcodes": ["OZON-RETURN-STICKER-1"],
        "product": {"barcode": "4601234567890", "name": "Товар Ozon"},
        "visual_status": {"status_id": "ReceivedBySeller"},
    }

    with app.app_context():
        normalized = _ozon_normalized(row)

    assert normalized["sticker_code"] == "OZON-RETURN-STICKER-1"
    assert normalized["product_barcode"] == "4601234567890"


def test_ozon_normalizes_new_visual_status_shape_and_logistic_barcode(app):
    row = {
        "id": "ozon-received-1",
        "product": {"barcode": "4601234567890", "name": "Товар Ozon"},
        "exemplars": [{"id": "351662991639000"}],
        "visual": {
            "status": {"sys_name": "ReceivedBySeller", "display_name": "Получен"},
            "change_moment": "2026-12-23T10:00:00Z",
        },
        "logistic": {"barcode": "ii19930092355", "return_date": "2026-12-22T10:00:00Z"},
    }

    with app.app_context():
        normalized = _ozon_normalized(row)

    assert normalized["status_code"] == "ReceivedBySeller"
    assert normalized["status_name"] == "Получен"
    assert normalized["sticker_code"] == "ii19930092355"


def test_pickup_and_tsd_decision_do_not_create_unplaced_stock(client_logged_in, db):
    item = _item()
    record = _return(item)

    response = client_logged_in.post(f"/marketplace-returns/{record.id}/pickup", follow_redirects=False)
    assert response.status_code == 302
    db.session.refresh(record)
    assert record.current_warehouse.code == "RETURN_PVZ"
    assert MarketplaceReturnMovement.query.filter_by(return_id=record.id, operation="pickup").count() == 1
    assert UnplacedStock.query.count() == 0


def test_scan_finds_current_return_before_manual_pickup_and_decision_picks_it_up(client_logged_in, db):
    item = _item()
    record = _return(item)

    response = client_logged_in.post("/marketplace-returns/scan", data={"barcode": "STICKER-1"})
    assert response.status_code == 200
    assert f"/marketplace-returns/{record.id}/decision" in response.get_data(as_text=True)

    response = client_logged_in.post(
        f"/marketplace-returns/{record.id}/decision",
        data={"decision": "charity"},
        follow_redirects=False,
    )
    assert response.status_code == 302
    db.session.refresh(record)
    assert record.picked_up_at is not None
    assert record.current_warehouse.code == "RETURN_CHARITY"
    assert MarketplaceReturnMovement.query.filter_by(return_id=record.id, operation="pickup").count() == 1


@pytest.mark.parametrize(
    ("marketplace", "expected_source"),
    [
        ("ozon", "Склад Озон"),
        ("wb", 'Склад WB ООО "ГОРСАН"'),
    ],
)
def test_sticker_return_uses_marketplace_source_warehouse(
    client_logged_in, db, marketplace, expected_source
):
    item = _item()
    record = MarketplaceReturn(
        marketplace=marketplace,
        external_id=f"source-{marketplace}",
        sticker_code=f"STICKER-{marketplace}",
        product_name="Товар возврата",
        product_barcode=item.barcode,
        quantity=1,
        status_name="Готов к выдаче в ПВЗ",
        nomenclature=item,
    )
    db.session.add(record)
    db.session.commit()

    response = client_logged_in.post(
        f"/marketplace-returns/{record.id}/decision",
        data={"decision": "sale"}, follow_redirects=False,
    )
    assert response.status_code == 302
    movement = MarketplaceReturnMovement.query.filter_by(
        return_id=record.id, operation="sale"
    ).one()
    assert movement.from_warehouse.name == expected_source


def test_return_export_falls_back_to_marketplace_product_barcode(db):
    item = Nomenclature(sku="RET-NOBAR", barcode="", name="Товар без ШК в карточке")
    db.session.add(item)
    db.session.commit()
    record = MarketplaceReturn(
        marketplace="ozon", external_id="barcode-fallback", sticker_code="OZ-STICKER",
        product_name="Товар возврата", product_barcode="4600999000111", quantity=1,
        nomenclature=item,
    )
    db.session.add(record)
    db.session.commit()
    movement = MarketplaceReturnMovement(
        marketplace_return=record, operation="sale", to_warehouse=Warehouse(code="RET-BAR", name="Основной"),
        nomenclature=item, quantity=1,
    )
    db.session.add(movement)
    db.session.commit()

    payload = _marketplace_return_movement_payload(movement)
    assert payload["lines"][0]["barcode"] == "4600999000111"


def test_return_export_prefers_local_item_by_name_and_size(db):
    local = Nomenclature(sku="LOCAL-SIZE", barcode="LOCAL-460", name="Куртка MEVIAR", size="XL")
    db.session.add(local)
    db.session.commit()
    record = MarketplaceReturn(
        marketplace="wb", external_id="name-size-match", sticker_code="WB-STICKER",
        product_name="Куртка MEVIAR", size="XL", product_barcode="WB-999", quantity=1,
    )
    db.session.add(record)
    db.session.commit()
    movement = MarketplaceReturnMovement(
        marketplace_return=record, operation="sale",
        to_warehouse=Warehouse(code="RET-SIZE", name="Основной"), quantity=1,
    )
    db.session.add(movement)
    db.session.commit()

    payload = _marketplace_return_movement_payload(movement)
    assert payload["lines"][0]["barcode"] == "LOCAL-460"
    assert payload["lines"][0]["name"] == "Куртка MEVIAR"


def test_return_export_uses_wms_card_by_offer_id_when_marketplace_name_differs(db):
    local = Nomenclature(
        sku="OZON-OFFER-42", barcode="WMS-460", name="Карточка WMS: свитер каштан", size="52-54"
    )
    db.session.add(local)
    db.session.commit()
    record = MarketplaceReturn(
        marketplace="ozon", external_id="offer-match", sticker_code="OZ-STICKER-42",
        product_name="Свитер женский оверсайз MEVIAR Каштан вязаный",
        offer_id="OZON-OFFER-42", product_barcode="OZON-LABEL-42", size="52-54", quantity=1,
    )
    db.session.add(record)
    db.session.commit()
    movement = MarketplaceReturnMovement(
        marketplace_return=record, operation="sale",
        to_warehouse=Warehouse(code="RET-OFFER", name="Основной"), quantity=1,
    )
    db.session.add(movement)
    db.session.commit()

    payload = _marketplace_return_movement_payload(movement)
    assert payload["lines"][0] == {"barcode": "WMS-460", "name": "Карточка WMS: свитер каштан", "qty": 1}


def test_return_export_uses_loaded_ozon_article_catalog(db):
    local = Nomenclature(sku="WMS-77", barcode="460-CARD", name="Наша карточка Ozon", size="L")
    db.session.add(local)
    db.session.add(OzonArticleMapping(barcode="460-CARD", article="OZ-ARTICLE-77"))
    db.session.commit()
    record = MarketplaceReturn(
        marketplace="ozon", external_id="catalog-match", sticker_code="OZ-STICKER-CATALOG",
        product_name="Название из отчета Ozon", offer_id="OZ-ARTICLE-77",
        product_barcode="OZ-STICKER-BARCODE", size="L", quantity=1,
    )
    db.session.add(record)
    db.session.commit()
    movement = MarketplaceReturnMovement(
        marketplace_return=record, operation="sale",
        to_warehouse=Warehouse(code="RET-CATALOG", name="Основной"), quantity=1,
    )
    db.session.add(movement)
    db.session.commit()

    payload = _marketplace_return_movement_payload(movement)
    assert payload["lines"][0]["barcode"] == "460-CARD"
    assert payload["lines"][0]["name"] == "Наша карточка Ozon"


def test_index_shows_picked_up_return_in_main_list(client_logged_in, db):
    item = _item()
    record = _return(item)
    record.pickup_point = "ЧЕРКЕССК_88 · Россия, Карачаево-Черкесская Республика, Черкесск, улица Лаара, 40"
    db.session.commit()
    client_logged_in.post(f"/marketplace-returns/{record.id}/pickup")
    response = client_logged_in.get("/marketplace-returns/")
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert "Остатки на складе «Возврат из ПВЗ»" not in page
    assert "STICKER-1" in page
    assert "Черкесск, улица Лаара, 40" in page
    assert "ЧЕРКЕССК_88" not in page
    assert "Карачаево-Черкесская Республика" not in page
    assert "<th>Срок</th>" not in page and "<th>Статус WMS</th>" not in page
    assert ">Проверить</a>" not in page

    response = client_logged_in.post("/marketplace-returns/scan", data={"barcode": "STICKER-1"})
    assert response.status_code == 200
    scan_page = response.get_data(as_text=True)
    assert "STICKER-1" in scan_page
    for label in ("Штрихкод товара", "Размер", "Заказ", "Количество"):
        assert f">{label}</dt>" not in scan_page
    assert 'class="badge bg-secondary">Wildberries</span>' not in scan_page

    response = client_logged_in.post(
        f"/marketplace-returns/{record.id}/decision",
        data={"decision": "charity", "comment": "Упаковка повреждена"},
        follow_redirects=False,
    )
    assert response.status_code == 302
    db.session.refresh(record)
    assert record.decision == "charity"
    assert record.current_warehouse.code == "RETURN_CHARITY"
    assert record.is_active is False
    assert MarketplaceReturnMovement.query.filter_by(return_id=record.id).count() == 2
    assert UnplacedStock.query.count() == 0


def test_index_hides_returns_not_picked_up_from_pvz(client_logged_in, db):
    item = _item()
    record = _return(item)

    response = client_logged_in.get("/marketplace-returns/")
    assert response.status_code == 200
    assert "STICKER-1" not in response.get_data(as_text=True)
    client_logged_in.post(f"/marketplace-returns/{record.id}/pickup")
    response = client_logged_in.get("/marketplace-returns/")
    assert "STICKER-1" in response.get_data(as_text=True)


def test_extra_cabinet_sync_keeps_returns_separate_and_filters_by_pvz(client_logged_in, db):
    source = Warehouse(code="OZ-EXTRA", name="Склад второго кабинета", fulfillment_1c_name="Ozon второй")
    db.session.add(source)
    db.session.flush()
    accounts = [
        MarketplaceReturnAccount(
            marketplace="ozon", name=f"Кабинет {i}", seller_id=str(i),
            api_key=f"test-key-{i}", source_warehouse_id=source.id,
        )
        for i in (101, 102)
    ]
    db.session.add_all(accounts)
    db.session.commit()
    addresses = {101: "Черкесск, улица Лаара, 40", 102: "Щёлково, улица Центральная, 5"}

    def api(client_id, api_key, **_):
        i = int(client_id)
        assert api_key == f"test-key-{i}"
        return [{
            "id": "same-external-id", "logistic": {"barcode": f"ii-{i}"},
            "product": {"sku": 99, "name": f"Товар кабинета {i}"},
            "visual": {"status": {"sys_name": "ReceivedBySeller"}, "change_moment": "2026-12-26T10:00:00Z"},
            "place": {"name": f"Пункт {i}", "address": addresses[i]},
        }]

    with patch("wms.blueprints.marketplace_returns.fetch_returns_at_pickup_points", side_effect=api) as fetch:
        for account in (*accounts, accounts[0]):
            assert client_logged_in.post(
                "/marketplace-returns/sync", data={"account_id": account.id}
            ).status_code == 302
        assert fetch.call_count == 3
    records = {ret.account_id: ret for ret in MarketplaceReturn.query.all()}
    assert len(records) == 2
    assert MarketplaceReturnSync.query.filter_by(account_id=accounts[0].id).count() == 2
    page = client_logged_in.get(
        "/marketplace-returns/", query_string={"address": addresses[101]},
    ).get_data(as_text=True)
    assert f'value="{addresses[101]}" selected' in page
    assert ">ii-101<" in page and ">ii-102<" not in page
    assert "test-key-" not in page

    ret = records[accounts[0].id]
    assert client_logged_in.post(
        f"/marketplace-returns/{ret.id}/decision", data={"decision": "foreign"},
    ).status_code == 302
    document = MovementDocument.query.one()
    assert document.from_warehouse_id == source.id
    assert document.to_warehouse.name == "Чужой"


def test_admin_can_add_accounts_without_echoing_api_keys(client_logged_in, db):
    url = "/marketplace-returns/accounts"
    admin = User.query.filter_by(is_admin=True).first()
    with client_logged_in.session_transaction() as session:
        session["_user_id"] = str(admin.id)
    assert client_logged_in.get(url).status_code == 200
    with client_logged_in.session_transaction() as session:
        csrf = session["marketplace_return_accounts_token"]
    token_payload = base64.urlsafe_b64encode(json.dumps({
        "sid": "test-seller", "s": 1 << 2, "exp": 2147483647,
    }).encode()).decode().rstrip("=")
    forms = [
        {"marketplace": "wb", "name": "Второй WB", "api_key": f"header.{token_payload}.signature"},
        {"marketplace": "ozon", "name": "Второй Ozon", "api_key": "test-ozon-key", "client_id": "567"},
    ]
    for form in forms:
        assert client_logged_in.post(url, data={**form, "token": csrf, "enabled": "1"}).status_code == 302
    page = client_logged_in.get(url).get_data(as_text=True)
    for form in forms:
        assert form["name"] in page
        assert form["api_key"] not in page
    assert MarketplaceReturnAccount.query.count() == 2
    duplicate = client_logged_in.post(
        url, data={**forms[0], "token": csrf, "enabled": "1"}, follow_redirects=True
    )
    assert "Кабинет этого продавца уже добавлен" in duplicate.get_data(as_text=True)
    assert MarketplaceReturnAccount.query.count() == 2


def test_pickup_rejects_return_no_longer_at_pickup_point(client_logged_in, db):
    record = _return(_item())
    record.is_active = False
    db.session.commit()

    response = client_logged_in.post(
        f"/marketplace-returns/{record.id}/pickup", follow_redirects=False
    )

    assert response.status_code == 302
    db.session.refresh(record)
    assert record.picked_up_at is None
    assert MarketplaceReturnMovement.query.filter_by(return_id=record.id).count() == 0


def test_wb_scan_checks_mark_serial_and_rejects_ambiguous_match(client_logged_in, db):
    gtin = "04640580747924"
    mark = f"01{gtin}21SerIaL123"
    wb_return = _return(_item())
    wb_return.picked_up_at = datetime.utcnow()
    wb_return.raw_payload = json.dumps({"kiz": mark})
    db.session.commit()
    url = "/marketplace-returns/scan"

    def scan(value):
        return client_logged_in.post(url, data={"barcode": value}, follow_redirects=True).get_data(as_text=True)

    action = f"/marketplace-returns/{wb_return.id}/decision"
    assert action in scan(f"]d2{mark}\x1d93validate")
    assert action in scan(f"(01){gtin}(21)SerIaL123(93)validate")
    assert action not in scan(f"01{gtin}21serial123")
    db.session.add(MarketplaceReturn(
        marketplace="wb", external_id="another-return-same-mark", sticker_code="OTHER",
        picked_up_at=datetime.utcnow(), raw_payload=wb_return.raw_payload,
    ))
    db.session.commit()
    assert "По коду маркировки найдено несколько возвратов" in scan(mark)


def test_return_movements_are_not_exported_before_document_completion(client_logged_in, db):
    item = _item()
    record = _return(item)
    source = Warehouse.query.filter_by(code="RETURN_PVZ").one()
    target = Warehouse.query.filter_by(code="RETURN_DISPOSAL").one()
    movement = MarketplaceReturnMovement(
        marketplace_return=record,
        operation="disposal",
        from_warehouse=source,
        to_warehouse=target,
        nomenclature=item,
        quantity=1,
        created_at=datetime.utcnow(),
    )
    db.session.add_all([AppSetting(key="api_1c_token", value="secret"), movement])
    db.session.commit()

    response = client_logged_in.get("/integrations/1c/api/export", headers={"X-1C-Token": "secret"})
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["marketplace_return_movements"] == []
    assert payload["movements"] == []
    db.session.refresh(movement)
    assert movement.synced_to_1c_at is None


@pytest.mark.parametrize("marketplace", ["wb", "ozon"])
def test_received_returns_are_grouped_and_exported_only_after_completion(app, client_logged_in, db, marketplace):
    item = _item()
    dates = ("2026-12-24T23:59:59+03:00", "2026-12-25T00:00:00+03:00",
             "2026-12-28T10:00:00+03:00", None)
    if marketplace == "wb":
        rows = [
            {"stickerId": f"MP-{i}", "returnStatus": "Выдано", "completedDt": date,
             "sku": item.barcode, "readyToReturnDt": "2026-12-20"}
            for i, date in enumerate(dates)
        ]
        normalizer = _wb_normalized
    else:
        rows = [
            {"id": f"MP-{i}", "visual_status": "ReceivedBySeller",
             "visual_status_change_moment": date, "product": {"barcode": item.barcode}}
            for i, date in enumerate(dates)
        ]
        normalizer = _ozon_normalized

    assert _upsert_rows(marketplace, rows, normalizer, received_since=_RETURNS_CUTOFF_UTC) == (2, 0)
    db.session.add(AppSetting(key="api_1c_token", value="return-test-token"))
    db.session.commit()
    assert MovementDocument.query.count() == 0
    records = MarketplaceReturn.query.order_by(MarketplaceReturn.id).all()
    assert [record.sticker_code for record in records] == ["MP-1", "MP-2"]
    assert records[0].picked_up_at == _RETURNS_CUTOFF_UTC
    client_logged_in.get("/marketplace-returns/")
    with client_logged_in.session_transaction() as session:
        token = session["marketplace_returns_purge_token"]
    period = {"date_from": "2026-12-25", "date_to": "2026-12-25", "purge_token": token}
    assert client_logged_in.post("/marketplace-returns/purge", data=period).status_code == 302
    assert [record.sticker_code for record in MarketplaceReturn.query.all()] == ["MP-2"]
    assert MarketplaceReturnMovement.query.count() == 1
    assert _upsert_rows(marketplace, rows, normalizer, received_since=_RETURNS_CUTOFF_UTC) == (1, 1)
    db.session.commit()
    reset = app.test_cli_runner().invoke(args=["marketplace_returns", "reset-pvz-stock"])
    assert reset.exit_code == 0, reset.output
    assert MarketplaceReturn.query.filter(MarketplaceReturn.current_warehouse_id.isnot(None)).count() == 0
    assert MarketplaceReturn.query.filter_by(is_active=True).count() == 0
    assert _upsert_rows(marketplace, rows, normalizer, received_since=_RETURNS_CUTOFF_UTC) == (0, 2)
    db.session.commit()
    assert MarketplaceReturnMovement.query.filter_by(operation="pickup").count() == 2
    records = MarketplaceReturn.query.all()

    headers = {"X-1C-Token": "return-test-token"}
    export_url = "/integrations/1c/api/export"
    assert client_logged_in.get(export_url, headers=headers).get_json()["marketplace_return_movements"] == []
    for record in records:
        response = client_logged_in.post(
            f"/marketplace-returns/{record.id}/decision", data={"decision": "charity"}
        )
        assert response.status_code == 302
    document = MovementDocument.query.one()
    assert document.status == "draft"
    assert client_logged_in.get(export_url, headers=headers).get_json()["movements"] == []

    client_logged_in.post(f"/movement/{document.id}/complete")
    payload = client_logged_in.get(export_url, headers=headers).get_json()
    assert payload["marketplace_return_movements"] == []
    exported, = payload["movements"]
    assert exported["id"] == document.id
    assert "Возврат из ПВЗ" in exported["comment"]
    assert [line["barcode"] for line in exported["lines"]] == [item.barcode, item.barcode]
    assert client_logged_in.post("/marketplace-returns/purge", data=period).status_code == 302
    assert MarketplaceReturn.query.count() == 2
    assert document.marketplace_return_movements.count() == 2


def test_sale_decision_credits_only_selected_regular_warehouse(client_logged_in, db):
    item = _item()
    record = _return(item)
    sale_warehouse = Warehouse(code="SALE-WH", name="Основной склад продажи")
    db.session.add(sale_warehouse)
    db.session.commit()
    client_logged_in.post(f"/marketplace-returns/{record.id}/pickup")

    response = client_logged_in.post(
        f"/marketplace-returns/{record.id}/decision",
        data={"decision": "sale", "sale_warehouse_id": str(sale_warehouse.id)},
    )
    assert response.status_code == 302
    assert UnplacedStock.available(sale_warehouse.id, item.id) == 1
    return_warehouse = Warehouse.query.filter_by(code="RETURN_PVZ").one()
    assert UnplacedStock.query.filter_by(warehouse_id=return_warehouse.id).count() == 0


@patch("wms.blueprints.marketplace_returns.get_ozon_credentials", return_value=("client", "key"))
@patch("wms.utils.ozon_api.ozon_request")
def test_ozon_box_lookup_and_decision(mock_request, _credentials, client_logged_in, db):
    item = _item()
    db.session.add(OzonArticleMapping(barcode=item.barcode, article="OZON-BOX-OFFER"))
    box_row = {
        "box_id": 20290502029, "return_id": 1021619, "box_barcode": "",
        "box_state": "Получена", "name": item.name, "barcode": "",
        "offer_id": "OZON-BOX-OFFER", "quantity_for_return": 3,
    }
    mock_request.side_effect = [
        {"returns_summary_report_rows": [{**box_row, "box_id": 700}], "last_id": "next"},
        {"returns_summary_report_rows": [box_row]},
        {"returns_summary_report_rows": []},
    ]
    db.session.add(AppSetting(key="api_1c_token", value="box-test-token"))
    db.session.commit()
    scan_url = "/marketplace-returns/scan"
    result = client_logged_in.post(scan_url, data={"barcode": "BX20290502029"})
    assert result.status_code == 302
    detail = result.headers["Location"]
    html = client_logged_in.get(detail).get_data(as_text=True)
    assert "OZON-BOX-OFFER" in html
    assert "<th>Товар</th>" not in html
    assert mock_request.call_args_list[1].args[3]["last_id"] == "next"
    assert MovementDocument.query.count() == 0
    url = f"{detail}/action"

    def scan_item():
        response = client_logged_in.post(detail, data={"barcode": item.barcode})
        scanned_page = response.get_data(as_text=True)
        assert item.name in scanned_page
        return re.search(r'name="token" value="([^"]+)"', scanned_page).group(1)

    data = {"token": scan_item(), "action": "sale"}
    assert client_logged_in.post(url, data=data).status_code == 302
    assert client_logged_in.post(url, data=data).status_code == 302
    deferred = client_logged_in.get(scan_url).get_data(as_text=True)
    assert "Отложенные короба" in deferred
    assert f'href="{detail}"' in deferred
    assert "Осталось 2 шт." in deferred
    assert "Осталось отсортировать 2 шт." in client_logged_in.get(detail).get_data(as_text=True)
    assert mock_request.call_count == 2
    assert client_logged_in.post(url, data={"token": scan_item(), "action": "finish"}).status_code == 302
    assert MovementDocument.query.count() == 0
    for action in ("foreign", "sale"):
        assert client_logged_in.post(url, data={"token": scan_item(), "action": action}).status_code == 302
    assert MovementDocument.query.count() == 0
    html = client_logged_in.get(detail).get_data(as_text=True)
    token = re.search(r'name="token" value="([^"]+)"', html).group(1)
    finished = client_logged_in.post(url, data={"token": token, "action": "finish"})
    assert finished.headers["Location"] == scan_url
    assert f'href="{detail}"' not in client_logged_in.get(scan_url).get_data(as_text=True)
    docs = {doc.to_warehouse.name: doc for doc in MovementDocument.query.all()}
    sale_doc = docs["Основной склад"]
    assert sale_doc.from_warehouse.name == "Склад Озон"
    assert sale_doc.total_item_qty() == 2
    foreign_doc = docs["Чужой"]
    assert foreign_doc.total_item_qty() == 1
    assert UnplacedStock.available(sale_doc.to_warehouse_id, item.id) == 2

    headers = {"X-1C-Token": "box-test-token"}
    export = "/integrations/1c/api/export"
    assert client_logged_in.get(export, headers=headers).get_json()["movements"] == []
    assert client_logged_in.post(f"/movement/{sale_doc.id}/complete").status_code == 302
    payload = client_logged_in.get(export, headers=headers).get_json()
    assert payload["marketplace_return_movements"] == []
    assert payload["movements"][0]["lines"] == [
        {"barcode": item.barcode, "name": item.name, "qty": 2}
    ]
    assert client_logged_in.post(f"/movement/{foreign_doc.id}/complete").status_code == 302
    movements = client_logged_in.get(export, headers=headers).get_json()["movements"]
    foreign_export = next(movement for movement in movements if movement["id"] == foreign_doc.id)
    assert foreign_export["to_warehouse"] == "Чужой"
    assert foreign_export["lines"] == [{"barcode": item.barcode, "name": item.name, "qty": 1}]


def test_tsd_does_not_offer_or_accept_unidentified_return_mode(client_logged_in, db):
    item = _item()
    record = MarketplaceReturn(
        marketplace="ozon", external_id="unidentified-1", sticker_code="",
        product_name="Товар без стикера", product_barcode=item.barcode,
        quantity=1, status_name="Готов к выдаче в ПВЗ", nomenclature=item,
    )
    db.session.add(record)
    db.session.commit()

    result = client_logged_in.post(
        "/marketplace-returns/scan", data={"barcode": item.barcode}
    ).get_data(as_text=True)
    assert "не найден в актуальном списке" in result
    assert "unidentifiedScanForm" not in result
    assert f"/marketplace-returns/{record.id}/decision" not in result
    assert client_logged_in.post(
        "/marketplace-returns/scan",
        data={"mode": "unidentified", "barcode": item.barcode},
    ).status_code == 400
    assert client_logged_in.post(
        f"/marketplace-returns/{record.id}/decision", data={"decision": "sale", "source_mode": "unidentified"},
    ).status_code == 400
    assert MarketplaceReturnMovement.query.filter_by(return_id=record.id).count() == 0


def test_tsd_scan_field_is_empty_and_decision_form_has_only_buttons(client_logged_in, db):
    record = _return(_item())
    url = "/marketplace-returns/scan"
    responses = (
        client_logged_in.post(url, data={"barcode": record.sticker_code}),
        client_logged_in.get(url, query_string={"barcode": record.sticker_code}),
    )
    for response in responses:
        page = response.get_data(as_text=True)
        assert 'value=' not in re.search(r'<input id="returnScan"[^>]*>', page).group()
        form = re.search(rf'<form[^>]*action="/marketplace-returns/{record.id}/decision"[^>]*>(.*?)</form>',
                         page, re.S).group(1)
        assert set(re.findall(r'name="decision" value="([^"]+)"', form)) == {"sale", "charity", "foreign"}
        assert 'value="charity">БГ</button>' in form and ">Чужой</button>" in form
        assert "btn-lg" not in form and "<textarea" not in form and "<h2" not in form
