import io
from datetime import datetime

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .categorize import classify_by_name

NOMENCLATURE_HEADERS = [
    "Штрихкод",
    "Наименование",
    "Размер",
    "Ед. изм.",
    "Описание",
    "Норма времени на 1 шт, мин",
    "Артикул (необязательно)",
]

EMPTY_BOX_RECOVERY_HEADERS = [
    "Короб",
    "Перемещение",
    "Дата перемещения",
    "Откуда",
    "Куда",
    "Штрихкод",
    "Номенклатура",
    "Количество",
    "Источник состава",
]


def _style_header(ws, headers):
    fill = PatternFill(start_color="DDEBF7", end_color="DDEBF7", fill_type="solid")
    for idx, title in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=idx, value=title)
        cell.font = Font(bold=True)
        cell.fill = fill
        ws.column_dimensions[get_column_letter(idx)].width = max(16, len(title) + 4)


def build_nomenclature_template() -> bytes:
    """Готовит xlsx-шаблон для заполнения номенклатуры."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Номенклатура"
    _style_header(ws, NOMENCLATURE_HEADERS)

    example = ["4600000000015", "Пример: Футболка белая", "XL", "шт", "", 12, ""]
    ws.append(example)

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def export_empty_box_recovery_to_excel(rows) -> bytes:
    """Экспортирует строки для восстановления содержимого пустых коробов.

    Количество и товар оставляются пустыми, если состав не был найден во
    внешней резервной копии. Такой файл можно заполнить и загрузить обратно
    через административный отчет; импорт меняет только ``box_items``.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "Восстановление коробов"
    _style_header(ws, EMPTY_BOX_RECOVERY_HEADERS)
    for row in rows:
        doc = row.document
        box = row.box
        ws.append([
            box.box_number,
            doc.number,
            doc.created_at,
            doc.from_warehouse.name if doc.from_warehouse else "",
            doc.to_warehouse.name if doc.to_warehouse else "",
            "",
            "",
            "",
            "Заполнить по резервной копии",
        ])
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for cell in ws["C"][1:]:
        cell.number_format = "dd.mm.yyyy hh:mm"
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


class EmptyBoxRecoveryImportResult:
    def __init__(self):
        self.restored_boxes = 0
        self.restored_qty = 0.0
        self.skipped_boxes = 0
        self.errors = []


def import_empty_box_recovery_from_excel(file_stream, db, Box, BoxItem, Nomenclature):
    """Восстанавливает позиции в пустые короба без изменения остатков.

    Импорт идемпотентен: короб с уже имеющимся составом пропускается, а
    одинаковые строки одного короба и товара суммируются перед вставкой.
    """
    result = EmptyBoxRecoveryImportResult()
    try:
        wb = load_workbook(io.BytesIO(file_stream.read()), data_only=True)
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"Не удалось открыть файл: {exc}")
        return result

    ws = wb.active
    grouped = {}
    for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if not row or all(v in (None, "") for v in row):
            continue
        box_number = str(row[0]).strip() if len(row) > 0 and row[0] is not None else ""
        barcode = str(row[5]).strip() if len(row) > 5 and row[5] is not None else ""
        barcode = barcode.lstrip("'")
        qty_value = row[7] if len(row) > 7 else None
        if not box_number or not barcode or qty_value in (None, ""):
            result.errors.append(f"Строка {row_idx}: нужны Короб, Штрихкод и Количество")
            continue
        try:
            qty = float(qty_value)
        except (TypeError, ValueError):
            result.errors.append(f"Строка {row_idx}: некорректное количество '{qty_value}'")
            continue
        if qty <= 0:
            result.errors.append(f"Строка {row_idx}: количество должно быть больше нуля")
            continue
        grouped.setdefault(box_number, {})[barcode] = grouped.setdefault(box_number, {}).get(barcode, 0) + qty

    for box_number, item_rows in grouped.items():
        box = Box.query.filter_by(box_number=box_number).first()
        if not box:
            result.errors.append(f"Короб {box_number}: не найден")
            continue
        if BoxItem.query.filter_by(box_id=box.id).first():
            result.skipped_boxes += 1
            result.errors.append(f"Короб {box_number}: уже содержит товар, пропущен")
            continue
        resolved = []
        failed = False
        for barcode, qty in item_rows.items():
            item = Nomenclature.query.filter_by(barcode=barcode).first()
            if not item:
                result.errors.append(f"Короб {box_number}: товар со штрихкодом {barcode} не найден")
                failed = True
                break
            resolved.append((item.id, qty))
        if failed:
            continue
        for nomenclature_id, qty in resolved:
            db.session.add(BoxItem(box_id=box.id, nomenclature_id=nomenclature_id, qty=qty))
            result.restored_qty += qty
        result.restored_boxes += 1
    db.session.commit()
    return result


class ImportResult:
    def __init__(self):
        self.created = 0
        self.updated = 0
        self.errors = []  # list[str]

    @property
    def total(self):
        return self.created + self.updated


