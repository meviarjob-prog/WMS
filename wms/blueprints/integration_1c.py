"""Обмен с внешней обработкой 1С: выгрузка завершенных документов
перемещения и инвентаризации, которых 1С еще не забирала.

Аутентификация — отдельным токеном (не логином/паролем пользователя WMS),
потому что запрос идет не из браузера, а из 1С по HTTP. Токен сравнивается
с тем, что администратор сгенерировал на странице настроек этой
интеграции; эти два route (export/export_confirm) сознательно исключены
из общей проверки логина в wms/__init__.py — см. API_1C_PUBLIC_ENDPOINTS.
"""

import hmac
import re
import secrets
from datetime import datetime, time, timedelta

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import and_, func, or_

from ..extensions import db
from ..models import (
    AppSetting, InventoryDocument, MovementDocument, OneCQuantityCheck,
    ShortageAdjustment,
    ReceivingDocument, SupplierReturn, MarketplaceReturnMovement, Nomenclature,
    OzonArticleMapping,
    UnplacedStock, Warehouse,
)

bp = Blueprint("integration_1c", __name__)

TOKEN_KEY = "api_1c_token"

# Сколько коробов с одним товаром отдает /api/boxes: ходовой товар лежит в
# сотнях коробов, а общее число возвращается отдельно (total).
API_MAX_BOXES = 500

# 1С не заводит отдельный физический склад под каждый склад-город
# маркетплейса (те создаются в WMS автоматически при загрузке плана
# отгрузок) — весь такой товар в 1С учитывается как уехавший на один общий
# промежуточный склад. Реальные оба склада указываются только когда товар
# едет между ними напрямую (внутреннее перемещение, не в сторону
# маркетплейса).
FULFILLMENT_WAREHOUSE_NAME = "Товары в пути на Фулфилмент"
DIRECT_TRANSFER_WAREHOUSE_NAMES = {"Основной склад", "Склад №2 (Шоссейная 167)"}


def _apply_shortage_adjustment_from_1c(check):
    """1С может прислать фактически допринятое количество в сверке.
    Положительная разница закрывает склад «Недовозы»; остаток допускается
    отрицательный, чтобы последующая доприёмка не терялась.

    В некоторых вариантах обработки 1С отдельного поля статуса нет —
    бухгалтер указывает «Допринято» в комментарии документа перемещения.
    Поэтому проверяем и статусные поля, и комментарий (включая русское имя
    поля, которое может вернуть JSON-обертка обработки).
    """
    if check.get("document_type", "movement") != "movement":
        return
    status_parts = (
        check.get("status"),
        check.get("supply_status"),
        check.get("comment"),
        check.get("Комментарий"),
        check.get("movement_comment"),
        check.get("description"),
    )
    status = " ".join(str(value).strip().lower() for value in status_parts if value not in (None, ""))
    if not any(word in status for word in ("доприн", "доп. принят", "излишек", "surplus")):
        return
    barcode = str(check.get("barcode") or "").strip()
    if not barcode:
        return
    delta = float(check.get("adjustment_qty") or 0)
    if not delta:
        delta = float(check.get("one_c_qty") or 0) - float(check.get("wms_qty") or 0)
    if delta <= 0:
        return
    item = Nomenclature.find_by_barcode(barcode)
    if item is None:
        return
    warehouse = Warehouse.query.filter_by(code="SHORTAGES").first()
    if warehouse is None:
        warehouse = Warehouse(code="SHORTAGES", name="Недовозы", fulfillment_1c_name="Недовозы")
        db.session.add(warehouse)
        db.session.flush()
    adjustment = ShortageAdjustment.query.filter_by(
        document_id=int(check.get("document_id") or 0), nomenclature_id=item.id
    ).first()
    previous_delta = adjustment.quantity if adjustment else 0
    if adjustment is None:
        adjustment = ShortageAdjustment(
            document_id=int(check.get("document_id") or 0),
            nomenclature_id=item.id,
            document_number=str(check.get("document_number") or "") or None,
            quantity=delta,
        )
        db.session.add(adjustment)
    else:
        adjustment.quantity = delta
        adjustment.document_number = str(check.get("document_number") or adjustment.document_number or "") or None

    # Повторная выгрузка той же сверки не должна повторно списывать товар.
    delta_change = delta - previous_delta
    if not delta_change:
        return
    stock = UnplacedStock.query.filter_by(
        warehouse_id=warehouse.id, nomenclature_id=item.id
    ).first()
    if stock is None:
        stock = UnplacedStock(warehouse_id=warehouse.id, nomenclature_id=item.id, qty=0)
        db.session.add(stock)
    stock.qty -= delta_change


def _warehouse_name_for_1c(warehouse):
    """Название СОБСТВЕННОГО склада в 1С: то, что задано в сопоставлении на
    странице «Склады» (Warehouse.fulfillment_1c_name), а если не задано —
    название склада в WMS, как было раньше (см. чат: для перемещений между
    собственными складами в сопоставлении должны быть и собственные склады,
    чтобы в 1С подтягивался нужный склад)."""
    if warehouse is None:
        return ""
    return warehouse.fulfillment_1c_name or warehouse.name


def _to_warehouse_name_for_1c(doc):
    """Каждый документ перемещения выгружается сам по себе, как и раньше —
    здесь меняется только то, ЧЬЕ имя склада подставляется в него в поле
    получателя, без какой-либо группировки/объединения документов между
    собой."""
    from_name = doc.from_warehouse.name if doc.from_warehouse else ""
    to_name = doc.to_warehouse.name if doc.to_warehouse else ""
    # Явное сопоставление получателя (и склада-города, и собственного
    # склада) главнее любых умолчаний ниже.
    if doc.to_warehouse and doc.to_warehouse.fulfillment_1c_name:
        return doc.to_warehouse.fulfillment_1c_name
    if (
        from_name in DIRECT_TRANSFER_WAREHOUSE_NAMES
        and to_name in DIRECT_TRANSFER_WAREHOUSE_NAMES
    ):
        return to_name
    # Склад-город маркетплейса (например "ОЗОН: Казань") — 1С ведет свой
    # набор промежуточных складов, настраиваемых отдельно на КАЖДЫЙ
    # склад-город (не на город целиком): одна и та же площадка одного
    # города может ехать на разные склады 1С в зависимости от маркетплейса
    # (например, ВБ Краснодар — на СЦ, а ОЗОН Краснодар — на фулфилмент),
    # см. Warehouse.fulfillment_1c_name и warehouses.update_fulfillment_1c_name
    # — настраивается администратором на странице «Настройки». Не настроено
    # для этого склада — используем общий запасной склад, как было раньше.
    if doc.to_warehouse and doc.to_warehouse.fulfillment_1c_name:
        return doc.to_warehouse.fulfillment_1c_name
    return FULFILLMENT_WAREHOUSE_NAME

# Эти endpoint'ы обмена с 1С не требуют логина в WMS — только токен
# (см. проверку в самих view). Импортируется в wms/__init__.py.
API_1C_PUBLIC_ENDPOINTS = {
    "integration_1c.export",
    "integration_1c.stock",
    "integration_1c.movements_in_transit",
    "integration_1c.export_confirm",
    "integration_1c.reconciliation",
    "integration_1c.api_movements",
    "integration_1c.api_boxes",
    "integration_1c.api_inventories",
    "integration_1c.api_acceptances",
    "integration_1c.api_acceptance_save",
    "integration_1c.api_acceptance_cancel",
}


def _get_token():
    setting = AppSetting.query.get(TOKEN_KEY)
    return setting.value if setting else None


def _check_token():
    token = request.headers.get("X-1C-Token") or request.args.get("token")
    expected = _get_token()
    return bool(expected) and token == expected


def _pending_movements_query():
    regular_marketplace = and_(
        MovementDocument.marketplace_request_created_at.isnot(None),
        MovementDocument.marketplace_request_number.isnot(None),
        MovementDocument.marketplace_request_number != "",
    )
    return MovementDocument.query.filter(
        MovementDocument.status == "completed",
        MovementDocument.synced_to_1c_at.is_(None),
        MovementDocument.accounting_entered_at.is_(None),
        or_(regular_marketplace, MovementDocument.marketplace_return_movements.any()),
    )


def _pending_inventories_query():
    return InventoryDocument.query.filter_by(status="completed", synced_to_1c_at=None).filter(
        InventoryDocument.accounting_entered_at.is_(None)
    )


def _admin_required():
    """Общая проверка для страниц/действий очереди выгрузки — возвращает
    редирект, если доступ запрещен, иначе None (см. вызовы ниже)."""
    if not current_user.is_admin:
        flash("Доступно только администратору", "danger")
        return redirect(url_for("main.index"))
    return None


