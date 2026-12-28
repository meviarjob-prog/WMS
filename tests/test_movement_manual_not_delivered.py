"""Ручная отметка недовезённого короба после восстановления состава."""

from wms.extensions import db
from wms.models import Box, BoxItem, MovementDocument, MovementLine, Nomenclature, Warehouse


def test_admin_marks_completed_line_not_delivered_without_deleting_contents(db, client_logged_in):
    sender = Warehouse(code="WH-ND-S", name="Отправитель")
    dest = Warehouse(code="WH-ND-D", name="WB Коледино", marketplace="wb")
    item = Nomenclature(sku="ND-1", barcode="4600000000015", name="Товар", unit="шт")
    db.session.add_all([sender, dest, item])
    db.session.commit()

    box = Box(box_number="BOX-ND-1", warehouse_id=dest.id, status="open")
    doc = MovementDocument(
        number="PER-ND-1", from_warehouse_id=sender.id, to_warehouse_id=dest.id,
        status="completed",
    )
    db.session.add_all([box, doc])
    db.session.commit()
    db.session.add(BoxItem(box_id=box.id, nomenclature_id=item.id, qty=7))
    line = MovementLine(
        document_id=doc.id, box_id=box.id, from_warehouse_id=sender.id,
    )
    db.session.add(line)
    db.session.commit()

    response = client_logged_in.post(
        f"/movement/{doc.id}/lines/{line.id}/mark-not-delivered",
        data={"not_delivered": "1"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    db.session.refresh(line)
    db.session.refresh(box)
    assert line.not_delivered is True
    assert box.warehouse_id == sender.id
    assert BoxItem.query.filter_by(box_id=box.id).one().qty == 7
    assert "Недовоз" in response.get_data(as_text=True)
