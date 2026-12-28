"""Остатки для внешних отчетов (/integrations/1c/api/stock): по токену обмена
с 1С, только физические склады «Основной» и «Склад №2 (Шоссейная 167)» —
короба + неразмещенный остаток, как в «Номенклатуре»."""

from wms.extensions import db
from wms.models import AppSetting, Box, BoxItem, Nomenclature, UnplacedStock, Warehouse

TOKEN = "test-1c-token"


def test_stock_requires_token(db, client):
    resp = client.get("/integrations/1c/api/stock")
    assert resp.status_code == 401


def test_stock_by_warehouse(db, client):
    db.session.add(AppSetting(key="api_1c_token", value=TOKEN))
    main = Warehouse(code="WH-STK-A", name="Основной")
    road = Warehouse(code="WH-STK-B", name="Склад №2 (Шоссейная 167)")
    city = Warehouse(code="WH-STK-C", name="ОЗОН: Казань")
    item = Nomenclature(sku="SKU-API1", barcode="2000000000028", barcode2="4600000000015", name="Свитер 44-48",
                        size="44-48", unit="шт")
    db.session.add_all([main, road, city, item])
    db.session.commit()
    for wh, qty in ((main, 12), (road, 3), (city, 100)):
        box = Box(box_number=f"BOX-API-{wh.code}", warehouse_id=wh.id, status="open")
        db.session.add(box)
        db.session.commit()
        db.session.add(BoxItem(box_id=box.id, nomenclature_id=item.id, qty=qty))
    db.session.add(UnplacedStock(warehouse_id=main.id, nomenclature_id=item.id, qty=5))
    db.session.commit()

    resp = client.get("/integrations/1c/api/stock", headers={"X-1C-Token": TOKEN})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] and set(data["warehouses"]) == {"Основной", "Склад №2 (Шоссейная 167)"}
    got = {(x["warehouse"], x["barcode"], x["barcode2"]): x["qty"] for x in data["lines"]}
    assert got == {("Основной", "2000000000028", "4600000000015"): 17.0,
                   ("Склад №2 (Шоссейная 167)", "2000000000028", "4600000000015"): 3.0}
