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


def test_receipt_that_changed_boxes_is_blocked(world, client):
    doc, _, (a, b, _), _ = world
    from wms.blueprints.movement import _accept_with_identified_surplus, _expected_qty_by_nomenclature

    _accept_with_identified_surplus(doc, _expected_qty_by_nomenclature(doc), {a.id: 16, b.id: 4})
    [row] = client.get(f"{URL}/acceptances", headers=HEAD).get_json()["documents"]
    assert "меняла короба" in row["blocked"]
    assert _save(client, [(a, 15), (b, 4)], seen=20).status_code == 409