def import_nomenclature_from_excel(file_stream, db, Nomenclature) -> ImportResult:
    """Импортирует/обновляет номенклатуру из xlsx-файла (по шаблону)."""
    result = ImportResult()

    try:
        # file_stream от Flask (request.files[...].stream) на некоторых
        # версиях Python — SpooledTemporaryFile без метода seekable(),
        # который требует openpyxl (через zipfile). Перекладываем в
        # BytesIO, который всегда полноценно seekable, вне зависимости от
        # версии Python и от того, ушла ли загрузка на диск.
        wb = load_workbook(io.BytesIO(file_stream.read()), data_only=True)
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"Не удалось открыть файл: {exc}")
        return result

    ws = wb.active

    for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if row is None or all(v is None or str(v).strip() == "" for v in row):
            continue

        barcode = str(row[0]).strip() if len(row) > 0 and row[0] is not None else ""
        name = str(row[1]).strip() if len(row) > 1 and row[1] is not None else ""
        size = str(row[2]).strip() if len(row) > 2 and row[2] is not None else ""
        unit = str(row[3]).strip() if len(row) > 3 and row[3] not in (None, "") else "шт"
        description = str(row[4]).strip() if len(row) > 4 and row[4] is not None else ""
        norm_minutes = None
        if len(row) > 5 and row[5] not in (None, ""):
            try:
                norm_minutes = float(row[5])
            except (TypeError, ValueError):
                result.errors.append(f"Строка {row_idx}: некорректная норма времени '{row[5]}'")
        # Артикул необязателен — если не указан, берется равным штрихкоду
        # (уникальный, всегда есть). Основной идентификатор товара для этой
        # компании — именно штрихкод, артикул часто просто отсутствует.
        sku = str(row[6]).strip() if len(row) > 6 and row[6] is not None else ""

        if not barcode or not name:
            result.errors.append(f"Строка {row_idx}: не заполнен штрихкод или наименование")
            continue

        if not sku:
            sku = barcode

        existing = Nomenclature.query.filter_by(barcode=barcode).first()

        sku_owner = Nomenclature.query.filter_by(sku=sku).first()
        if sku_owner is not None and (existing is None or sku_owner.id != existing.id):
            result.errors.append(
                f"Строка {row_idx}: артикул '{sku}' уже используется другим товаром"
            )
            continue

        if existing:
            existing.sku = sku
            existing.name = name
            existing.size = size or None
            existing.unit = unit or "шт"
            existing.description = description
            if norm_minutes is not None:
                existing.norm_minutes = norm_minutes
            # Вид товара переопределять не трогаем, если он уже выставлен
            # (вручную или предыдущим импортом) — только если пуст.
            if existing.category_id is None:
                category = classify_by_name(name)
                existing.category_id = category.id if category else None
            result.updated += 1
        else:
            category = classify_by_name(name)
            item = Nomenclature(
                sku=sku,
                barcode=barcode,
                name=name,
                size=size or None,
                unit=unit or "шт",
                description=description,
                norm_minutes=norm_minutes,
                category_id=category.id if category else None,
            )
            db.session.add(item)
            result.created += 1

    return result


NOMENCLATURE_EXPORT_HEADERS = NOMENCLATURE_HEADERS + ["Остаток"]


def export_nomenclature_to_excel(items, stock_by_item=None) -> bytes:
    """stock_by_item — {nomenclature_id: кол-во} (см.
    nomenclature._stock_by_item) — сумма упакованного в короба и
    неразмещенного остатка. Отдельные от NOMENCLATURE_HEADERS заголовки,
    т.к. эта же константа используется и для шаблона ЗАГРУЗКИ номенклатуры
    (build_nomenclature_template), где колонки остатка быть не должно —
    остаток не то, что можно "загрузить" при создании товара."""
    stock_by_item = stock_by_item or {}
    wb = Workbook()
    ws = wb.active
    ws.title = "Номенклатура"
    _style_header(ws, NOMENCLATURE_EXPORT_HEADERS)
    for item in items:
        ws.append(
            [
                item.barcode,
                item.name,
                item.size or "",
                item.unit,
                item.description or "",
                item.norm_minutes or "",
                item.sku,
                stock_by_item.get(item.id, 0),
            ]
        )
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


RECEIVING_HEADERS = [
    "Номер документа",
    "Дата",
    "Склад",
    "Поставщик",
    "Статус",
    "Артикул",
    "Штрихкод",
    "Наименование",
    "Кол-во",
    "Ед. изм.",
]


def export_receiving_to_excel(documents) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Приемка"
    _style_header(ws, RECEIVING_HEADERS)

    status_map = {"draft": "Черновик", "completed": "Завершен"}

    for doc in documents:
        for line in doc.lines:
            ws.append(
                [
                    doc.number,
                    (
                        doc.invoice_date.strftime("%Y-%m-%d")
                        if doc.invoice_date
                        else doc.created_at.strftime("%Y-%m-%d %H:%M")
                        if doc.created_at
                        else ""
                    ),
                    doc.warehouse.name if doc.warehouse else "",
                    doc.supplier or "",
                    status_map.get(doc.status, doc.status),
                    line.nomenclature.sku if line.nomenclature else "",
                    line.nomenclature.barcode if line.nomenclature else "",
                    line.nomenclature.name if line.nomenclature else "",
                    line.qty,
                    line.nomenclature.unit if line.nomenclature else "",
                ]
            )

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


