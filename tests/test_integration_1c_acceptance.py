"""Приемка МП из Воронки: чтение, запись, исправление и отмена по токену обмена с 1С."""

import pytest

from wms.extensions import db
from wms.models import AppSetting, MovementDocument, MovementReceiptDiscrepancy, UnplacedStock, Warehouse
from tests.test_movement_receive_review import _make_doc, _nomenclature

URL = "/integrations/1c/api"
HEAD = {"X-1C-Token": "test-1c-token"}


@pytest.fixture
def world(db):
    db.session.add(AppSetting(key="api_1c_token", value=HEAD["X-1C-Token"]))
    main = Warehouse(code="WH-AC-A", name="Основной")
    wb = Warehouse(code="WH-AC-B", name="ВБ: Казань", marketplace="wb")
    db.session.add_all([main, wb])
    db.session.commit()
    a, b, c = _nomenclature("71", "Шапка"), _nomenclature("72", "Шарф"), _nomenclature("73", "Берет")
    doc, boxes = _make_doc("PER-900100", "42500100", main, wb, [[(a, 10)], [(a, 5), (b, 4)]])
    db.session.add(UnplacedStock(warehouse_id=main.id, nomenclature_id=b.id, qty=1))
    db.session.commit()
    return doc, boxes, (a, b, c), main


def _save(client, rows, seen=None, **extra):
    return client.post(f"{URL}/acceptance", headers=HEAD, json={
        "number": "PER-900100", "request_number": "42500100", "seen": seen,
        "lines": [{"barcode": n.barcode, "qty": q} for n, q in rows], **extra})


def _lines(resp):
    return {x["name"]: (x["sent"], x["received"]) for x in resp.get_json()["document"]["lines"]}


def _stock(wh, n):
    return UnplacedStock.available(wh.id, n.id)


def test_token_only_in_header(world, client):
    for method, path in (("get", "acceptances"), ("post", "acceptance"), ("post", "acceptance/cancel")):
        assert getattr(client, method)(f"{URL}/{path}").status_code == 401
        assert getattr(client, method)(f"{URL}/{path}?token={HEAD['X-1C-Token']}").status_code == 401


def test_read_save_fix_cancel(world, client):
    doc, boxes, (a, b, c), main = world
    [row] = client.get(f"{URL}/acceptances", headers=HEAD).get_json()["documents"]
    assert (row["number"], row["received_at"], row["blocked"]) == ("PER-900100", None, "")
    # недовоз 2, излишек 3 (на остатке отправителя только 1) и чужой товар 1
    resp = _save(client, [(a, 13), (b, 7), (c, 1)])
    assert resp.status_code == 200 and _lines(resp) == {"Шапка": (15, 13), "Шарф": (4, 7), "Берет": (0, 1)}
    assert _stock(main, b) == 0
    shortages = Warehouse.query.filter_by(code="SHORTAGES").first()
    assert [_stock(shortages, n) for n in (a, b, c)] == [2, -3, -1]
    # короба целы, отгрузка в 1С не переписывается
    db.session.refresh(doc)
    assert doc.composition_changed_at is None and sum(i.qty for box in boxes for i in box.items) == 19
    received_at = doc.received_at
    # маркетплейс допринял: приемка заменяется, дата остается
    resp = _save(client, [(a, 15), (b, 4)], seen=21)
    assert resp.status_code == 200 and _lines(resp) == {"Шапка": (15, 15), "Шарф": (4, 4)}
    assert MovementReceiptDiscrepancy.query.count() == 0 and _stock(main, b) == 1
    assert [_stock(shortages, n) for n in (a, b, c)] == [0, 0, 0]
    assert MovementDocument.query.one().received_at == received_at
    resp = client.post(f"{URL}/acceptance/cancel", headers=HEAD, json={"number": "PER-900100", "seen": 19})
    assert resp.status_code == 200 and resp.get_json()["document"]["received_at"] is None
    assert _stock(main, b) == 1