@bp.route("/", methods=["GET", "POST"])
def settings():
    if not current_user.is_admin:
        flash("Настройки интеграции доступны только администратору", "danger")
        return redirect(url_for("main.index"))

    if request.method == "POST":
        token = secrets.token_urlsafe(24)
        setting = AppSetting.query.get(TOKEN_KEY)
        if not setting:
            setting = AppSetting(key=TOKEN_KEY)
            db.session.add(setting)
        setting.value = token
        db.session.commit()
        flash("Новый токен сгенерирован — старый перестал действовать", "success")

    pending_movements = _pending_movements_query().count()
    pending_inventories = _pending_inventories_query().count()
    pending_supplier_returns = SupplierReturn.query.filter(
        SupplierReturn.synced_to_1c_at.is_(None),
        SupplierReturn.invoice_number.isnot(None),
        SupplierReturn.accounting_entered_at.is_(None),
    ).count()
    pending_receiving_adjustments = len(_receiving_adjustments_export())
    pending_movement_corrections = len(_movement_corrections_candidates())
    pending_marketplace_return_movements = MarketplaceReturnMovement.query.filter_by(
        synced_to_1c_at=None
    ).filter(MarketplaceReturnMovement.document_id.is_(None)).count()

    return render_template(
        "integration_1c/settings.html",
        token=_get_token(),
        pending_movements=pending_movements,
        pending_inventories=pending_inventories,
        pending_supplier_returns=pending_supplier_returns,
        pending_receiving_adjustments=pending_receiving_adjustments,
        pending_movement_corrections=pending_movement_corrections,
        pending_marketplace_return_movements=pending_marketplace_return_movements,
    )


def _movement_payload(doc):
    lines = []
    for line in doc.lines:
        for item in line.box.items:
            lines.append(
                {
                    "barcode": item.nomenclature.barcode,
                    "name": item.nomenclature.name,
                    "qty": item.qty,
                }
            )
    for return_movement in doc.marketplace_return_movements.order_by(MarketplaceReturnMovement.id.asc()).all():
        ret = return_movement.marketplace_return
        nomenclature = _local_return_nomenclature(return_movement, ret)
        barcode = (
            (nomenclature.barcode if nomenclature else "")
            or ret.product_barcode
            or ""
        )
        lines.append(
            {
                "barcode": barcode,
                "name": nomenclature.name if nomenclature else (ret.product_name or "Возврат маркетплейса"),
                "qty": return_movement.quantity,
            }
        )
    to_warehouse_name = doc.to_warehouse.name if doc.to_warehouse else ""
    comment = f"WMS: {doc.number} (склад получатель: {to_warehouse_name})"
    if doc.marketplace_return_movements.count():
        comment += " (Возврат из ПВЗ)"
    if doc.marketplace_request_number:
        # Номер заявки на приемку у маркетплейса (вносится вручную в списке
        # перемещений, см. movement.update_marketplace_request_number) —
        # рядом с номером перемещения (уже есть в начале комментария), чтобы
        # можно было найти документ в 1С по любому из двух номеров, без
        # повторного дублирования номера перемещения в конце строки.
        comment += f" (№ заявки МП: {doc.marketplace_request_number})"
    return {
        "id": doc.id,
        "number": doc.number,
        "date": (doc.completed_at or doc.created_at).isoformat(),
        "from_warehouse": _warehouse_name_for_1c(doc.from_warehouse),
        "to_warehouse": _to_warehouse_name_for_1c(doc),
        # Передаем отдельно от комментария: обработка 1С
        # записывает значение в реквизит документа «Номер заявки».
        "marketplace_request_number": doc.marketplace_request_number or "",
        # Реальный склад-город WMS (например, "ОЗОН: Казань") — когда
        # to_warehouse выше подменен на общий "Товары в пути на
        # Фулфилмент" (см. _to_warehouse_name_for_1c), это единственное
        # место, где виден настоящий адресат перемещения.
        "comment": comment,
        "lines": lines,
    }


def _inventory_payload(doc):
    return {
        "id": doc.id,
        "number": doc.number,
        "date": (doc.completed_at or doc.created_at).isoformat(),
        "warehouse": _warehouse_name_for_1c(doc.warehouse),
        "comment": f"WMS: {doc.number}",
        "lines": [
            {
                "barcode": line.nomenclature.barcode,
                "name": line.nomenclature.name,
                "qty": line.qty,
            }
            for line in doc.lines
        ],
    }


def _marketplace_return_movement_payload(movement):
    """Движение одной единицы возврата в форме обычного перемещения для
    существующей процедуры 1С ``СоздатьПеремещениеТоваров``."""
    ret = movement.marketplace_return
    nomenclature = _local_return_nomenclature(movement, ret)
    if movement.from_warehouse:
        from_warehouse = _warehouse_name_for_1c(movement.from_warehouse)
    else:
        from_warehouse = "ПВЗ Wildberries" if ret.marketplace == "wb" else "ПВЗ Ozon"
    # Для 1С нужен именно штрихкод товара. Если в сопоставленной карточке
    # WMS он не заполнен, используем штрихкод из записи возврата МП.
    barcode = (nomenclature.barcode if nomenclature else "") or ret.product_barcode or ""
    name = nomenclature.name if nomenclature else (ret.product_name or "Возврат маркетплейса")
    return {
        "id": movement.id,
        "number": f"RET-{movement.id}",
        "date": movement.created_at.isoformat(),
        "from_warehouse": from_warehouse,
        "to_warehouse": _warehouse_name_for_1c(movement.to_warehouse),
        "marketplace_request_number": ret.order_number or "",
        "comment": (
            f"WMS: возврат {ret.marketplace_label()}, стикер {ret.sticker_code or ret.external_id}; "
            f"операция {movement.operation}"
        ),
        "lines": [{"barcode": barcode, "name": name, "qty": movement.quantity}],
    }


def _local_return_nomenclature(movement, ret):
    """Возвращает именно карточку WMS, а не название стикера МП.

    У маркетплейса название часто отличается от названия карточки в WMS.
    Поэтому явная карточка движения имеет приоритет, затем ищем по SKU/offer
    и только после этого по названию. Это важно для выгрузки в 1С: в поле
    ``name`` должно уходить наше название, а не заголовок товара МП.
    """
    if movement.nomenclature is not None:
        return movement.nomenclature
    if ret.nomenclature is not None:
        return ret.nomenclature

    for sku in (getattr(ret, "offer_id", None), getattr(ret, "marketplace_product_id", None)):
        sku = (sku or "").strip()
        if sku:
            item = Nomenclature.query.filter_by(sku=sku).first()
            if item is not None:
                return item
            # Загруженный каталог Ozon хранит пару «наш ШК → артикул Ozon».
            # Артикул Ozon не обязан совпадать с внутренним SKU WMS, поэтому
            # сначала разворачиваем его обратно в наш штрихкод.
            mapping = OzonArticleMapping.query.filter_by(article=sku).first()
            if mapping is None:
                mapping = OzonArticleMapping.query.filter(
                    func.lower(OzonArticleMapping.article) == sku.casefold()
                ).first()
            if mapping is not None:
                item = Nomenclature.find_by_barcode(mapping.barcode)
                if item is not None:
                    return item

    name = (ret.product_name or "").strip()
    size = (ret.size or "").strip()
    if name and size:
        item = Nomenclature.query.filter_by(name=name, size=size).first()
        if item is not None:
            return item
    if name:
        item = Nomenclature.query.filter_by(name=name).first()
        if item is not None:
            return item

    # Убираем различия регистра, ё/е, дефисов и лишних пробелов. Так карточка
    # находится даже если МП прислал немного иначе оформленное название.
    def key(value):
        return re.sub(r"[^a-zа-я0-9]+", "", (value or "").casefold().replace("ё", "е"))

    name_key = key(name)
    size_key = key(size)
    if name_key:
        candidates = Nomenclature.query
        if size:
            candidates = candidates.filter(Nomenclature.size == size)
        for item in candidates.all():
            if key(item.name) == name_key and (not size_key or key(item.size) == size_key):
                return item
    return None


def _aggregated_lines(lines):
    """Сводит одинаковые товары в одну строку для повторной сверки.

    В перемещении один SKU может лежать в нескольких коробах, а в 1С эти
    строки могут быть объединены. Поэтому ретроспективная сверка сравнивает
    итог по товару, а не порядок/количество строк табличной части.
    """
    grouped = {}
    for line in lines:
        barcode = str(line["barcode"] or "").strip()
        name = str(line["name"] or "").strip()
        key = barcode or name.casefold()
        if not key:
            continue
        row = grouped.setdefault(key, {"barcode": barcode, "name": name, "qty": 0})
        row["qty"] += float(line["qty"] or 0)
    return list(grouped.values())