PLACEMENT_HEADERS = [
    "Номер документа",
    "Дата",
    "Склад",
    "Статус",
    "Артикул",
    "Штрихкод",
    "Наименование",
    "Кол-во",
    "Ед. изм.",
    "Короб",
    "Ячейка",
]


def export_placement_to_excel(documents) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Размещение"
    _style_header(ws, PLACEMENT_HEADERS)

    status_map = {"draft": "Черновик", "completed": "Завершен"}

    for doc in documents:
        for line in doc.lines:
            ws.append(
                [
                    doc.number,
                    doc.created_at.strftime("%Y-%m-%d %H:%M") if doc.created_at else "",
                    doc.warehouse.name if doc.warehouse else "",
                    status_map.get(doc.status, doc.status),
                    line.nomenclature.sku if line.nomenclature else "",
                    line.nomenclature.barcode if line.nomenclature else "",
                    line.nomenclature.name if line.nomenclature else "",
                    line.qty,
                    line.nomenclature.unit if line.nomenclature else "",
                    line.box.box_number if line.box else "",
                    line.box.cell.code if (line.box and line.box.cell)
                    else (f"ряд {line.box.zone.code}" if (line.box and line.box.zone) else ""),
                ]
            )

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


MOVEMENT_HEADERS = [
    "Номер документа",
    "Дата",
    "Статус",
    "Короб",
    "Артикул",
    "Штрихкод",
    "Наименование",
    "Кол-во",
    "Ед. изм.",
    "Склад-источник",
    "Ячейка-источник",
    "Склад-назначение",
    "Ячейка-назначение",
]