def test_stale_or_wrong_request_not_saved(world, client):
    _, _, (a, b, _), _ = world
    assert _save(client, [(a, 15)], seen=5).status_code == 409
    assert _save(client, [(a, 15)], request_number="1").status_code == 409
    assert _save(client, [(a, 0), (b, 0)]).status_code == 409
    assert _save(client, [(a, -1)]).status_code == 400
    bad = client.post(f"{URL}/acceptance", headers=HEAD, json={
        "number": "PER-900100", "request_number": "42500100", "seen": None, "lines": [{"barcode": "nope", "qty": 1}]})
    assert bad.status_code == 422 and "nope" in bad.get_json()["error"]
    assert MovementDocument.query.one().received_at is None


def test_not_shipped_is_marked_shipped(world, client):
    doc, _, (a, b, _), _ = world
    doc.shipped_at = None
    db.session.commit()
    assert _save(client, [(a, 15), (b, 4)]).status_code == 200
    assert MovementDocument.query.one().shipped_at is not None


def test_receipt_made_in_wms(world, client):
    doc, _, (a, b, _), _ = world
    from wms.blueprints.movement import _apply_receive, _expected_qty_by_nomenclature

    expected = _expected_qty_by_nomenclature(doc)
    _apply_receive(doc, expected, expected)
    # отменить чужую приемку нельзя, поправить количество — можно
    resp = client.post(f"{URL}/acceptance/cancel", headers=HEAD, json={"number": "PER-900100", "seen": 19})
    assert resp.status_code == 409
    assert _save(client, [(a, 14), (b, 4)], seen=19).status_code == 200


def test_receipt_with_surplus_in_box_is_corrected_in_place(world, client):
    doc, boxes, (a, b, _), main = world
    from wms.blueprints.movement import _accept_with_identified_surplus, _expected_qty_by_nomenclature

    _accept_with_identified_surplus(doc, _expected_qty_by_nomenclature(doc), {a.id: 16, b.id: 4})
    assert sum(i.qty for box in boxes for i in box.items) == 19  # приемка коробов не меняет
    # до 01.01.2027 излишек дописывался в короб — такие приемки в базе остались
    next(i for box in boxes for i in box.items if i.nomenclature_id == a.id).qty += 1
    doc.receipt_from_act = True
    db.session.commit()
    [row] = client.get(f"{URL}/acceptances", headers=HEAD).get_json()["documents"]
    assert row["blocked"] == ""
    shortages = Warehouse.query.filter_by(code="SHORTAGES").first()
    assert _stock(shortages, a) == -1
    received_at = doc.received_at
    resp = _save(client, [(a, 14), (b, 4)], seen=20)
    assert resp.status_code == 200 and _lines(resp)["Шапка"][1] == 14
    db.session.refresh(doc)
    assert (doc.total_sent_qty(), doc.total_received_qty(), doc.received_at) == (19, 18, received_at)
    assert _stock(shortages, a) == 1 and sum(i.qty for box in boxes for i in box.items) == 20
    # обратно как было — и расхождения, и недовозы прежние
    assert _save(client, [(a, 16), (b, 4)], seen=18).status_code == 200
    assert _stock(shortages, a) == -1 and doc.total_received_qty() == 20
    # снять такую приемку из Воронки нельзя
    resp = client.post(f"{URL}/acceptance/cancel", headers=HEAD, json={"number": "PER-900100", "seen": 20})
    assert resp.status_code == 409


def _legacy(doc, item, box, expected, received):
    """Старая приемка: недовоз списан из короба, признаков и снимков нет."""
    from datetime import datetime

    from wms.blueprints.movement import _adjust_shortage_stock

    next(i for i in box.items if i.nomenclature_id == item.id).qty -= expected - received
    doc.received_at = datetime(2026, 10, 12)
    db.session.add(MovementReceiptDiscrepancy(
        document_id=doc.id, nomenclature_id=item.id, expected_qty=expected, received_qty=received))
    _adjust_shortage_stock(item.id, expected - received)
    db.session.commit()


