"""Регрессия: в списке приемок документы с расхождением (пересчет не
совпал с накладной) подсвечены (см. receiving.list_documents,
mismatch_doc_ids), но при открытии документа ("Открыть" -> receiving.detail)
расхождение по строкам нигде не было видно в десктопном варианте — колонка
"По накладной" показывалась только в мобильной сверке (confirm_invoice.html).
Теперь detail.html тоже показывает ожидаемое количество и подсвечивает
несовпадающие строки, тем же способом (⚠ и разница), что и сверка."""

from wms.extensions import db
from wms.models import Nomenclature, ReceivingDocument, ReceivingLine, Warehouse


def _make_warehouse(suffix):
    wh = Warehouse(code=f"WH-MISM{suffix}", name="Склад")
    db.session.add(wh)
    db.session.commit()
    return wh


def _make_item(suffix):
    item = Nomenclature(sku=f"SKU-MISM{suffix}", barcode=f"77709100{suffix}", name="Товар с расхождением", unit="шт")
    db.session.add(item)
    db.session.commit()
    return item


def test_detail_desktop_table_highlights_mismatched_line(db, client_logged_in):
    wh = _make_warehouse("1")
    item = _make_item("1")
    doc = ReceivingDocument(number="MISM-0001", warehouse_id=wh.id, invoice_file_name="накладная.xlsx")
    db.session.add(doc)
    db.session.commit()
    db.session.add(ReceivingLine(document_id=doc.id, nomenclature_id=item.id, qty=7, expected_qty=10))
    db.session.commit()

    html = client_logged_in.get(f"/receiving/{doc.id}").get_data(as_text=True)

    assert "По накладной" in html
    assert "text-danger fw-semibold" in html
    assert "-3" in html


def test_detail_desktop_table_does_not_highlight_matching_line(db, client_logged_in):
    wh = _make_warehouse("2")
    item = _make_item("2")
    doc = ReceivingDocument(number="MISM-0002", warehouse_id=wh.id, invoice_file_name="накладная.xlsx")
    db.session.add(doc)
    db.session.commit()
    db.session.add(ReceivingLine(document_id=doc.id, nomenclature_id=item.id, qty=10, expected_qty=10))
    db.session.commit()

    html = client_logged_in.get(f"/receiving/{doc.id}").get_data(as_text=True)

    assert "text-danger fw-semibold" not in html


def test_detail_manual_line_without_expected_qty_is_not_flagged_as_mismatch(db, client_logged_in):
    """Ручная приемка (не из накладной) — сравнивать не с чем, expected_qty
    пуст, строка не должна подсвечиваться как расхождение."""
    wh = _make_warehouse("3")
    item = _make_item("3")
    doc = ReceivingDocument(number="MISM-0003", warehouse_id=wh.id)
    db.session.add(doc)
    db.session.commit()
    db.session.add(ReceivingLine(document_id=doc.id, nomenclature_id=item.id, qty=5))
    db.session.commit()

    html = client_logged_in.get(f"/receiving/{doc.id}").get_data(as_text=True)

    assert "text-danger fw-semibold" not in html


def test_completed_receiving_shows_invoice_accepted_defect_and_good_totals(db, client_logged_in):
    """Итоги разделяют исходную накладную, фактическую приемку и брак.

    Добавленная вручную позиция входит в принятое, но не должна искажать
    исходный итог по накладной.
    """
    wh = _make_warehouse("4")
    first = _make_item("4")
    second = _make_item("5")
    manual = _make_item("6")
    doc = ReceivingDocument(
        number="MISM-0004",
        warehouse_id=wh.id,
        invoice_file_name="накладная.xlsx",
        status="completed",
    )
    db.session.add(doc)
    db.session.commit()
    db.session.add_all(
        [
            ReceivingLine(document_id=doc.id, nomenclature_id=first.id, qty=28, expected_qty=28),
            ReceivingLine(document_id=doc.id, nomenclature_id=second.id, qty=14, expected_qty=15, defect_qty=1),
            ReceivingLine(document_id=doc.id, nomenclature_id=manual.id, qty=2, expected_qty=None),
        ]
    )
    db.session.commit()

    assert doc.total_expected_qty() == 43
    assert doc.total_qty() == 44
    assert doc.total_defect_qty() == 1
    assert doc.total_good_qty() == 43

    detail_html = client_logged_in.get(f"/receiving/{doc.id}").get_data(as_text=True)
    confirm_html = client_logged_in.get(f"/receiving/{doc.id}/confirm").get_data(as_text=True)

    for html in (detail_html, confirm_html):
        assert "По накладной: 43" in html
        assert "Принято: 44" in html
        assert "Брак:" in html
        assert "Годное:" in html