def _aggregated_receiving_lines(lines):
    """Сводит строки приемки по товару и заказу поставщику.

    Одинаковый SKU может встречаться в одной накладной в разных заказах.
    Для корректировки существующей накладной 1С эти строки нельзя смешивать:
    обработка сначала сопоставляет товар, затем номер заказа. Старые строки
    без заказа по-прежнему сводятся только по товару.
    """
    grouped = {}
    for line in lines:
        barcode = str(line["barcode"] or "").strip()
        name = str(line["name"] or "").strip()
        product_key = barcode or name.casefold()
        if not product_key:
            continue
        order_number = str(line.get("order_number") or "").strip()
        key = (product_key, order_number.casefold())
        initial = {"barcode": barcode, "name": name, "qty": 0}
        if order_number:
            initial["order_number"] = order_number
        row = grouped.setdefault(key, initial)
        row["qty"] += float(line["qty"] or 0)
    return list(grouped.values())


def _receiving_line_order_number(doc, line):
    """Возвращает построчный заказ, а для старых документов — единственный
    общий заказ из шапки. Список из нескольких заказов нельзя приписывать
    каждой строке: такая неоднозначная строка остается без номера, и 1С
    безопасно откажется корректировать ее автоматически."""
    if line.order_number:
        return line.order_number.strip()
    document_order = str(doc.order_number or "").strip()
    if any(separator in document_order for separator in (",", "/", ";")):
        return ""
    return document_order


def _movement_reconciliation_payload(doc):
    lines = _aggregated_lines(
        {
            "barcode": item.nomenclature.barcode,
            "name": item.nomenclature.name,
            "qty": item.qty,
        }
        for movement_line in doc.lines
        for item in movement_line.box.items
    )
    grouped = {(row["barcode"] or row["name"].casefold()): row for row in lines}
    # После «Принято на складе» недовоз физически убирается из коробов.
    # Документ перемещения в 1С, однако, отражает именно отправленное
    # количество. Восстанавливаем его построчно из зафиксированного
    # расхождения, иначе честный недовоз выглядел бы как ошибка обмена.
    for discrepancy in doc.discrepancies:
        item = discrepancy.nomenclature
        key = str(item.barcode or "").strip() or item.name.strip().casefold()
        grouped[key] = {
            "barcode": str(item.barcode or "").strip(),
            "name": item.name,
            "qty": float(discrepancy.expected_qty),
        }
    return {
        "id": doc.id,
        "number": doc.number,
        "lines": list(grouped.values()),
    }


def _receiving_reconciliation_payload(doc):
    return {
        "id": doc.id,
        "number": doc.number,
        "invoice_number": doc.number,
        "lines": _aggregated_receiving_lines(
            {
                "barcode": line.nomenclature.barcode,
                "name": line.nomenclature.name,
                "order_number": _receiving_line_order_number(doc, line),
                "qty": line.qty,
            }
            for line in doc.lines
            # нулевая строка (товар не привезли) в 1С не создается — если
            # отдать ее на сверку, получим «расхождение»: строка есть в WMS и
            # нет в 1С
            if line.qty and line.qty > 0
        ),
    }


def _first_order_number(order_number):
    """Нормализует старые записи, где у возврата сохранилось общее ручное
    поле приемки сразу с несколькими заказами («ВБ-К11/ВБ-К10» или через
    запятую). Новые накладные сохраняют заказ в каждой товарной строке и
    разделяются точно; для старых данных остается безопасный первый номер."""
    if not order_number:
        return order_number
    for sep in ("/", ","):
        if sep in order_number:
            return order_number.split(sep, 1)[0].strip()
    return order_number.strip()


def _supplier_returns_export():
    """Возвраты поставщику из разбраковки приемок (см. receiving.complete) —
    группируем по приемке И номеру заказа в один документ на 1С с
    несколькими строками. Новая форма накладной может содержать позиции из
    разных заказов, а у каждого возврата в 1С должно быть свое основание.
    Возвраты без invoice_number (ручное списание из "Размещения", либо
    разбраковка приемки, не загруженной из файла накладной — см.
    ReceivingDocument.is_from_invoice_import) не выгружаем вовсе: 1С не с
    чем сопоставлять документ поступления, такие возвраты вносятся в 1С
    вручную."""
    returns = (
        SupplierReturn.query.filter(
            SupplierReturn.synced_to_1c_at.is_(None),
            SupplierReturn.invoice_number.isnot(None),
            SupplierReturn.accounting_entered_at.is_(None),
        )
        .order_by(SupplierReturn.receiving_document_id, SupplierReturn.id)
        .all()
    )

    groups = {}
    for ret in returns:
        order_number = _first_order_number(
            ret.order_number
            or (ret.receiving_document.order_number if ret.receiving_document else None)
        )
        groups.setdefault((ret.receiving_document_id, order_number), []).append(ret)

    payloads = []
    for (receiving_document_id, order_number), group in groups.items():
        first = group[0]
        # ИНН поставщика (из справочника Supplier, заполняется при загрузке
        # накладной — см. receiving._find_or_create_supplier) — надежный
        # уникальный идентификатор для поиска контрагента в 1С, в отличие
        # от сравнения по названию: "Наименование" контрагента в 1С часто
        # внутренний короткий алиас, а не то, что написано в накладной,
        # так что текстовое совпадение с supplier_name может не найтись
        # вовсе (см. SyncWMS.bsl НайтиКонтрагентаПоИНН/ПоИмени).
        supplier_inn = None
        if first.receiving_document and first.receiving_document.supplier_ref:
            supplier_inn = first.receiving_document.supplier_ref.inn
        payloads.append(
            {
                "id": receiving_document_id,
                # Новая версия модуля 1С подтверждает именно эти строки. id
                # приемки выше сохранен для совместимости со старым модулем.
                "return_ids": [ret.id for ret in group],
                "invoice_number": first.invoice_number,
                # Номер "Заказа поставщику" из товарной строки накладной
                # (ручное поле используется только для старых файлов) — именно
                # по нему 1С ищет основание для возврата (см.
                # SyncWMS.bsl НайтиЗаказПоставщикуПоНомеру), а не по
                # invoice_number, который относится к документу поступления,
                # а не к заказу поставщику.
                "order_number": order_number or "",
                "supplier": first.supplier_name or "",
                "supplier_inn": supplier_inn or "",
                "warehouse": _warehouse_name_for_1c(first.warehouse),
                "comment": (
                    f"WMS: возврат по приемке {first.invoice_number}, "
                    f"заказ {order_number or 'не указан'}"
                ),
                "lines": [
                    {
                        "barcode": r.nomenclature.barcode,
                        "name": r.nomenclature.name,
                        "qty": r.qty,
                        # Дублируем номер заказа в строке для контроля на
                        # стороне обработки 1С: один расходный документ не
                        # должен случайно объединить возвраты разных заказов.
                        "order_number": order_number or "",
                    }
                    for r in group
                ],
            }
        )
    return payloads


def _movement_corrections_candidates():
    """Уже выгруженные в 1С перемещения (synced_to_1c_at заполнен), состав
    которых потом поменяли — добавили/удалили короб (movement.add_box/
    delete_line) или поправили количество в уже уехавшем коробе (boxes.
    add_item/update_item/move_item/delete_item), см.
    MovementDocument.composition_changed_at. В отличие от корректировки
    приемки, искать документ в 1С приходится не по отдельному реквизиту
    (у перемещения такого нет), а по номеру WMS, который зашит в текст
    "Комментарий" при создании (см. _movement_payload) — см. SyncWMS.bsl
    НайтиПеремещениеПоНомеруWMS."""
    return (
        MovementDocument.query.filter(
            MovementDocument.synced_to_1c_at.isnot(None),
            MovementDocument.composition_changed_at.isnot(None),
        )
        .order_by(MovementDocument.id)
        .all()
    )


def _movement_corrections_export():
    """Полный актуальный состав документа (не дельта) — 1С проще целиком
    пересобрать табличную часть под этот список (см. SyncWMS.bsl
    СкорректироватьПеремещение), чем разбирать построчные диффы."""
    payloads = []
    for doc in _movement_corrections_candidates():
        lines = []
        for line in doc.lines:
            for item in line.box.items:
                lines.append(
                    {
                        "barcode": item.nomenclature.barcode,
                        "name": item.nomenclature.name,
                        "qty": item.qty,
                    }
                )
        payloads.append(
            {
                "id": doc.id,
                "number": doc.number,
                "lines": lines,
            }
        )
    return payloads


