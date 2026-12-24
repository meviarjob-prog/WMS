"""Чтение для ИИ-логиста (Woronka): перемещение по коробам, где лежит товар, инвентаризации.
Токен обмена с 1С — только заголовком; методы ничего не меняют."""

from datetime import datetime, timedelta

import pytest

from wms.extensions import db
from wms.models import (
    AppSetting, Box, BoxItem, InventoryDocument, InventoryLine, InventoryScannedBox, MovementDocument, MovementLine,
    MovementReceiptDiscrepancy, Nomenclature, UnplacedStock, Warehouse,
)

URL = "/integrations/1c/api"
HEAD = {"X-1C-Token": "test-1c-token"}


@pytest.fixture
def stock(db):
    db.session.add(AppSetting(key="api_1c_token", value=HEAD["X-1C-Token"]))
    main = Warehouse(code="WH-LR-A", name="Основной")
    wb = Warehouse(code="WH-LR-B", name="ВБ: Казань", marketplace="wb", marketplace_city="Казань")
    a = Nomenclature(sku="SKU-LR1", barcode="2000000000110", barcode2="4600000000110", name="Свитер", unit="шт")
    b = Nomenclature(sku="SKU-LR2", barcode="2000000000127", name="Шарф", unit="шт")
    db.session.add_all([main, wb, a, b])
    db.session.commit()
    one, two = (Box(box_number=f"BOX-90000{i}", warehouse_id=wb.id, status="open") for i in (1, 2))
    home = Box(box_number="BOX-900003", warehouse_id=main.id, status="open")
    doc = MovementDocument(number="PER-LR1", from_warehouse_id=main.id, to_warehouse_id=wb.id, status="completed",
                           completed_at=datetime.utcnow(), marketplace_request_number="42500001")
    db.session.add_all([one, two, home, doc])
    db.session.commit()
    db.session.add_all([
        BoxItem(box_id=one.id, nomenclature_id=a.id, qty=10), BoxItem(box_id=two.id, nomenclature_id=a.id, qty=5),
        BoxItem(box_id=two.id, nomenclature_id=b.id, qty=2), BoxItem(box_id=home.id, nomenclature_id=a.id, qty=7),
        MovementLine(document_id=doc.id, box_id=one.id), MovementLine(document_id=doc.id, box_id=two.id, not_delivered=True),
        MovementReceiptDiscrepancy(document_id=doc.id, nomenclature_id=b.id, expected_qty=2, received_qty=0),
        UnplacedStock(warehouse_id=main.id, nomenclature_id=a.id, qty=3),
    ])
    inv = InventoryDocument(number="INV-LR1", warehouse_id=main.id, status="completed", completed_at=datetime.utcnow())
    old = InventoryDocument(number="INV-LR2", warehouse_id=main.id, status="completed",
                            completed_at=datetime.utcnow() - timedelta(days=100))
    db.session.add_all([inv, old])
    db.session.commit()
    db.session.add_all([InventoryLine(document_id=inv.id, nomenclature_id=a.id, qty=7),
                        InventoryScannedBox(document_id=inv.id, box_id=home.id)])
    db.session.commit()


@pytest.mark.parametrize("path", ["movements?q=PER-LR1", "boxes?number=BOX-900001", "inventories"])
def test_token_only_in_header(stock, client, path):
    assert client.get(f"{URL}/{path}").status_code == 401
    assert client.get(f"{URL}/{path}", headers={"X-1C-Token": "wrong"}).status_code == 401
    glue = "&" if "?" in path else "?"
    assert client.get(f"{URL}/{path}{glue}token={HEAD['X-1C-Token']}").status_code == 401
    assert client.get(f"{URL}/{path}", headers=HEAD).status_code == 200


@pytest.mark.parametrize("path", ["movements?q=PER-LR1", "boxes?number=BOX-900001", "inventories"])
def test_closed_while_token_not_created(db, client, path):
    assert client.get(f"{URL}/{path}", headers={"X-1C-Token": ""}).status_code == 401


@pytest.mark.parametrize("q", ["per-lr1", "42500001"])
def test_movement_by_boxes(stock, client, q):
    [doc] = client.get(f"{URL}/movements?q={q}", headers=HEAD).get_json()["movements"]
    assert (doc["number"], doc["request_number"], doc["to_warehouse"]) == ("PER-LR1", "42500001", "ВБ: Казань")
    boxes = {b["number"]: b for b in doc["boxes"]}
    assert not boxes["BOX-900001"]["not_delivered"] and boxes["BOX-900002"]["not_delivered"]
    assert {(i["barcode"], i["qty"]) for i in boxes["BOX-900002"]["items"]} == {("2000000000110", 5), ("2000000000127", 2)}
    assert doc["discrepancies"] == [{"barcode": "2000000000127", "name": "Шарф", "sent": 2, "received": 0}]


def test_movement_needs_exact_number(stock, client):
    assert client.get(f"{URL}/movements", headers=HEAD).status_code == 400
    assert client.get(f"{URL}/movements?q=4250", headers=HEAD).get_json()["movements"] == []


def test_where_is_the_item(stock, client):
    data = client.get(f"{URL}/boxes?barcode=4600000000110", headers=HEAD).get_json()
    assert data["total"] == 3 and data["unplaced"] == [{"warehouse": "Основной", "qty": 3}]
    places = {b["number"]: (b["warehouse"], b["movements"]) for b in data["boxes"]}
    assert places["BOX-900003"] == ("Основной", []) and places["BOX-900001"] == ("ВБ: Казань", ["PER-LR1"])
    [box] = client.get(f"{URL}/boxes?number=900003", headers=HEAD).get_json()["boxes"]
    assert box["number"] == "BOX-900003" and box["items"][0]["qty"] == 7
    assert client.get(f"{URL}/boxes?barcode=000", headers=HEAD).get_json()["found"] is False
    assert client.get(f"{URL}/boxes", headers=HEAD).status_code == 400


def test_inventories(stock, client):
    rows = client.get(f"{URL}/inventories", headers=HEAD).get_json()["inventories"]
    assert [r["number"] for r in rows] == ["INV-LR1"] and "lines" not in rows[0] and rows[0]["qty"] == 7
    [doc] = client.get(f"{URL}/inventories?number=INV-LR1", headers=HEAD).get_json()["inventories"]
    assert doc["lines"][0]["barcode"] == "2000000000110" and doc["boxes"] == ["BOX-900003"]
    assert {r["number"] for r in client.get(f"{URL}/inventories?days=365", headers=HEAD).get_json()["inventories"]} == {
        "INV-LR1", "INV-LR2"}