def export_movement_to_excel(documents) -> bytes:
    """Одна строка на каждый товар в каждом коробе документа перемещения —
    короб сканируется целиком, но в отчете видно содержимое.

    Один и тот же короб не должен попадать в документ дважды (см.
    movement.add_box/route_box_add — обе проверяют перед добавлением), но
    на практике это все-таки может случиться при гонке двух одновременных
    запросов (см. чат — "экспорт этого документа показывает 2220, в
    перемещении 2147": короб с двумя MovementLine на один и тот же box_id
    удваивал сумму по строкам, хотя total_item_qty() считает его один раз
    через SQL SUM с фильтром по множеству box_id, где дубли естественно
    схлопываются). Поэтому здесь тоже показываем содержимое каждого
    короба только один раз, даже если строк документа на него несколько."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Перемещения"
    _style_header(ws, MOVEMENT_HEADERS)

    status_map = {"draft": "Черновик", "completed": "Завершен"}

    for doc in documents:
        seen_box_ids = set()
        for line in doc.lines:
            if line.box_id in seen_box_ids:
                continue
            seen_box_ids.add(line.box_id)
            box_items = list(line.box.items) if line.box else []
            rows = box_items or [None]
            for box_item in rows:
                ws.append(
                    [
                        doc.number,
                        doc.created_at.strftime("%Y-%m-%d %H:%M") if doc.created_at else "",
                        status_map.get(doc.status, doc.status),
                        line.box.box_number if line.box else "",
                        box_item.nomenclature.sku if box_item else "",
                        box_item.nomenclature.barcode if box_item else "",
                        box_item.nomenclature.name if box_item else "",
                        box_item.qty if box_item else "",
                        box_item.nomenclature.unit if box_item else "",
                        line.from_warehouse.name if line.from_warehouse else "",
                        line.from_cell.code if line.from_cell else "",
                        doc.to_warehouse.name if doc.to_warehouse else "",
                        line.to_cell.code if line.to_cell else "",
                    ]
                )

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


MOVEMENT_SUMMARY_HEADERS = [
    "Номер документа",
    "Дата",
    "Статус",
    "Склад-источник",
    "Маркетплейс",
    "Склад-назначение",
    "№ заявки МП",
    "Заявка на МП создана",
    "Дата отправки",
    "Принято на складе",
    "Кол-во коробов",
    "Кол-во в коробах",
    "Кол-во отгружено",
]


MOVEMENT_DAILY_SHIPMENTS_HEADERS = [
    "Дата отгрузки",
    "Кол-во коробов",
    "Кол-во товара, шт",
]


def export_movement_summary_to_excel(documents) -> bytes:
    """Одна строка на документ перемещения целиком (в отличие от
    export_movement_to_excel, где строка на каждый товар в каждом коробе) —
    только количество коробов и суммарное количество товара, для быстрой
    сверки объемов без разбора по позициям.

    "Кол-во в коробах" — total_sent_qty() (текущее количество товара в
    коробах документа, живые данные) — эти цифры потом сверяют с заявками
    на самом маркетплейсе, поэтому нужно показывать актуальное состояние, а
    не замороженный снимок на момент отправки (см. чат).

    Вторая страница — та же выборка документов, сгруппированная по дню
    отгрузки (Warehouse.shipped_at — когда транспорт физически забрал
    товар): суммарно коробов и товара за каждый день (документы без
    отметки об отгрузке в эту сводку не попадают — для них еще нет дня
    отгрузки). Период для обеих страниц задается на уровне выборки
    documents (см. movement.export_summary — date_from/date_to по
    shipped_at)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Перемещения (сводно)"
    _style_header(ws, MOVEMENT_SUMMARY_HEADERS)

    status_map = {"draft": "Черновик", "completed": "Завершен", "merged": "Объединен"}

    daily = {}
    for doc in documents:
        ws.append(
            [
                doc.number,
                doc.created_at.strftime("%Y-%m-%d %H:%M") if doc.created_at else "",
                status_map.get(doc.status, doc.status),
                doc.from_warehouse.name if doc.from_warehouse else "",
                doc.to_warehouse.marketplace_label() if doc.to_warehouse else "",
                doc.to_warehouse.name if doc.to_warehouse else "",
                doc.marketplace_request_number or "",
                "Да"
                if doc.marketplace_request_created_at
                and (doc.marketplace_request_number or "").strip()
                else "Нет",
                doc.shipped_at.strftime("%Y-%m-%d %H:%M") if doc.shipped_at else "",
                doc.received_at.strftime("%Y-%m-%d %H:%M") if doc.received_at else "",
                doc.lines.count(),
                doc.total_sent_qty(),
                doc.total_plan_fact_qty(),
            ]
        )
        if doc.shipped_at:
            day = doc.shipped_at.date()
            box_count, item_qty = daily.get(day, (0, 0))
            daily[day] = (box_count + doc.lines.count(), item_qty + doc.total_sent_qty())

    ws2 = wb.create_sheet("Отгрузки по дням")
    _style_header(ws2, MOVEMENT_DAILY_SHIPMENTS_HEADERS)
    for day in sorted(daily):
        box_count, item_qty = daily[day]
        ws2.append([day.strftime("%Y-%m-%d"), box_count, item_qty])

    # Сводная таблица "сколько коробов куда и когда поехало" (см. чат) —
    # строки это дни отгрузки (shipped_at), колонки — склады назначения;
    # в отличие от "Отгрузки по дням" выше (только итог за день без
    # разбивки по направлению), здесь видно именно распределение по
    # городам/складам день за днем. Тот же критерий включения, что и у
    # "Отгрузки по дням" — только документы с отметкой об отгрузке.
    destinations_box_counts = {}  # (day, warehouse_name) -> кол-во коробов
    destination_names = []
    seen_destinations = set()
    for doc in documents:
        if not doc.shipped_at or not doc.to_warehouse:
            continue
        day = doc.shipped_at.date()
        name = doc.to_warehouse.name
        if name not in seen_destinations:
            seen_destinations.add(name)
            destination_names.append(name)
        key = (day, name)
        destinations_box_counts[key] = destinations_box_counts.get(key, 0) + doc.lines.count()
    destination_names.sort()

    ws3 = wb.create_sheet("Куда и когда (короба)")
    headers3 = ["Дата отгрузки"] + destination_names + ["Итого"]
    _style_header(ws3, headers3)
    column_totals = [0] * len(destination_names)
    for day in sorted({d for d, _ in destinations_box_counts}):
        row_counts = [destinations_box_counts.get((day, name), 0) for name in destination_names]
        for i, count in enumerate(row_counts):
            column_totals[i] += count
        ws3.append([day.strftime("%Y-%m-%d")] + row_counts + [sum(row_counts)])
    if destination_names:
        ws3.append(["Итого"] + column_totals + [sum(column_totals)])
        last_row = ws3.max_row
        for cell in ws3[last_row]:
            cell.font = Font(bold=True)

    _append_shipped_by_category_sheet(wb, documents)

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _shipped_rows(documents):
    """[(вид товара, документ, кол-во)] по отгруженным документам выборки
    (с отметкой «транспорт забрал» — тот же критерий, что у листов по
    дням). Количество — отправленное: текущее содержимое коробов, а у
    принятых с недовозом восстановлено исходное из расхождения (как в
    «Отгружено» плана отгрузок, см. google_sheets.movement_wms_totals)."""
    from sqlalchemy import func

    from ..extensions import db
    from ..models import (
        BoxItem, MovementLine, MovementReceiptDiscrepancy, Nomenclature, ProductCategory,
    )

    shipped = {doc.id: doc for doc in documents if doc.shipped_at}
    if not shipped:
        return []
    ids = list(shipped)
    expected = {}   # (doc_id, nomenclature_id) -> qty
    chunk = 400
    for i in range(0, len(ids), chunk):
        part = ids[i:i + chunk]
        for doc_id, nomenclature_id, qty in (
            db.session.query(MovementLine.document_id, BoxItem.nomenclature_id, func.sum(BoxItem.qty))
            .join(BoxItem, BoxItem.box_id == MovementLine.box_id)
            .filter(MovementLine.document_id.in_(part))
            .group_by(MovementLine.document_id, BoxItem.nomenclature_id)
            .all()
        ):
            expected[(doc_id, nomenclature_id)] = qty or 0
        for doc_id, nomenclature_id, expected_qty in (
            db.session.query(
                MovementReceiptDiscrepancy.document_id,
                MovementReceiptDiscrepancy.nomenclature_id,
                MovementReceiptDiscrepancy.expected_qty,
            )
            .filter(MovementReceiptDiscrepancy.document_id.in_(part))
            .all()
        ):
            if shipped[doc_id].received_at is not None:
                expected[(doc_id, nomenclature_id)] = expected_qty

    category_by_item = {
        nid: (name or "Без вида")
        for nid, name in db.session.query(Nomenclature.id, ProductCategory.name)
        .outerjoin(ProductCategory, ProductCategory.id == Nomenclature.category_id)
        .all()
    }
    return [
        (category_by_item.get(nomenclature_id, "Без вида"), shipped[doc_id], qty)
        for (doc_id, nomenclature_id), qty in expected.items()
    ]