def _receiving_adjustments_export():
    """Приемки из накладной (см. is_from_invoice_import), где пересчет уже
    завершен (пересчет меняет qty только в статусах draft/recounting — см.
    receiving.confirm_line — значит после них цифры больше не изменятся) и
    есть расхождение хотя бы по одной строке (qty != expected_qty) — 1С
    должна поправить "Количество" в уже заведенной приходной накладной под
    фактически принятое (см. SyncWMS.bsl СкорректироватьПриемку). Если
    накладная проведена, обработка перепроводит ее после корректировки.

    Еще не выгруженные — recount_synced_to_1c_at пусто; выгружаем ЦЕЛИКОМ
    актуальные qty по всем строкам документа (не только расходящимся) —
    проще сопоставить в 1С один раз, чем помнить, какие строки уже
    поправлены."""
    payloads = []
    for doc, _diff_lines in _receiving_adjustments_candidates():
        # Одна номенклатура может быть принята несколькими строками/коробами.
        # Суммируем ее внутри одного заказа, но сохраняем отдельные строки для
        # разных заказов (например, заказ 45: 3+45=48, заказ 46: отдельно).
        lines = _aggregated_receiving_lines(
            {
                "barcode": line.nomenclature.barcode,
                "name": line.nomenclature.name,
                "order_number": _receiving_line_order_number(doc, line),
                "qty": line.qty,
            }
            for line in doc.lines.all()
            if line.qty and line.qty > 0
        )
        payloads.append(
            {
                "id": doc.id,
                "invoice_number": doc.number,
                "lines": lines,
            }
        )
    return payloads


def _receiving_adjustments_candidates():
    """(doc, diff_lines) для документов, которые реально попадут в
    _receiving_adjustments_export — используется и там, и в списке очереди
    выгрузки (pending()), чтобы список на экране совпадал с тем, что
    отправится в 1С."""
    documents = (
        ReceivingDocument.query.filter(
            ReceivingDocument.invoice_file_name.isnot(None),
            ReceivingDocument.status.in_(("sorting", "completed")),
            ReceivingDocument.recount_synced_to_1c_at.is_(None),
            ReceivingDocument.accounting_entered_at.is_(None),
        )
        .order_by(ReceivingDocument.id)
        .all()
    )
    result = []
    for doc in documents:
        # Строки с нулем (товар совсем не привезли) в 1С не создаются и не
        # правятся — расхождением для 1С они не считаются.
        diff_lines = [
            line for line in doc.lines.all()
            if line.expected_qty is not None and line.qty > 0 and line.qty != line.expected_qty
        ]
        if diff_lines:
            result.append((doc, diff_lines))
    return result


