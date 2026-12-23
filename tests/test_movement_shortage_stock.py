from wms.extensions import db
from wms.models import (
    Box, BoxItem, MovementDocument, MovementLine, MovementReceiptDiscrepancy,
    Nomenclature, UnplacedStock, Warehouse,
)


def test_shortage_stock_page_shows_box_item_discrepancy_and_net_total(db, client_logged_in):
    sender = Warehouse(code="WH-SS-S", name="Отправитель")
    destination = Warehouse(code="WH-SS-D", name="Получатель")
    shortage_wh = Warehouse.query.filter_by(code="SHORTAGES").first()
    item = Nomenclature(sku="SS-1", barcode="4600000001", name="Товар для недовоза", unit="шт")
    db.session.add_all([sender, destination, item])
    db.session.commit()

    box = Box(box_number="BOX-SS-1", warehouse_id=sender.id, status="stored")
    db.session.add(box)
    db.session.commit()
    db.session.add(BoxItem(box_id=box.id, nomenclature_id=item.id, qty=10))
    doc = MovementDocument(
        number="PER-SS-1", from_warehouse_id=sender.id, to_warehouse_id=destination.id,
        status="completed",
    )
    db.session.add(doc)
    db.session.commit()
    db.session.add(MovementLine(document_id=doc.id, box_id=box.id, from_warehouse_id=sender.id))
    db.session.add(MovementReceiptDiscrepancy(
        document_id=doc.id, nomenclature_id=item.id, expected_qty=10, received_qty=7,
    ))
    db.session.add(UnplacedStock(
        warehouse_id=shortage_wh.id, nomenclature_id=item.id, qty=3,
    ))
    db.session.commit()

    response = client_logged_in.get("/movement/shortages")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "BOX-SS-1" not in html
    assert "Товар для недовоза" in html
    assert "4600000001" in html
    assert "Недовоз" in html
    assert "Допринято" in html
    assert ">3<" in html