def _write_pivot_sheet(wb, title, rows, column_of, first_header="Вид товара", order_columns=None):
    """Сводная «вид товара × колонки»: column_of(doc) -> название колонки.
    Строки — виды (от большего количества к меньшему), последняя колонка и
    строка — итоги."""
    pivot = {}
    columns = []
    for category, doc, qty in rows:
        column = column_of(doc)
        if column not in columns:
            columns.append(column)
        row = pivot.setdefault(category, {})
        row[column] = row.get(column, 0) + qty
    columns = order_columns(columns) if order_columns else sorted(columns)
    ws = wb.create_sheet(title[:31])
    _style_header(ws, [first_header] + [f"{c}, шт" for c in columns] + ["Всего, шт"])
    col_totals = [0] * len(columns)
    items = sorted(pivot.items(), key=lambda item: (-sum(item[1].values()), item[0]))
    for category, row in items:
        values = [row.get(c, 0) for c in columns]
        for i, v in enumerate(values):
            col_totals[i] += v
        ws.append([category] + values + [sum(values)])
    if items:
        ws.append(["Итого"] + col_totals + [sum(col_totals)])
        for cell in ws[ws.max_row]:
            cell.font = Font(bold=True)
    ws.column_dimensions["A"].width = 28
    for i in range(len(columns) + 1):
        ws.column_dimensions[get_column_letter(i + 2)].width = 18
    return ws


def _append_shipped_by_category_sheet(wb, documents):
    rows = _shipped_rows(documents)

    def marketplace_column(doc):
        marketplace = doc.to_warehouse.marketplace if doc.to_warehouse else None
        return {"ozon": "ОЗОН", "wb": "ВБ"}.get(marketplace, "Прочие склады")

    # Всего по площадкам: ОЗОН, ВБ (и «Прочие склады», если были).
    _write_pivot_sheet(
        wb, "Отгружено по видам", rows, marketplace_column,
        order_columns=lambda cols: [c for c in ("ОЗОН", "ВБ", "Прочие склады") if c in cols] or ["ОЗОН", "ВБ"],
    )
    # Разделение по складам: откуда уехало и куда.
    _write_pivot_sheet(
        wb, "Отгружено по видам (откуда)", rows,
        lambda doc: doc.from_warehouse.name if doc.from_warehouse else "—",
    )
    _write_pivot_sheet(
        wb, "Отгружено по видам (куда)", rows,
        lambda doc: doc.to_warehouse.name if doc.to_warehouse else "—",
    )


PRODUCTION_HEADERS = [
    "Дата",
    "Сотрудник",
    "Кол-во, шт",
    "Нормо-минуты",
    "Плановая смена, мин",
    "Эффективность, %",
    "Из них без нормы, шт",
]