@bp.route("/api/reconciliation")
def reconciliation():
    """Отдает актуальный состав уже существующих документов для сверки.

    В отличие от /api/export этот метод ничего не создает и не меняет в
    1С. Внешняя обработка находит ранее созданные документы, читает их
    текущий состав и возвращает сравнение через обычный export/confirm.
    """
    if not _check_token():
        return jsonify({"ok": False, "error": "Неверный или отсутствующий токен"}), 401

    today = datetime.utcnow().date()
    try:
        date_from = datetime.strptime(
            request.args.get("date_from") or (today - timedelta(days=30)).isoformat(),
            "%Y-%m-%d",
        ).date()
        date_to = datetime.strptime(
            request.args.get("date_to") or today.isoformat(), "%Y-%m-%d"
        ).date()
    except ValueError:
        return jsonify({"ok": False, "error": "Даты должны иметь формат ГГГГ-ММ-ДД"}), 400
    if date_from > date_to:
        return jsonify({"ok": False, "error": "Дата начала позже даты окончания"}), 400

    period_start = datetime.combine(date_from, time.min)
    # Верхняя граница исключающая: так дата «по» входит целиком, включая
    # документы, завершенные в 23:59:59.
    period_end = datetime.combine(date_to + timedelta(days=1), time.min)
    movement_date = func.coalesce(MovementDocument.completed_at, MovementDocument.created_at)
    receiving_date = func.coalesce(ReceivingDocument.completed_at, ReceivingDocument.created_at)

    movements = (
        MovementDocument.query.filter(
            MovementDocument.synced_to_1c_at.isnot(None),
            movement_date >= period_start,
            movement_date < period_end,
        )
        .order_by(MovementDocument.id)
        .all()
    )
    receivings = (
        ReceivingDocument.query.filter(
            ReceivingDocument.invoice_file_name.isnot(None),
            ReceivingDocument.status.in_(("sorting", "completed")),
            receiving_date >= period_start,
            receiving_date < period_end,
        )
        .order_by(ReceivingDocument.id)
        .all()
    )
    return jsonify(
        {
            "ok": True,
            "period": {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
            "movements": [_movement_reconciliation_payload(doc) for doc in movements],
            "receivings": [_receiving_reconciliation_payload(doc) for doc in receivings],
        }
    )


@bp.route("/api/stock")
def stock():
    """Текущий физический остаток по товарам на складах «Основной» и «Склад №2
    (Шоссейная 167)» — ровно то, что показывает «Номенклатура»: короба +
    неразмещенный остаток (см. nomenclature._stock_by_item_and_warehouse).
    Склады-города маркетплейсов сюда не входят — это уже отгрузка.

    Только чтение, тот же токен, что у обмена с 1С. Нужен внешним отчетам
    (Woronka: «Товарный баланс», «Остатки»), чтобы не брать завышенный остаток
    из 1С, куда отгрузки попадают черновиками."""
    if not _check_token():
        return jsonify({"ok": False, "error": "Неверный или отсутствующий токен"}), 401
    from ..models import Nomenclature
    from .nomenclature import _stock_by_item_and_warehouse, _stock_warehouses

    warehouses = _stock_warehouses()
    names = {wh.id: wh.name for wh in warehouses}
    qty = _stock_by_item_and_warehouse(warehouse_ids=list(names))
    items = {
        i.id: i
        for i in Nomenclature.query.filter(
            Nomenclature.id.in_({nid for nid, _ in qty})
        ).all()
    } if qty else {}
    lines = []
    for (nid, wid), q in sorted(qty.items()):
        item = items.get(nid)
        if item is None or not q:
            continue
        lines.append(
            {
                "barcode": item.barcode,
                "barcode2": item.barcode2,
                "sku": item.sku,
                "name": item.name,
                "size": item.size,
                "warehouse": names[wid],
                "qty": float(q),
            }
        )
    return jsonify(
        {
            "ok": True,
            "at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            "warehouses": [wh.name for wh in warehouses],
            "lines": lines,
        }
    )


@bp.route("/api/movements-in-transit")
def movements_in_transit():
    """Перемещения на склады маркетплейсов, еще не принятые там: собранные
    (короба по WMS уже числятся на складе-городе МП, поэтому в /api/stock их
    нет) — с этапом «waiting» (ждет заявки на МП / ожидает транспорт: товар
    физически еще у нас) или «in_transit» («В пути»: транспорт забрал, см.
    MovementDocument.transit_status_label). Состав — по коробам документа,
    как total_item_qty. Перемещения между нашими складами сюда не входят — их
    короба уже в остатке склада назначения.

    Только чтение, токен обмена с 1С. ?days=N — документы, собранные за
    последние N дней (по умолчанию 120), чтобы старые незакрытые приемкой
    документы не висели вечно. Нужен Woronka («Товарный баланс»: «в поставках
    до WB/Ozon»)."""
    if not _check_token():
        return jsonify({"ok": False, "error": "Неверный или отсутствующий токен"}), 401
    from ..models import BoxItem, MovementLine, Nomenclature, Warehouse

    try:
        days = max(1, min(int(request.args.get("days", 120)), 730))
    except ValueError:
        days = 120
    since = datetime.utcnow() - timedelta(days=days)
    docs = (
        MovementDocument.query.join(Warehouse, MovementDocument.to_warehouse_id == Warehouse.id)
        .filter(
            MovementDocument.status == "completed",
            MovementDocument.received_at.is_(None),
            Warehouse.marketplace.isnot(None),
            db.func.coalesce(MovementDocument.completed_at, MovementDocument.created_at) >= since,
        )
        .order_by(MovementDocument.id)
        .all()
    )
    qty_by_doc = {}
    if docs:
        rows = (
            db.session.query(MovementLine.document_id, BoxItem.nomenclature_id, func.sum(BoxItem.qty))
            .join(BoxItem, BoxItem.box_id == MovementLine.box_id)
            .filter(MovementLine.document_id.in_([d.id for d in docs]))
            .group_by(MovementLine.document_id, BoxItem.nomenclature_id)
            .all()
        )
        for doc_id, nid, q in rows:
            qty_by_doc.setdefault(doc_id, {})[nid] = (q or 0)
    item_ids = {nid for by in qty_by_doc.values() for nid in by}
    items = {i.id: i for i in Nomenclature.query.filter(Nomenclature.id.in_(item_ids)).all()} if item_ids else {}

    def iso(value):
        return value.isoformat(timespec="seconds") + "Z" if value else None

    documents = []
    for doc in docs:
        lines = []
        for nid, q in sorted(qty_by_doc.get(doc.id, {}).items()):
            item = items.get(nid)
            if item is None or not q:
                continue
            lines.append({"barcode": item.barcode, "barcode2": item.barcode2, "sku": item.sku,
                          "name": item.name, "qty": float(q)})
        documents.append(
            {
                "number": doc.number,
                "stage": "in_transit" if doc.shipped_at is not None else "waiting",
                "status": doc.transit_status_label(),
                "marketplace": doc.to_warehouse.marketplace,
                "from_warehouse": doc.from_warehouse.name,
                "to_warehouse": doc.to_warehouse.name,
                "request_number": doc.marketplace_request_number,
                "completed_at": iso(doc.completed_at),
                "shipped_at": iso(doc.shipped_at),
                "delivery_slot_date": doc.delivery_slot_date.isoformat() if doc.delivery_slot_date else None,
                "lines": lines,
            }
        )
    return jsonify({"ok": True, "at": iso(datetime.utcnow()), "days": days, "documents": documents})


def _check_header_token():
    """Токен обмена — только заголовком и через compare_digest (новые методы)."""
    token, expected = request.headers.get("X-1C-Token") or "", _get_token() or ""
    return bool(expected) and hmac.compare_digest(token.encode(), expected.encode())


def _api_time(value):
    return value.isoformat(timespec="seconds") + "Z" if value else None


def _api_items(rows):
    """Состав короба или строки листа для внешнего чтения."""
    return [
        {"barcode": r.nomenclature.barcode, "barcode2": r.nomenclature.barcode2, "sku": r.nomenclature.sku,
         "name": r.nomenclature.name, "size": r.nomenclature.size, "qty": float(r.qty or 0)}
        for r in rows
    ]


def _api_found(key, rows):
    return jsonify({"ok": True, "at": _api_time(datetime.utcnow()), key: rows})


API_FORBIDDEN = ({"ok": False, "error": "Неверный или отсутствующий токен"}, 401)
API_NO_QUERY = ({"ok": False, "error": "Не указано, что искать"}, 400)


@bp.route("/api/movements")
def api_movements():
    """Перемещения по номеру WMS (PER-…) или № заявки на маркетплейс (?q=, точное
    совпадение) — с составом КАЖДОГО короба и расхождениями приемки. Только
    чтение, токен обмена с 1С. Нужен Woronka: ИИ-логист разбирает расхождения
    поставок без входа в WMS через браузер."""
    if not _check_header_token():
        return API_FORBIDDEN
    q = request.args.get("q", "").strip()
    if not q:
        return API_NO_QUERY
    docs = (
        MovementDocument.query.filter(
            db.or_(MovementDocument.number == q.upper(), MovementDocument.marketplace_request_number == q)
        )
        .order_by(MovementDocument.id)
        .limit(20)
        .all()
    )
    rows = []
    for doc in docs:
        rows.append(
            {
                "number": doc.number,
                "status": doc.status,
                "merged_into": doc.merged_into.number if doc.merged_into else None,
                "request_number": doc.marketplace_request_number,
                "from_warehouse": doc.from_warehouse.name,
                "to_warehouse": doc.to_warehouse.name,
                "created_at": _api_time(doc.created_at),
                "completed_at": _api_time(doc.completed_at),
                "shipped_at": _api_time(doc.shipped_at),
                "received_at": _api_time(doc.received_at),
                "composition_changed_at": _api_time(doc.composition_changed_at),
                "sent_qty": float(doc.total_sent_qty() or 0),
                "received_qty": float(doc.total_received_qty() or 0) if doc.received_at else None,
                "boxes": [
                    {
                        "number": line.box.box_number,
                        "from_cell": line.from_cell.code if line.from_cell else None,
                        "scanned_at": _api_time(line.scanned_at),
                        "not_delivered": bool(line.not_delivered),
                        "items": _api_items(line.box.items),
                    }
                    for line in doc.lines
                ],
                "discrepancies": [
                    {"barcode": d.nomenclature.barcode, "name": d.nomenclature.name,
                     "sent": float(d.expected_qty), "received": float(d.received_qty)}
                    for d in doc.discrepancies
                ],
            }
        )
    return _api_found("movements", rows)


@bp.route("/api/boxes")
def api_boxes():
    """Короба по номеру (?number=) или по штрихкоду товара (?barcode=): склад,
    место, состав, в каких перемещениях были; по товару — еще и неразмещенный
    остаток. То же, что «Поиск товара» и карточка короба. Только чтение, токен
    обмена с 1С."""
    if not _check_header_token():
        return API_FORBIDDEN
    from ..models import Box, BoxItem, MovementLine, UnplacedStock

    number, barcode = request.args.get("number", "").strip(), request.args.get("barcode", "").strip()
    item, unplaced, boxes, total = None, [], [], 0
    if number:
        box = Box.find_by_scanned_code(number.upper())
        boxes, total = ([box], 1) if box else ([], 0)
    elif barcode:
        item = Nomenclature.find_by_barcode(barcode)
        if item is not None:
            query = Box.query.join(BoxItem, BoxItem.box_id == Box.id).filter(
                BoxItem.nomenclature_id == item.id, BoxItem.qty > 0
            )
            total = query.distinct().count()
            boxes = query.distinct().order_by(Box.id.desc()).limit(API_MAX_BOXES).all()
            unplaced = UnplacedStock.query.filter_by(nomenclature_id=item.id).filter(UnplacedStock.qty != 0).all()
    else:
        return API_NO_QUERY
    trips = {}
    if boxes:
        for box_id, doc_number in (
            db.session.query(MovementLine.box_id, MovementDocument.number)
            .join(MovementDocument, MovementDocument.id == MovementLine.document_id)
            .filter(MovementLine.box_id.in_([b.id for b in boxes]))
            .order_by(MovementDocument.id)
        ):
            trips.setdefault(box_id, []).append(doc_number)
    return jsonify(
        {
            "ok": True,
            "at": _api_time(datetime.utcnow()),
            "found": bool(boxes or item),
            "total": total,
            "boxes": [
                {
                    "number": b.box_number,
                    "warehouse": b.warehouse.name,
                    "place": b.location_label(),
                    "created_at": _api_time(b.created_at),
                    "arrived_at": _api_time(b.warehouse_arrived_at),
                    "last_scanned_at": _api_time(b.last_scanned_at),
                    "movements": trips.get(b.id, []),
                    "items": _api_items(b.items),
                }
                for b in boxes
            ],
            "unplaced": [{"warehouse": u.warehouse.name, "qty": float(u.qty)} for u in unplaced],
        }
    )


@bp.route("/api/inventories")
def api_inventories():
    """Инвентаризации: без параметров — последние завершенные (?days=, по
    умолчанию 60) без состава; ?number=INV-… — лист целиком: посчитано по товарам
    и отсканированные короба. Только чтение, токен обмена с 1С."""
    if not _check_header_token():
        return API_FORBIDDEN
    number = request.args.get("number", "").strip().upper()
    query = InventoryDocument.query
    if number:
        docs = query.filter_by(number=number).all()
    else:
        try:
            days = max(1, min(int(request.args.get("days", 60)), 730))
        except ValueError:
            days = 60
        docs = (
            query.filter(
                InventoryDocument.status == "completed",
                InventoryDocument.completed_at >= datetime.utcnow() - timedelta(days=days),
            )
            .order_by(InventoryDocument.id.desc())
            .limit(500)
            .all()
        )
    rows = []
    for doc in docs:
        place = doc.cell or doc.zone
        row = {
            "number": doc.number,
            "status": doc.status,
            "warehouse": doc.warehouse.name,
            "place": place.code if place else None,
            "completed_at": _api_time(doc.completed_at),
            "qty": float(doc.total_qty() or 0),
        }
        if number:
            row["lines"] = _api_items(doc.lines)
            row["boxes"] = [s.box.box_number for s in doc.scanned_boxes]
        rows.append(row)
    return _api_found("inventories", rows)


def _acceptance_payloads(docs):
    """Перемещения на МП: отправлено и принято по товарам. blocked — почему
    приемку нельзя записать или поправить через обмен. Состав читаем одним
    запросом на пачку: за 90 дней здесь больше тысячи перемещений."""
    from ..models import BoxItem, MovementLine, MovementReceiptDiscrepancy
    from .movement import external_receipt_block

    sent, kept, returned = {}, {}, set()
    fixed = {}
    for start in range(0, len(docs), 500):
        ids = [d.id for d in docs[start:start + 500]]
        for doc_id, not_delivered, nid, qty in (
            db.session.query(MovementLine.document_id, MovementLine.not_delivered, BoxItem.nomenclature_id,
                             func.sum(BoxItem.qty))
            .join(BoxItem, BoxItem.box_id == MovementLine.box_id)
            .filter(MovementLine.document_id.in_(ids))
            .group_by(MovementLine.document_id, MovementLine.not_delivered, BoxItem.nomenclature_id)
        ):
            total = sent.setdefault(doc_id, {})
            total[nid] = total.get(nid, 0) + (qty or 0)
            if not_delivered:
                returned.add(doc_id)
            else:
                part = kept.setdefault(doc_id, {})
                part[nid] = part.get(nid, 0) + (qty or 0)
        for d in MovementReceiptDiscrepancy.query.filter(MovementReceiptDiscrepancy.document_id.in_(ids)):
            fixed.setdefault(d.document_id, {})[d.nomenclature_id] = d.received_qty
    names, wanted = {}, sorted({nid for part in (sent, fixed) for by in part.values() for nid in by})
    for start in range(0, len(wanted), 500):
        names.update({n.id: n for n in Nomenclature.query.filter(Nomenclature.id.in_(wanted[start:start + 500]))})
    rows = []
    for doc in docs:
        out = sent.get(doc.id, {})
        got = {**kept.get(doc.id, {}), **fixed.get(doc.id, {})} if doc.received_at else {}
        rows.append({
            "number": doc.number,
            "request_number": (doc.marketplace_request_number or "").strip(),
            "marketplace": doc.to_warehouse.marketplace,
            "from_warehouse": doc.from_warehouse.name,
            "to_warehouse": doc.to_warehouse.name,
            "completed_at": _api_time(doc.completed_at),
            "shipped_at": _api_time(doc.shipped_at),
            "received_at": _api_time(doc.received_at),
            "source": doc.receipt_source,
            "blocked": external_receipt_block(doc, got, doc.id in returned),
            "lines": [
                {"barcode": names[nid].barcode, "barcode2": names[nid].barcode2, "name": names[nid].name,
                 "sent": float(out.get(nid, 0)), "received": float(got.get(nid, 0)) if doc.received_at else None}
                for nid in sorted(set(out) | set(got)) if nid in names
            ],
        })
    return rows


@bp.route("/api/acceptances")
def api_acceptances():
    """Перемещения на склады МП с номером заявки за ?days= (по умолчанию 90, по
    завершению сборки): отправлено и принято по каждому товару. Только чтение.
    Нужен Воронке: сверить приемку WMS с проведенной приемкой в 1С."""
    if not _check_header_token():
        return API_FORBIDDEN
    try:
        days = max(1, min(int(request.args.get("days", 90)), 365))
    except ValueError:
        days = 90
    docs = (
        MovementDocument.query.join(Warehouse, MovementDocument.to_warehouse_id == Warehouse.id)
        .filter(
            MovementDocument.status == "completed",
            Warehouse.marketplace.isnot(None),
            func.coalesce(MovementDocument.marketplace_request_number, "") != "",
            ~MovementDocument.marketplace_return_movements.any(),
            func.coalesce(MovementDocument.completed_at, MovementDocument.created_at)
            >= datetime.utcnow() - timedelta(days=days),
        )
        .order_by(MovementDocument.id)
        .all()
    )
    return _api_found("documents", _acceptance_payloads(docs))


def _acceptance_seen(data):
    """Перемещение из запроса, если с момента чтения приемка не изменилась:
    seen — «принято», которое видела Воронка (null — не принято). Возвращает
    (документ, ответ с ошибкой)."""
    from .movement import received_qty_by_nomenclature

    doc = MovementDocument.query.filter_by(number=str(data.get("number") or "").strip().upper()).first()
    if doc is None or doc.to_warehouse.marketplace is None:
        return None, ({"ok": False, "error": "Перемещение на маркетплейс не найдено"}, 404)
    now = sum(received_qty_by_nomenclature(doc).values()) if doc.received_at else None
    seen = data.get("seen")
    if (now is None) != (seen is None) or (now is not None and abs(now - float(seen)) > 1e-6):
        return None, ({"ok": False, "error": "Приемку изменили после проверки, проверьте заново"}, 409)
    return doc, None


def _acceptance_request():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("seen"), (int, float, type(None))):
        return None, API_NO_QUERY
    return data, None