def test_old_receipt_that_cut_boxes_is_corrected_with_boxes(world, client):
    doc, boxes, (a, b, c), main = world
    _legacy(doc, a, boxes[0], 15, 12)
    shortages = Warehouse.query.filter_by(code="SHORTAGES").first()
    # шапка: 12 → 14, шарф: 4 → 2, берет не отправляли, приняли 1
    resp = _save(client, [(a, 14), (b, 2), (c, 1)], seen=16)
    assert resp.status_code == 200
    db.session.refresh(doc)
    assert (doc.total_sent_qty(), doc.total_received_qty()) == (19, 17)
    assert {n.name: q[1] for n, q in ((n, _lines(resp)[n.name]) for n in (a, b, c))} == {"Шапка": 14, "Шарф": 2, "Берет": 1}
    assert [_stock(shortages, n) for n in (a, b, c)] == [1, 2, -1]
    in_boxes = {}
    for box in boxes:
        for i in box.items:
            in_boxes[i.nomenclature_id] = in_boxes.get(i.nomenclature_id, 0) + i.qty
    assert in_boxes == {a.id: 14, b.id: 2}
    # «Вернуть в работу» после поправки возвращает ровно отправленное
    from wms.blueprints.movement import _expected_qty_by_nomenclature, _forget_receipt

    _forget_receipt(doc)
    db.session.commit()
    assert {k: v for k, v in _expected_qty_by_nomenclature(doc).items() if v} == {a.id: 15, b.id: 4}
    assert [_stock(shortages, n) for n in (a, b, c)] == [0, 0, 0]


def test_old_receipt_with_edited_boxes_is_refused(world, client):
    doc, boxes, (a, b, _), _ = world
    _legacy(doc, a, boxes[0], 15, 12)
    next(i for i in boxes[0].items if i.nomenclature_id == a.id).qty -= 1
    db.session.commit()
    resp = _save(client, [(a, 14), (b, 4)], seen=16)
    assert resp.status_code == 409 and "состав коробов" in resp.get_json()["error"]
    assert MovementReceiptDiscrepancy.query.one().received_qty == 12


def test_receipt_with_returned_box_keeps_box_at_sender(world, client):
    doc, boxes, (a, b, _), main = world
    from wms.blueprints.movement import _receive_from_act

    _receive_from_act(doc, {boxes[0].box_number: {str(a.id): 10}})
    shortages = Warehouse.query.filter_by(code="SHORTAGES").first()
    assert [_stock(shortages, n) for n in (a, b)] == [5, 4]
    resp = _save(client, [(a, 9), (b, 1)], seen=10)
    assert resp.status_code == 200 and {k: v[1] for k, v in _lines(resp).items()} == {"Шапка": 9, "Шарф": 1}
    db.session.refresh(doc)
    db.session.refresh(boxes[1])
    assert boxes[1].warehouse_id == main.id and doc.receipt_returned_boxes == boxes[1].box_number
    assert [_stock(shortages, n) for n in (a, b)] == [6, 3]
    assert (doc.total_sent_qty(), doc.total_received_qty()) == (19, 10)


def test_surplus_after_recount_keeps_stock(world, client):
    """Склад пересчитали целиком после отправки: излишек старой приемки его остаток не меняет."""
    from datetime import datetime, timedelta

    from wms.models import InventoryDocument, Zone

    doc, boxes, (a, b, _), main = world
    _legacy(doc, a, boxes[0], 15, 12)
    doc.shipped_at = datetime.utcnow() - timedelta(days=5)
    zone = Zone(warehouse_id=main.id, code="A")
    db.session.add(zone)
    db.session.flush()
    count = InventoryDocument(number="INV-1", warehouse_id=main.id, status="completed",
                              completed_at=datetime.utcnow(), zone_id=zone.id)
    db.session.add(count)
    db.session.commit()

    def settled():
        return client.get(f"{URL}/acceptances", headers=HEAD).get_json()["documents"][0]["stock_settled"]

    assert settled() is False  # посчитали только один ряд
    count.zone_id = None
    db.session.commit()
    assert settled() is True
    assert _save(client, [(a, 12), (b, 7)], seen=16).status_code == 200
    assert _stock(main, b) == 1  # 3 лишних шарфа с остатка не списаны
    assert _save(client, [(a, 12), (b, 4)], seen=19).status_code == 200
    assert _stock(main, b) == 1