def export_production_to_excel(rows) -> bytes:
    """rows — список словарей из production._efficiency_rows()."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Эффективность"
    _style_header(ws, PRODUCTION_HEADERS)

    for row in rows:
        ws.append(
            [
                row["work_date"].strftime("%Y-%m-%d") if row["work_date"] else "",
                row["user"].display_name() if row["user"] else "",
                row["qty"],
                row["normo_minutes"],
                row["shift_minutes"],
                row["efficiency"] if row["efficiency"] is not None else "",
                row["missing_norm"],
            ]
        )

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


INVENTORY_HEADERS = [
    "Номер документа",
    "Дата",
    "Склад",
    "Статус",
    "Артикул",
    "Штрихкод",
    "Наименование",
    "Кол-во",
    "Ед. изм.",
]


BOXES_SHEET_HEADERS = [
    "Номер короба",
    "Статус",
    "Место",
    "Позиций",
    "Штук всего",
    "Создан",
]

_EXCEL_SHEET_NAME_FORBIDDEN = set('[]:*?/\\')


def _safe_sheet_name(name, used_names):
    """Имя листа Excel не может быть длиннее 31 символа и не может
    содержать [ ] : * ? / \\ (см. чат — название склада может быть длинным
    или содержать что угодно) — обрезаем и вычищаем запрещенные символы,
    а при совпадении после обрезки добавляем счетчик, чтобы не потерять
    один из складов молча (openpyxl иначе просто откажется создать лист
    с повторным именем)."""
    cleaned = "".join(ch for ch in (name or "Склад") if ch not in _EXCEL_SHEET_NAME_FORBIDDEN).strip()
    cleaned = cleaned[:31] or "Склад"
    candidate = cleaned
    suffix = 2
    while candidate.lower() in used_names:
        tail = f" ({suffix})"
        candidate = cleaned[: 31 - len(tail)] + tail
        suffix += 1
    used_names.add(candidate.lower())
    return candidate


def export_boxes_to_excel(boxes) -> bytes:
    """Список непустых коробов, разбитых по складам (см. чат) — отдельный
    лист на каждый склад-отправитель коробов, чтобы сразу видеть остаток
    по конкретному складу, не листая общий список. boxes — уже
    отфильтрованные непустые короба (см. boxes.export_boxes), в любом
    порядке; здесь только группируются по складу и сортируются внутри
    склада по номеру."""
    boxes_by_warehouse = {}
    for box in boxes:
        boxes_by_warehouse.setdefault(box.warehouse, []).append(box)

    wb = Workbook()
    wb.remove(wb.active)
    used_sheet_names = set()
    status_map = {"open": "Открыт", "stored": "Расставлен"}

    for warehouse in sorted(boxes_by_warehouse.keys(), key=lambda wh: wh.code if wh else ""):
        ws = wb.create_sheet(_safe_sheet_name(warehouse.name if warehouse else "Без склада", used_sheet_names))
        _style_header(ws, BOXES_SHEET_HEADERS)
        for box in sorted(boxes_by_warehouse[warehouse], key=lambda b: b.box_number):
            ws.append(
                [
                    box.box_number,
                    status_map.get(box.status, box.status),
                    box.location_label() or "",
                    box.items.count(),
                    box.total_qty(),
                    box.created_at.strftime("%Y-%m-%d %H:%M") if box.created_at else "",
                ]
            )

    if not wb.sheetnames:
        ws = wb.create_sheet("Короба")
        _style_header(ws, BOXES_SHEET_HEADERS)

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def export_inventory_to_excel(documents) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Инвентаризация"
    _style_header(ws, INVENTORY_HEADERS)

    status_map = {"draft": "Черновик", "completed": "Завершен"}

    for doc in documents:
        for line in doc.lines:
            ws.append(
                [
                    doc.number,
                    doc.created_at.strftime("%Y-%m-%d %H:%M") if doc.created_at else "",
                    doc.warehouse.name if doc.warehouse else "",
                    status_map.get(doc.status, doc.status),
                    line.nomenclature.sku if line.nomenclature else "",
                    line.nomenclature.barcode if line.nomenclature else "",
                    line.nomenclature.name if line.nomenclature else "",
                    line.qty,
                    line.nomenclature.unit if line.nomenclature else "",
                ]
            )

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def export_shipment_plan_to_excel(picking_list, picking_totals, ozon_cities, wb_cities) -> bytes:
    """Выгружает ту же сводную таблицу, которая показана на дашборде.

    Общие показатели товара идут слева, затем отдельные цветовые блоки
    городов ОЗОН и ВБ. Остаток плана и количество в пути не складываются:
    при наличии отправленного товара ячейка города выглядит как «25 (10)».
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "План отгрузок"
    ws.sheet_view.showGridLines = False
    ws.sheet_view.zoomScale = 85
    ws.freeze_panes = "J4"
    ws.print_options.horizontalCentered = False
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    common_headers = [
        "Артикул",
        "Размер",
        "Штрихкод",
        "",
        "Общий план",
        "Не хватает по плану",
        "На разбраковке",
        "Готово к отгрузке",
        "В пути",
    ]
    ozon_fill = PatternFill("solid", fgColor="D9EEF7")
    wb_fill = PatternFill("solid", fgColor="FFF2CC")
    total_fill = PatternFill("solid", fgColor="E2E3E5")
    no_stock_fill = PatternFill("solid", fgColor="F4CCCC")
    badge_fill = PatternFill("solid", fgColor="DC3545")
    thin_gray = Side(style="thin", color="D9D9D9")
    medium_gray = Side(style="medium", color="A6A6A6")

    for column, title in enumerate(common_headers, start=1):
        ws.merge_cells(start_row=1, start_column=column, end_row=2, end_column=column)
        cell = ws.cell(1, column, title)
        cell.font = Font(name="Arial", size=10, bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    city_columns = {}
    next_column = len(common_headers) + 1
    for marketplace, label, cities, fill in (
        ("ozon", "ОЗОН", ozon_cities, ozon_fill),
        ("wb", "ВБ", wb_cities, wb_fill),
    ):
        if not cities:
            continue
        start_column = next_column
        end_column = start_column + len(cities) - 1
        ws.merge_cells(start_row=1, start_column=start_column, end_row=1, end_column=end_column)
        group_cell = ws.cell(1, start_column, label)
        group_cell.font = Font(name="Arial", size=10, bold=True)
        group_cell.alignment = Alignment(horizontal="center", vertical="center")
        for offset, city in enumerate(cities):
            column = start_column + offset
            city_columns[(marketplace, city)] = column
            cell = ws.cell(2, column, city)
            cell.font = Font(name="Arial", size=9, bold=True)
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            ws.column_dimensions[get_column_letter(column)].width = max(12, min(len(city) + 3, 20))
        for row in (1, 2):
            for column in range(start_column, end_column + 1):
                ws.cell(row, column).fill = fill
        next_column = end_column + 1

    # Последняя колонка с числами (общие показатели + города) — все, что
    # правее нее, это уже доп. поля исходного плана (приоритет/новинка) и
    # "Комментарий закупщиков" — свободный текст без суммы и без правого
    # выравнивания/числового формата.
    last_numeric_column = max(next_column - 1, len(common_headers))
    priority_column = last_numeric_column + 1
    novelty_column = last_numeric_column + 2
    comment_column = last_numeric_column + 3
    for column, title in ((priority_column, "Приоритет"), (novelty_column, "Новинка")):
        ws.merge_cells(start_row=1, start_column=column, end_row=2, end_column=column)
        cell = ws.cell(1, column, title)
        cell.font = Font(name="Arial", size=10, bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.merge_cells(start_row=1, start_column=comment_column, end_row=2, end_column=comment_column)
    comment_header = ws.cell(1, comment_column, "Комментарий закупщиков")
    comment_header.font = Font(name="Arial", size=10, bold=True)
    comment_header.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    last_column = comment_column

    for row in (1, 2):
        for column in range(1, last_column + 1):
            cell = ws.cell(row, column)
            cell.border = Border(bottom=medium_gray)

    total_row = 3
    ws.cell(total_row, 1, f"Итого ({len(picking_list)} поз.)")
    ws.cell(total_row, 5, picking_totals["total_planned"])
    ws.cell(total_row, 6, picking_totals["total_remaining"])
    ws.cell(total_row, 7, picking_totals["unplaced"])
    ws.cell(total_row, 8, picking_totals["ready_to_ship"])
    ws.cell(total_row, 9, picking_totals["in_transit"])
    for (marketplace, city), column in city_columns.items():
        ws.cell(total_row, column, picking_totals[marketplace][city])
    for column in range(1, last_column + 1):
        cell = ws.cell(total_row, column)
        cell.fill = total_fill
        cell.font = Font(name="Arial", size=9, bold=True)
        cell.alignment = Alignment(
            horizontal="right" if 5 <= column <= last_numeric_column else "left", vertical="center"
        )
        cell.border = Border(bottom=medium_gray)
        if 5 <= column <= last_numeric_column:
            cell.number_format = '#,##0;-#,##0;—'

    for row_number, product in enumerate(picking_list, start=4):
        ws.cell(row_number, 1, product["article"])
        ws.cell(row_number, 2, product["size"])
        ws.cell(row_number, 3, product["barcode"])
        ws.cell(row_number, 4, "нет на складе" if product["no_stock"] else "")
        ws.cell(row_number, 5, product["total_planned"])
        ws.cell(row_number, 6, product["total_remaining"])
        ws.cell(row_number, 7, product["unplaced"])
        ws.cell(row_number, 8, product["ready_to_ship"])
        ws.cell(row_number, 9, product["in_transit_total"])
        ws.cell(row_number, priority_column, product.get("priority"))
        novelty = product.get("novelty_marketplace")
        novelty_label = ("Новинка ВБ" if novelty == "wb" else "Новинка Ozon") if novelty else ""
        ws.cell(row_number, novelty_column, novelty_label)
        ws.cell(row_number, comment_column, product.get("comment") or "")

        for (marketplace, city), column in city_columns.items():
            line = product[marketplace].get(city)
            if not line:
                value = None
            elif line.in_transit_qty:
                value = f"{int(line.remaining_qty())} ({int(line.in_transit_qty)})"
            else:
                value = line.remaining_qty()
            ws.cell(row_number, column, value)

        for column in range(1, last_column + 1):
            cell = ws.cell(row_number, column)
            cell.font = Font(name="Arial", size=9)
            cell.alignment = Alignment(
                horizontal="right" if 5 <= column <= last_numeric_column else "left",
                vertical="center",
            )
            cell.border = Border(bottom=thin_gray)
            if product["no_stock"]:
                cell.fill = no_stock_fill
            if 5 <= column <= last_numeric_column and not isinstance(cell.value, str):
                cell.number_format = '#,##0;-#,##0;—'

        if product["no_stock"]:
            badge = ws.cell(row_number, 4)
            badge.fill = badge_fill
            badge.font = Font(name="Arial", size=8, bold=True, color="FFFFFF")
            badge.alignment = Alignment(horizontal="center", vertical="center")

    widths = {
        1: 30, 2: 12, 3: 19, 4: 16, 5: 14, 6: 16, 7: 18, 8: 22, 9: 12,
        priority_column: 11, novelty_column: 14, comment_column: 32,
    }
    for column, width in widths.items():
        ws.column_dimensions[get_column_letter(column)].width = width
    ws.row_dimensions[1].height = 20
    ws.row_dimensions[2].height = 32
    ws.row_dimensions[3].height = 21

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


SHIPPED_REPORT_HEADERS = [
    "Склад назначения",
    "Штрихкод",
    "Наименование",
    "Артикул",
    "Кол-во отгружено",
]


def export_shipped_report_to_excel(rows) -> bytes:
    """rows — список словарей {"warehouse", "nomenclature", "qty"} (см.
    reports.shipped_report)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Отгружено по складам"
    _style_header(ws, SHIPPED_REPORT_HEADERS)

    for row in rows:
        nomenclature = row["nomenclature"]
        ws.append(
            [
                row["warehouse"].name if row["warehouse"] else "",
                nomenclature.barcode if nomenclature else "",
                nomenclature.name if nomenclature else "— нет в номенклатуре —",
                nomenclature.sku if nomenclature else "",
                row["qty"],
            ]
        )

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


RECEIVING_STATUS_REPORT_HEADERS = [
    "Номер",
    "Склад",
    "Статус",
    "Дней в статусе",
    "Кол-во товара",
    "Вид товара",
]


def export_receiving_status_report_to_excel(rows) -> bytes:
    """rows — список словарей {"document", "status_label", "days_in_status",
    "qty", "categories"} (см. reports._receiving_status_rows)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Статусы приемки"
    _style_header(ws, RECEIVING_STATUS_REPORT_HEADERS)

    for row in rows:
        doc = row["document"]
        ws.append(
            [
                doc.number,
                doc.warehouse.name if doc.warehouse else "",
                row["status_label"],
                row["days_in_status"],
                row["qty"],
                row["categories"],
            ]
        )

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def timestamp_for_filename() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


# Заголовки — дословно как в официальных шаблонах маркетплейсов (см.
# marketplace_export.py), чтобы файл принимался без ручной правки колонок.
OZON_PACKAGE_HEADERS = [
    "ШК товара",
    "Артикул товара",
    "Кол-во товаров",
    "Зона размещения",
    "Срок годности ДО в формате YYYY-MM-DD (не более 1 СГ на 1 SKU в 1 ГМ)",
    "ШК ГМ",
    "Тип ГМ (не обязательно)",
]

# Второй лист файла "Состав ГМ поставки" (см. export_ozon_package_composition)
# — не часть официального шаблона Ozon, просто наше собственное
# сопоставление короба и грузоместа для контроля при сборке/сверке.
OZON_PACKAGE_MAPPING_HEADERS = ["Наш короб", "Грузоместо Ozon", "Номенклатура", "Кол-во"]

WB_PACKAGE_HEADERS = [
    "Баркод товара",
    "Кол-во товаров",
    "ШК короба",
    "Срок годности",
    "ШК короба для печати в стороннем сервисе",
]


def export_ozon_package_composition(rows) -> bytes:
    """rows — [{"barcode", "article", "qty", "cargo_barcode", "box_number",
    "name"}], одна строка на товар в одном грузовом месте (см.
    marketplace_export.ozon_package_composition). Срок годности и зона
    размещения WMS не отслеживает — оставляются пустыми, заполняются
    вручную при необходимости, как и предусматривает сам шаблон Ozon.

    Второй лист ("Наши короба и ГМ") — не часть официального шаблона Ozon,
    просто сопоставление нашего короба (Box.box_number) и присвоенного ему
    грузоместа Ozon для собственного контроля при сборке/сверке поставки."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Состав ГМ поставки"
    _style_header(ws, OZON_PACKAGE_HEADERS)

    for row in rows:
        ws.append(
            [
                row["barcode"],
                row["article"],
                row["qty"],
                "",
                "",
                row["cargo_barcode"],
                "Коробка",
            ]
        )

    ws2 = wb.create_sheet("Наши короба и ГМ")
    _style_header(ws2, OZON_PACKAGE_MAPPING_HEADERS)
    for row in rows:
        ws2.append([row["box_number"], row["cargo_barcode"], row["name"], row["qty"]])

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def export_wb_package_composition(rows) -> bytes:
    """rows — [{"barcode", "qty", "box_barcode"}], одна строка на товар в
    одном коробе (см. marketplace_export.wb_package_composition)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    _style_header(ws, WB_PACKAGE_HEADERS)

    for row in rows:
        ws.append([row["barcode"], row["qty"], row["box_barcode"], "", ""])

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


WB_SUPPLY_REQUEST_HEADERS = ["Баркод", "Количество"]


def export_wb_supply_request(rows) -> bytes:
    """rows — [{"barcode", "qty"}], одна строка на баркод с суммарным
    количеством по ВСЕМ коробам перемещения сразу (см.
    marketplace_export.wb_supply_request) — второй, более простой файл для
    WB, отдельно от подробного состава по коробам
    (export_wb_package_composition)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    _style_header(ws, WB_SUPPLY_REQUEST_HEADERS)

    for row in rows:
        ws.append([row["barcode"], row["qty"]])

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


# Заголовки шаблона Ozon "заявка на поставку" (products-import-template) —
# именно в нижнем регистре, как в самом шаблоне.
OZON_SUPPLY_REQUEST_HEADERS = ["артикул", "имя (необязательно)", "количество"]


def export_ozon_supply_request(rows) -> bytes:
    """rows — [{"article", "name", "qty"}], одна строка на SKU с суммарным
    количеством по ВСЕМ коробам перемещения (см.
    marketplace_export.ozon_supply_request) — это заявка на поставку
    целиком, отдельно от состава по грузовым местам
    (export_ozon_package_composition): сумма количеств в обоих файлах
    должна совпадать, иначе Ozon аннулирует состав ГМ."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    _style_header(ws, OZON_SUPPLY_REQUEST_HEADERS)

    for row in rows:
        ws.append([row["article"], row["name"], row["qty"]])

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