@bp.route("/api/acceptance", methods=["POST"])
def api_acceptance_save():
    """Записать приемку МП: {number: "PER-…", request_number, seen, lines:
    [{barcode, qty}]} — принято по каждому товару, остальное считается
    непринятым. Повтор с другими количествами заменяет прежнюю приемку.
    Состав коробов и отгрузка в 1С не меняются."""
    if not _check_header_token():
        return API_FORBIDDEN
    from .movement import ExternalReceiptError, apply_external_receipt

    data, error = _acceptance_request()
    if error:
        return error
    lines = data.get("lines")
    if not isinstance(lines, list) or not lines:
        return API_NO_QUERY
    doc, error = _acceptance_seen(data)
    if error:
        return error
    if str(data.get("request_number") or "").strip() != (doc.marketplace_request_number or "").strip():
        return {"ok": False, "error": "У перемещения в WMS другой номер заявки"}, 409
    received, unknown = {}, []
    for line in lines:
        code, qty = (str(line.get("barcode") or "").strip(), line.get("qty")) if isinstance(line, dict) else ("", None)
        if isinstance(qty, bool) or not isinstance(qty, (int, float)) or not 0 <= qty < 1_000_000:
            return {"ok": False, "error": f"Неверное количество у штрихкода {code or '—'}"}, 400
        item = Nomenclature.find_by_barcode(code) if code else None
        if item is None:
            unknown.append(code or "—")
            continue
        received[item.id] = received.get(item.id, 0) + qty
    if unknown:
        return {"ok": False, "error": "В WMS нет товаров со штрихкодами: " + ", ".join(unknown[:10])}, 422
    try:
        apply_external_receipt(doc, received)
    except ExternalReceiptError as exc:
        db.session.rollback()
        return {"ok": False, "error": str(exc)}, 409
    current_app.logger.warning("Приемка %s записана через обмен (Воронка): %s", doc.number, doc.received_qty_snapshot)
    return jsonify({"ok": True, "document": _acceptance_payloads([doc])[0]})


@bp.route("/api/acceptance/cancel", methods=["POST"])
def api_acceptance_cancel():
    """Снять приемку, которую записала Воронка: {number, seen}."""
    if not _check_header_token():
        return API_FORBIDDEN
    from .movement import ExternalReceiptError, cancel_external_receipt

    data, error = _acceptance_request()
    if error:
        return error
    doc, error = _acceptance_seen(data)
    if error:
        return error
    try:
        cancel_external_receipt(doc)
    except ExternalReceiptError as exc:
        db.session.rollback()
        return {"ok": False, "error": str(exc)}, 409
    current_app.logger.warning("Приемка %s снята через обмен (Воронка)", doc.number)
    return jsonify({"ok": True, "document": _acceptance_payloads([doc])[0]})


@bp.route("/api/export")
def export():
    """Отдает документы, готовые к переносу в 1С: перемещение — только когда
    в WMS дошло до статуса "Создана заявка" (сохранен номер заявки и
    заполнен marketplace_request_created_at) — на сборке/собрано еще рано,
    а ждать "Отгружено" (кнопка
    "Принято на складе", doc.received_at) не нужно: как только заявка на
    маркетплейс создана, документ уже достаточно определен для 1С.
    Инвентаризация — завершенные. Уже выгруженные (synced_to_1c_at заполнен)
    не отдаются повторно — 1С подтверждает получение через export/confirm.
    Перемещения, которые бухгалтер уже отметил галочкой "внесено в 1С"
    вручную (accounting_entered_at заполнен), тоже не отдаются — он ведет их
    отдельно и повторный автоматический перенос задвоил бы документ."""
    if not _check_token():
        return jsonify({"ok": False, "error": "Неверный или отсутствующий токен"}), 401

    movements = _pending_movements_query().order_by(MovementDocument.id).all()
    inventories = _pending_inventories_query().order_by(InventoryDocument.id).all()
    # Возвраты, уже собранные в обычный документ перемещения, идут в его
    # составе. Отдельно отдаем только старые/несвязанные строки, чтобы 1С не
    # получила один и тот же возврат дважды.
    return_movements = MarketplaceReturnMovement.query.filter(
        MarketplaceReturnMovement.document_id.is_(None),
        MarketplaceReturnMovement.synced_to_1c_at.is_(None),
    ).order_by(MarketplaceReturnMovement.id).all()

    return jsonify(
        {
            "ok": True,
            "movements": [_movement_payload(d) for d in movements],
            "inventories": [_inventory_payload(d) for d in inventories],
            "supplier_returns": _supplier_returns_export(),
            "receiving_adjustments": _receiving_adjustments_export(),
            "movement_corrections": _movement_corrections_export(),
            "marketplace_return_movements": [
                _marketplace_return_movement_payload(item) for item in return_movements
            ],
        }
    )


