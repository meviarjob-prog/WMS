"""Перемещения на склады МП, еще не принятые там (/integrations/1c/api/movements-in-transit):
этап «waiting» (собрано, товар у нас) и «in_transit» («В пути»: транспорт забрал), принятые и
перемещения между нашими складами не входят; состав — по коробам документа."""

from datetime import datetime, timedelta

from wms.extensions import db
from wms.models import AppSetting, Box, BoxItem, MovementDocument, MovementLine, Nomenclature, Warehouse

TOKEN = "test-1c-token"


def _doc(sender, receiver, items, number, shipped=False, received=False, days_ago=0):
    doc = MovementDocument(number=number, from_warehouse_id=sender.id, to_warehouse_id=receiver.id,
                           status="completed", completed_at=datetime.utcnow() - timedelta(days=days_ago),
                           marketplace_request_number=f"REQ-{number}")
    db.session.add(doc)
    db.session.commit()
    for i, (item, qty) in enumerate(items):
        box = Box(box_number=f"BOX-{number}-{i}", warehouse_id=receiver.id, status="open")
        db.session.add(box)
        db.session.commit()
        db.session.add(BoxItem(box_id=box.id, nomenclature_id=item.id, qty=qty))
        db.session.add(MovementLine(document_id=doc.id, box_id=box.id, from_warehouse_id=sender.id))
    if shipped:
        doc.shipped_at = datetime.utcnow()
    if received:
        doc.received_at = datetime.utcnow()
    db.session.commit()
    return doc


def test_in_transit_requires_token(db, client):
    assert client.get("/integrations/1c/api/movements-in-transit").status_code == 401


def test_in_transit_stages(db, client):
    db.session.add(AppSetting(key="api_1c_token", value=TOKEN))
    main = Warehouse(code="WH-TR-A", name="Основной")
    road = Warehouse(code="WH-TR-B", name="Склад №2 (Шоссейная 167)")
    wb = Warehouse(code="WH-TR-C", name="ВБ: Казань", marketplace="wb", marketplace_city="Казань")
    oz = Warehouse(code="WH-TR-D", name="ОЗОН: Тула", marketplace="ozon", marketplace_city="Тула")
    a = Nomenclature(sku="SKU-TR1", barcode="2000000000028", name="Свитер 44-48", unit="шт")
    b = Nomenclature(sku="SKU-TR2", barcode="2000000000035", barcode2="4600000000015", name="Свитер 50-54", unit="шт")
    db.session.add_all([main, road, wb, oz, a, b])
    db.session.commit()
    _doc(main, wb, [(a, 10), (a, 5), (b, 2)], "PER-T1", shipped=True)
    _doc(road, oz, [(b, 7)], "PER-T2")
    _doc(road, wb, [(a, 100)], "PER-T3", shipped=True, received=True)  # принято на МП
    _doc(main, road, [(a, 50)], "PER-T4", shipped=True)  # между нашими складами
    _doc(main, wb, [(a, 30)], "PER-T5", shipped=True, days_ago=200)  # старый

    resp = client.get("/integrations/1c/api/movements-in-transit", headers={"X-1C-Token": TOKEN})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] and data["days"] == 120
    docs = {d["number"]: d for d in data["documents"]}
    assert set(docs) == {"PER-T1", "PER-T2"}
    t1, t2 = docs["PER-T1"], docs["PER-T2"]
    assert (t1["stage"], t1["status"], t1["marketplace"], t1["from_warehouse"]) == ("in_transit", "В пути", "wb", "Основной")
    assert t1["request_number"] == "REQ-PER-T1" and t1["shipped_at"]
    assert {(x["barcode"], x["qty"]) for x in t1["lines"]} == {("2000000000028", 15.0), ("2000000000035", 2.0)}
    assert (t2["stage"], t2["marketplace"], t2["from_warehouse"]) == ("waiting", "ozon", "Склад №2 (Шоссейная 167)")
    assert t2["lines"] == [{"barcode": "2000000000035", "barcode2": "4600000000015", "sku": "SKU-TR2",
                            "name": "Свитер 50-54", "qty": 7.0}]

    resp = client.get("/integrations/1c/api/movements-in-transit?days=365", headers={"X-1C-Token": TOKEN})
    assert "PER-T5" in {d["number"] for d in resp.get_json()["documents"]}
