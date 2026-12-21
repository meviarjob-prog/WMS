"""Excel export/import for recovery of empty movement boxes."""

from datetime import datetime
from io import BytesIO

from openpyxl import Workbook

from wms.extensions import db
from wms.models import Box, BoxItem, MovementDocument, MovementLine, Nomenclature, Warehouse


def _xlsx(box_number, barcode, qty):
    wb = Workbook()
    ws = wb.active
    ws.append([
        "Короб", "Перемещение", "Дата перемещения", "Откуда", "Куда",
        "Штрихкод", "Номенклатура", "Количество", "Источник состава",
    ])
    ws.append([box_number, "PER-RECOVERY-1", datetime.utcnow(), "A", "B", barcode, "", qty, "backup"])
    data = BytesIO()
    wb.save(data)
    data.seek(0)
    return data


def test_empty_box_recovery_import_adds_items_without_touching_stock(db, client_logged_in):
    source = Warehouse(code="WH-REC-A", name="Источник")
    destination = Warehouse(code="WH-REC-B", name="Назначение")
    item = Nomenclature(sku="REC-SKU", barcode="999000111", name="Восстанавливаемый товар", unit="шт")
    box = Box(box_number="BOX-RECOVERY-1", warehouse_id=destination.id if destination.id else 1, status="open")
    db.session.add_all([source, destination, item])
    db.session.commit()
    box.warehouse_id = destination.id
    doc = MovementDocument(
        number="PER-RECOVERY-1",
        from_warehouse_id=source.id,
        to_warehouse_id=destination.id,
        status="completed",
        created_at=datetime.utcnow(),
    )
    db.session.add_all([box, doc])
    db.session.commit()
    db.session.add(MovementLine(document_id=doc.id, box_id=box.id, from_warehouse_id=source.id))
    db.session.commit()

    response = client_logged_in.post(
        "/reports/movement-empty-boxes/recover",
        data={"file": (_xlsx(box.box_number, item.barcode, 7), "recovery.xlsx")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Восстановлено коробов: 1" in response.get_data(as_text=True)
    assert BoxItem.query.filter_by(box_id=box.id, nomenclature_id=item.id).one().qty == 7


def test_empty_box_recovery_is_idempotent_for_non_empty_box(db, client_logged_in):
    wh = Warehouse(code="WH-REC-C", name="Склад")
    item = Nomenclature(sku="REC-SKU-2", barcode="999000222", name="Уже в коробе", unit="шт")
    db.session.add_all([wh, item])
    db.session.commit()
    box = Box(box_number="BOX-RECOVERY-2", warehouse_id=wh.id, status="open")
    db.session.add(box)
    db.session.commit()
    db.session.add(BoxItem(box_id=box.id, nomenclature_id=item.id, qty=2))
    db.session.commit()

    response = client_logged_in.post(
        "/reports/movement-empty-boxes/recover",
        data={"file": (_xlsx(box.box_number, item.barcode, 7), "recovery.xlsx")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "уже содержит товар" in response.get_data(as_text=True)
    assert BoxItem.query.filter_by(box_id=box.id).one().qty == 2