@bp.route("/api/export/confirm", methods=["POST"])
def export_confirm():
    """1С вызывает это после того, как реально создала у себя документы —
    подтвержденные номера помечаются выгруженными и больше не попадут в
    /api/export. Без этого шага повторное нажатие "Синхронизировать"
    задвоило бы документы в 1С."""
    if not _check_token():
        return jsonify({"ok": False, "error": "Неверный или отсутствующий токен"}), 401

    data = request.get_json(silent=True) or {}
    movement_ids = data.get("movement_ids") or []
    inventory_ids = data.get("inventory_ids") or []
    supplier_return_ids = data.get("supplier_return_ids") or []
    supplier_return_ids_are_rows = bool(data.get("supplier_return_ids_are_rows"))
    receiving_adjustment_ids = data.get("receiving_adjustment_ids") or []
    # {str(movement_id): "текст предупреждения"} — часть строк документа не
    # сопоставилась с номенклатурой в 1С и была пропущена (см. SyncWMS.bsl
    # СоздатьПеремещениеТоваров); документ при этом всё равно создан и
    # подтвержден, только не полностью — показываем "!" в списке.
    movement_warnings = data.get("movement_warnings") or {}

    # 1С может вернуть фактически записанные количества строк. Сохраняем
    # только расхождения; повторная сверка полностью заменяет результат по
    # документу, поэтому старое предупреждение не остается висеть.
    quantity_checks = data.get("quantity_checks") or []
    checked_documents = {}
    quantity_mismatches = 0
    for check in quantity_checks:
        document_type = str(check.get("document_type") or "movement")[:30]
        document_id = int(check.get("document_id") or 0)
        if not document_id:
            continue
        key = (document_type, document_id)
        if key not in checked_documents:
            # Документ, который уже перенесли "в архив" вручную (см.
            # reports.dismiss_one_c_quantity_check — например, тестовый
            # документ, который никогда не сверится правильно), не должен
            # выныривать в основном списке при каждой следующей сверке:
            # запоминаем отметку архива ПЕРЕД удалением старых строк и
            # переносим её на новые строки этого же документа ниже.
            dismissed_at = (
                OneCQuantityCheck.query.filter_by(
                    document_type=document_type, document_id=document_id
                )
                .filter(OneCQuantityCheck.dismissed_at.isnot(None))
                .with_entities(OneCQuantityCheck.dismissed_at)
                .first()
            )
            checked_documents[key] = dismissed_at[0] if dismissed_at else None
            OneCQuantityCheck.query.filter_by(
                document_type=document_type, document_id=document_id
            ).delete(synchronize_session=False)
        wms_qty = float(check.get("wms_qty") or 0)
        one_c_qty = float(check.get("one_c_qty") or 0)
        _apply_shortage_adjustment_from_1c(check)
        if abs(wms_qty - one_c_qty) < 0.000001:
            continue
        db.session.add(
            OneCQuantityCheck(
                document_type=document_type,
                document_id=document_id,
                document_number=str(check.get("document_number") or document_id),
                barcode=str(check.get("barcode") or "") or None,
                item_name=str(check.get("name") or "") or None,
                wms_qty=wms_qty,
                one_c_qty=one_c_qty,
                dismissed_at=checked_documents[key],
            )
        )
        quantity_mismatches += 1

    now = datetime.utcnow()
    confirmed_movements = (
        MovementDocument.query.filter(
            MovementDocument.id.in_(movement_ids), MovementDocument.synced_to_1c_at.is_(None)
        ).all()
    )
    for doc in confirmed_movements:
        doc.synced_to_1c_at = now
        if doc.accounting_entered_at is None:
            doc.accounting_entered_at = now
        doc.sync_warning = movement_warnings.get(str(doc.id))
        for return_movement in doc.marketplace_return_movements:
            if return_movement.synced_to_1c_at is None:
                return_movement.synced_to_1c_at = now

    confirmed_inventories = (
        InventoryDocument.query.filter(
            InventoryDocument.id.in_(inventory_ids), InventoryDocument.synced_to_1c_at.is_(None)
        ).all()
    )
    for doc in confirmed_inventories:
        doc.synced_to_1c_at = now

    # Новый модуль 1С возвращает id конкретных строк SupplierReturn: одна
    # приемка теперь может породить несколько документов по разным заказам.
    # Без флага поддерживаем старый модуль, присылавший id приемки.
    return_id_column = (
        SupplierReturn.id
        if supplier_return_ids_are_rows
        else SupplierReturn.receiving_document_id
    )
    confirmed_returns = SupplierReturn.query.filter(
        return_id_column.in_(supplier_return_ids),
        SupplierReturn.synced_to_1c_at.is_(None),
    ).all()
    for ret in confirmed_returns:
        ret.synced_to_1c_at = now

    # id здесь — id приемки (см. _receiving_adjustments_export), а не строк.
    # 1С присылает сюда только те id, которые реально поправила — если
    # накладная уже проведена (см. SyncWMS.bsl СкорректироватьПриемку),
    # документ остается в ошибках 1С и НЕ попадает в этот список, поэтому
    # WMS продолжит присылать его на каждой синхронизации, пока бухгалтер
    # не поправит накладную вручную и корректировка не пройдет успешно.
    confirmed_receiving_adjustments = (
        ReceivingDocument.query.filter(
            ReceivingDocument.id.in_(receiving_adjustment_ids),
            ReceivingDocument.recount_synced_to_1c_at.is_(None),
        ).all()
    )
    for doc in confirmed_receiving_adjustments:
        doc.recount_synced_to_1c_at = now

    # id здесь — id перемещения (см. _movement_corrections_export). Сбрасываем
    # только composition_changed_at — само перемещение уже выгружено раньше
    # (synced_to_1c_at не трогаем), просто состав в 1С теперь снова
    # актуальный. Если 1С не смогла поправить документ (например, он уже
    # проведен — см. SyncWMS.bsl СкорректироватьПеремещение), она не пришлет
    # его id сюда, и WMS продолжит предлагать коррекцию на каждой
    # синхронизации.
    movement_correction_ids = data.get("movement_correction_ids") or []
    confirmed_movement_corrections = (
        MovementDocument.query.filter(
            MovementDocument.id.in_(movement_correction_ids),
            MovementDocument.composition_changed_at.isnot(None),
        ).all()
    )
    for doc in confirmed_movement_corrections:
        doc.composition_changed_at = None

    marketplace_return_movement_ids = data.get("marketplace_return_movement_ids") or []
    confirmed_marketplace_return_movements = MarketplaceReturnMovement.query.filter(
        MarketplaceReturnMovement.id.in_(marketplace_return_movement_ids),
        MarketplaceReturnMovement.synced_to_1c_at.is_(None),
    ).all()
    for item in confirmed_marketplace_return_movements:
        item.synced_to_1c_at = now

    db.session.commit()
    return jsonify(
        {
            "ok": True,
            "confirmed": {
                "movements": len(confirmed_movements),
                "inventories": len(confirmed_inventories),
                "supplier_returns": len(confirmed_returns),
                "receiving_adjustments": len(confirmed_receiving_adjustments),
                "movement_corrections": len(confirmed_movement_corrections),
                "quantity_mismatches": quantity_mismatches,
                "marketplace_return_movements": len(confirmed_marketplace_return_movements),
            },
        }
    )


@bp.route("/pending")
def pending():
    """Полные списки того, что ждет выгрузки в 1С (см. настройки — там
    только счетчики), с возможностью убрать конкретный документ из очереди
    вручную (см. toggle_* ниже) — например, если бухгалтер уже внес его в
    1С сам, минуя автоматическую синхронизацию."""
    guard = _admin_required()
    if guard:
        return guard

    movements = _pending_movements_query().order_by(MovementDocument.completed_at.desc()).all()
    inventories = _pending_inventories_query().order_by(InventoryDocument.completed_at.desc()).all()
    receiving_adjustments = _receiving_adjustments_candidates()
    supplier_return_groups = _supplier_returns_export()
    movement_corrections = _movement_corrections_candidates()
    marketplace_return_movements = MarketplaceReturnMovement.query.filter(
        MarketplaceReturnMovement.document_id.is_(None),
        MarketplaceReturnMovement.synced_to_1c_at.is_(None),
    ).order_by(MarketplaceReturnMovement.created_at.desc()).all()

    return render_template(
        "integration_1c/pending.html",
        movements=movements,
        inventories=inventories,
        receiving_adjustments=receiving_adjustments,
        supplier_return_groups=supplier_return_groups,
        movement_corrections=movement_corrections,
        marketplace_return_movements=marketplace_return_movements,
    )


@bp.route("/pending/movement/<int:doc_id>/toggle", methods=["POST"])
def toggle_movement(doc_id):
    guard = _admin_required()
    if guard:
        return guard

    doc = MovementDocument.query.get_or_404(doc_id)
    doc.accounting_entered_at = None if doc.accounting_entered_at else datetime.utcnow()
    db.session.commit()
    if doc.accounting_entered_at:
        flash(f"Перемещение {doc.number} убрано из очереди выгрузки в 1С", "success")
    else:
        flash(f"Перемещение {doc.number} возвращено в очередь выгрузки", "success")
    return redirect(url_for("integration_1c.pending"))


@bp.route("/pending/inventory/<int:doc_id>/toggle", methods=["POST"])
def toggle_inventory(doc_id):
    guard = _admin_required()
    if guard:
        return guard

    doc = InventoryDocument.query.get_or_404(doc_id)
    doc.accounting_entered_at = None if doc.accounting_entered_at else datetime.utcnow()
    db.session.commit()
    if doc.accounting_entered_at:
        flash(f"Инвентаризация {doc.number} убрана из очереди выгрузки в 1С", "success")
    else:
        flash(f"Инвентаризация {doc.number} возвращена в очередь выгрузки", "success")
    return redirect(url_for("integration_1c.pending"))


@bp.route("/pending/receiving-adjustment/<int:doc_id>/toggle", methods=["POST"])
def toggle_receiving_adjustment(doc_id):
    guard = _admin_required()
    if guard:
        return guard

    doc = ReceivingDocument.query.get_or_404(doc_id)
    doc.accounting_entered_at = None if doc.accounting_entered_at else datetime.utcnow()
    db.session.commit()
    if doc.accounting_entered_at:
        flash(f"Корректировка по приемке {doc.number} убрана из очереди выгрузки в 1С", "success")
    else:
        flash(f"Корректировка по приемке {doc.number} возвращена в очередь выгрузки", "success")
    return redirect(url_for("integration_1c.pending"))


@bp.route("/pending/receiving-adjustments/exclude", methods=["POST"])
def exclude_receiving_adjustments():
    """Групповое исключение выбранных корректировок приходных накладных."""
    guard = _admin_required()
    if guard:
        return guard

    selected_ids = {
        value
        for value in (request.form.getlist("doc_ids") or [])
        if str(value).isdigit()
    }
    if not selected_ids:
        flash("Выберите хотя бы одну измененную накладную", "danger")
        return redirect(url_for("integration_1c.pending"))

    # Исключаем только документы, которые действительно находятся в очереди
    # корректировок сейчас. Так подмена id в POST не затронет другие приемки.
    pending_by_id = {
        str(doc.id): doc for doc, _diff_lines in _receiving_adjustments_candidates()
    }
    selected_documents = [
        pending_by_id[doc_id] for doc_id in selected_ids if doc_id in pending_by_id
    ]
    if not selected_documents:
        flash("Выбранные накладные уже отсутствуют в очереди выгрузки", "danger")
        return redirect(url_for("integration_1c.pending"))

    excluded_at = datetime.utcnow()
    for doc in selected_documents:
        doc.accounting_entered_at = excluded_at
    db.session.commit()

    flash(
        f"Из очереди выгрузки в 1С убрано накладных: {len(selected_documents)}",
        "success",
    )
    return redirect(url_for("integration_1c.pending"))


@bp.route("/pending/movement-correction/<int:doc_id>/toggle", methods=["POST"])
def toggle_movement_correction(doc_id):
    """Убрать перемещение из очереди коррекции — бухгалтер поправил документ
    в 1С сам, минуя автовыгрузку. В отличие от остальных toggle_* здесь нет
    "вернуть обратно": composition_changed_at либо уже отражает реальное
    расхождение (и ставится заново само, стоит еще раз поменять состав —
    см. movement.add_box/delete_line, boxes.*), либо расхождения нет вовсе."""
    guard = _admin_required()
    if guard:
        return guard

    doc = MovementDocument.query.get_or_404(doc_id)
    if doc.composition_changed_at is None:
        flash("У этого перемещения нет несинхронизированных изменений", "danger")
        return redirect(url_for("integration_1c.pending"))

    doc.composition_changed_at = None
    db.session.commit()
    flash(f"Перемещение {doc.number} убрано из очереди коррекции 1С", "success")
    return redirect(url_for("integration_1c.pending"))


@bp.route("/pending/marketplace-return-movement/<int:movement_id>/toggle", methods=["POST"])
def toggle_marketplace_return_movement(movement_id):
    """Исключить старое отдельное движение возврата из очереди 1С.

    Такие строки не связаны с обычным документом перемещения и раньше
    оставались в очереди после ошибок по старым складам ПВЗ. Пометка времени
    имитирует подтверждение 1С, но не удаляет историю возврата в WMS.
    """
    guard = _admin_required()
    if guard:
        return guard

    movement = MarketplaceReturnMovement.query.get_or_404(movement_id)
    if movement.document_id is not None:
        flash("Это движение уже входит в документ перемещения и отдельно не очищается", "warning")
    else:
        movement.synced_to_1c_at = datetime.utcnow() if movement.synced_to_1c_at is None else None
        db.session.commit()
        flash(
            "Перемещение возврата убрано из очереди 1С"
            if movement.synced_to_1c_at else "Перемещение возврата возвращено в очередь 1С",
            "success",
        )
    return redirect(url_for("integration_1c.pending"))


@bp.route("/pending/marketplace-return-movements/exclude", methods=["POST"])
def exclude_marketplace_return_movements():
    """Групповое исключение выбранных старых движений возвратов."""
    guard = _admin_required()
    if guard:
        return guard

    selected_ids = {
        int(value) for value in (request.form.getlist("movement_ids") or [])
        if str(value).isdigit()
    }
    pending = MarketplaceReturnMovement.query.filter(
        MarketplaceReturnMovement.id.in_(selected_ids),
        MarketplaceReturnMovement.document_id.is_(None),
        MarketplaceReturnMovement.synced_to_1c_at.is_(None),
    ).all() if selected_ids else []
    if not pending:
        flash("Выберите хотя бы одно перемещение возврата", "danger")
        return redirect(url_for("integration_1c.pending"))

    now = datetime.utcnow()
    for movement in pending:
        movement.synced_to_1c_at = now
    db.session.commit()
    flash(f"Из очереди 1С убрано перемещений возвратов: {len(pending)}", "success")
    return redirect(url_for("integration_1c.pending"))


@bp.route("/pending/movement-corrections/exclude", methods=["POST"])
def exclude_movement_corrections():
    """Групповое исключение выбранных перемещений из очереди коррекции."""
    guard = _admin_required()
    if guard:
        return guard

    selected_ids = {
        value
        for value in (request.form.getlist("doc_ids") or [])
        if str(value).isdigit()
    }
    if not selected_ids:
        flash("Выберите хотя бы одно перемещение", "danger")
        return redirect(url_for("integration_1c.pending"))

    # Разрешаем снять отметку только с документов, которые действительно
    # находятся в очереди коррекции в момент запроса.
    pending_by_id = {
        str(doc.id): doc for doc in _movement_corrections_candidates()
    }
    selected_documents = [
        pending_by_id[doc_id] for doc_id in selected_ids if doc_id in pending_by_id
    ]
    if not selected_documents:
        flash("Выбранные перемещения уже отсутствуют в очереди коррекции", "danger")
        return redirect(url_for("integration_1c.pending"))

    for doc in selected_documents:
        doc.composition_changed_at = None
    db.session.commit()

    flash(
        f"Из очереди коррекции 1С убрано перемещений: {len(selected_documents)}",
        "success",
    )
    return redirect(url_for("integration_1c.pending"))


@bp.route("/pending/supplier-return/<int:receiving_document_id>/toggle", methods=["POST"])
def toggle_supplier_return(receiving_document_id):
    """Возврат выгружается в 1С одним документом на всю приемку сразу (см.
    _supplier_returns_export) — значит и исключать из очереди нужно все
    строки возврата этой приемки разом, а не по одной."""
    guard = _admin_required()
    if guard:
        return guard

    returns = SupplierReturn.query.filter(
        SupplierReturn.receiving_document_id == receiving_document_id,
        SupplierReturn.invoice_number.isnot(None),
        SupplierReturn.synced_to_1c_at.is_(None),
    ).all()
    if not returns:
        flash("Возвраты по этой приемке не найдены или уже выгружены", "danger")
        return redirect(url_for("integration_1c.pending"))

    excluding = any(r.accounting_entered_at is None for r in returns)
    now = datetime.utcnow() if excluding else None
    for r in returns:
        r.accounting_entered_at = now
    db.session.commit()

    invoice_number = returns[0].invoice_number
    if excluding:
        flash(f"Возврат по приемке {invoice_number} убран из очереди выгрузки в 1С", "success")
    else:
        flash(f"Возврат по приемке {invoice_number} возвращен в очередь выгрузки", "success")
    return redirect(url_for("integration_1c.pending"))
