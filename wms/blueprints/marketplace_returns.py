"""Возвраты Ozon/WB: загрузка готовых к выдаче в ПВЗ, забор и
разбраковка через ТСД без зачисления в неразмещенный остаток."""

import hashlib
import hmac
import json
import re
import secrets
from datetime import date, datetime, timedelta, timezone

import click
from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from ..extensions import db
from ..models import (
    MarketplaceReturn,
    MarketplaceReturnMovement,
    MarketplaceReturnSync,
    MovementDocument,
    Nomenclature,
    OzonArticleMapping,
    OzonReturnBox,
    UnplacedStock,
    Warehouse,
    WbReturnStickerAlias,
)
from ..utils.ozon_api import OzonApiError, fetch_returns_at_pickup_points, find_removal_boxes
from ..utils.wb_api import (
    WbApiError,
    fetch_wb_returns_at_pickup_points,
    is_wb_return_received_status,
)
from ..utils.numbering import next_number
from ..utils.timezone import to_moscow
from .integration_ozon import get_ozon_credentials
from .integration_wb import get_wb_token

bp = Blueprint("marketplace_returns", __name__)

# Не запрашиваем многолетнюю историю маркетплейсов: она перегружает API и
# приводит к 504 на прокси. Рабочая история возвратов начинается с этой даты.
RETURNS_SYNC_START = date(2026, 12, 25)
_MOSCOW_TZ = timezone(timedelta(hours=3))


def _moscow_day_start_utc(day):
    return datetime.combine(day, datetime.min.time(), tzinfo=_MOSCOW_TZ).astimezone(
        timezone.utc
    ).replace(tzinfo=None)


_RETURNS_CUTOFF_UTC = _moscow_day_start_utc(RETURNS_SYNC_START)

RETURN_WAREHOUSES = {
    "RETURN_PVZ": "Возврат из ПВЗ",
    "RETURN_CHARITY": "Благотворительность",
    "RETURN_DISPOSAL": "Утилизация",
    "SHORTAGES": "Недовозы",
}
RETURN_SOURCE_CODES = {"RETURN_SOURCE_OZON", "RETURN_SOURCE_WB"}
RETURN_SOURCE_WAREHOUSES = {
    "RETURN_SOURCE_OZON": "Склад Товары в пути Озон",
    "RETURN_SOURCE_WB": "Товар в пути WB ООО Тор-Фарм",
}
# Для возврата, который идентифицирован именно стикером площадки, источник
# берём из складов, отражающих фактический маршрут возврата. Эти склады
# отдельны от ручного выбора источника для товара без стикера.
STICKER_SOURCE_WAREHOUSES = {
    "STICKER_SOURCE_OZON": "Склад Озон",
    "STICKER_SOURCE_WB": 'Склад WB ООО "ГОРСАН"',
}

DECISIONS = {
    "sale": "Вернуть в продажу",
    "charity": "Благотворительность",
    "disposal": "Утилизация",
}
OZON_BOX_PREFIX = "ozon-removal:"


def _return_document_for_route(source, destination, user):
    """Возвращает сегодняшний черновик обычного перемещения для возвратов.

    Все решения с одинаковыми складами-отправителем и получателем сначала
    собираются в этот документ. В очередь 1С он попадет только после нажатия
    «Собрано»/«Завершить сборку» в основном разделе перемещений.
    """
    local_now = to_moscow(datetime.utcnow())
    local_start = datetime.combine(local_now.date(), datetime.min.time())
    day_start = local_start - timedelta(hours=3)
    day_end = day_start + timedelta(days=1)
    document = (
        MovementDocument.query.filter(
            MovementDocument.from_warehouse_id == source.id,
            MovementDocument.to_warehouse_id == destination.id,
            MovementDocument.status == "draft",
            MovementDocument.created_at >= day_start,
            MovementDocument.created_at < day_end,
        )
        .order_by(MovementDocument.created_at.desc(), MovementDocument.id.desc())
        .first()
    )
    if document is None:
        document = MovementDocument(
            number=next_number("movement"),
            from_warehouse_id=source.id,
            to_warehouse_id=destination.id,
            created_by_id=user.id if user and user.is_authenticated else None,
        )
        db.session.add(document)
        db.session.flush()
    return document


def ensure_return_warehouses():
    """Создаёт служебные склады один раз, не меняя пользовательские
    сопоставления с 1С при следующих запусках."""
    created = False
    for code, name in RETURN_WAREHOUSES.items():
        warehouse = Warehouse.query.filter_by(code=code).first()
        if warehouse is None:
            db.session.add(Warehouse(code=code, name=name, is_active=True))
            created = True
    if created:
        db.session.commit()


def ensure_return_source_warehouses():
    """Создаёт склады-источники для перемещений после разбора возврата.

    Они отделены от служебных складов процесса возврата, чтобы не менять
    существующий список складов «Возврат из ПВЗ/Благотворительность/Брак».
    """
    created = False
    for code, name in RETURN_SOURCE_WAREHOUSES.items():
        warehouse = Warehouse.query.filter_by(code=code).first()
        if warehouse is None:
            db.session.add(
                Warehouse(code=code, name=name, is_active=True, fulfillment_1c_name=name)
            )
            created = True
    if created:
        db.session.commit()


def ensure_sticker_source_warehouses():
    """Создаёт источники для возвратов, распознанных по стикеру Ozon/WB."""
    created = False
    for code, name in STICKER_SOURCE_WAREHOUSES.items():
        warehouse = Warehouse.query.filter_by(code=code).first()
        if warehouse is None:
            warehouse = Warehouse.query.filter_by(name=name).first()
        if warehouse is None:
            db.session.add(
                Warehouse(code=code, name=name, is_active=True, fulfillment_1c_name=name)
            )
            created = True
    if created:
        db.session.commit()


def _warehouse_for_return(code, name, aliases=()):
    """Находит склад назначения возврата по коду/названию и создаёт его,
    если в этой базе ещё нет сопоставления с 1С."""
    warehouse = Warehouse.query.filter_by(code=code).first()
    if warehouse is None:
        warehouse = Warehouse.query.filter(Warehouse.name.in_((name, *aliases))).first()
    if warehouse is None:
        warehouse = Warehouse(code=code, name=name, is_active=True, fulfillment_1c_name=name)
        db.session.add(warehouse)
        db.session.flush()
    return warehouse


def _decision_source(record):
    ensure_sticker_source_warehouses()
    if record.marketplace == "wb":
        return _warehouse_for_return(
            "STICKER_SOURCE_WB", 'Склад WB ООО "ГОРСАН"',
            ('Склад WB ООО "ГОРСАНИ"',),
        )
    return _warehouse_for_return(
        "STICKER_SOURCE_OZON", "Склад Озон"
    )


def _decision_destination(decision):
    if decision == "sale":
        return _warehouse_for_return("RETURN_MAIN", "Основной склад")
    if decision == "charity":
        return _warehouse_for_return("RETURN_CHARITY", "Благотворительность")
    return _warehouse_for_return("RETURN_DEFECT", "Брак")


def _dt(value, default_tz=None):
    if not value:
        return None
    text = str(value).strip()
    for candidate in (text, text.replace("Z", "+00:00")):
        try:
            parsed = datetime.fromisoformat(candidate)
            if parsed.tzinfo is None and default_tz is not None:
                parsed = parsed.replace(tzinfo=default_tz)
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
            return parsed
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    return None


def _str(value):
    return "" if value is None else str(value).strip()


def _stable_id(marketplace, row, parts):
    for key in ("id", "return_id", "srid", "shkId", "trackingNumber", "stickerId"):
        if row.get(key) not in (None, ""):
            return _str(row[key])
    raw = "|".join(_str(v) for v in parts)
    return hashlib.sha256(f"{marketplace}|{raw}".encode("utf-8")).hexdigest()[:40]


def _find_nomenclature(barcode, offer_id="", product_name="", size=""):
    # Штрихкод маркетплейса может отличаться от внутреннего. Сначала ищем
    # локальную карточку по названию и размеру.
    product_name = _str(product_name)
    size = _str(size)
    if product_name and size:
        item = Nomenclature.query.filter_by(name=product_name, size=size).first()
        if item is not None:
            return item
    if product_name:
        item = Nomenclature.query.filter_by(name=product_name).first()
        if item is not None:
            return item
    # Сначала используем загруженный каталог Ozon: его артикул не обязан
    # совпадать с внутренним SKU WMS, но однозначно ведёт к нашему ШК.
    if offer_id:
        mapping = OzonArticleMapping.query.filter_by(article=offer_id).first()
        if mapping is None:
            mapping = OzonArticleMapping.query.filter(
                func.lower(OzonArticleMapping.article) == offer_id.casefold()
            ).first()
        if mapping is not None:
            item = Nomenclature.find_by_barcode(mapping.barcode)
            if item is not None:
                return item

    # Если каталога нет, пробуем SKU WMS. Он надёжнее штрихкода возвратного
    # ярлыка, который может быть внутренним кодом площадки.
    item = Nomenclature.query.filter_by(sku=offer_id).first() if offer_id else None
    if item is None:
        item = Nomenclature.find_by_barcode(barcode)
    return item


def _wb_normalized(row):
    barcode = _str(row.get("sku"))
    status_name = _str(row.get("returnStatus"))
    received = is_wb_return_received_status(status_name)
    external_id = _stable_id(
        "wb", row, [row.get("orderId"), barcode, row.get("readyToReturnDt"), row.get("stickerId")]
    )
    return {
        "external_id": external_id,
        "sticker_code": _str(row.get("stickerId") or row.get("trackingNumber") or row.get("shkId")),
        "tracking_number": _str(row.get("trackingNumber")),
        "order_number": _str(row.get("orderId")),
        "posting_number": _str(row.get("srid")),
        "product_name": _str(row.get("subjectName")),
        "offer_id": "",
        "marketplace_product_id": _str(row.get("nmId")),
        "product_barcode": barcode,
        "size": _str(row.get("techSize")),
        "quantity": 1,
        "reason": _str(row.get("returnReason")),
        "return_type": _str(row.get("returnType")),
        "status_code": "received" if received else "active",
        "status_name": status_name,
        "pickup_point": _str(row.get("dstOfficeAddress")),
        "available_at": _dt(row.get("readyToReturnDt")),
        "expires_at": _dt(row.get("expiredDt")),
        "source_updated_at": (
            _dt(row.get("completedDt"), default_tz=_MOSCOW_TZ)
            if received else _dt(row.get("readyToReturnDt"))
        ),
        "nomenclature": _find_nomenclature(
            barcode, product_name=_str(row.get("subjectName")), size=_str(row.get("techSize"))
        ),
    }


def _ozon_visual_status(row):
    # Новый ответ /v1/returns/list содержит visual.status, старые ответы —
    # visual_status. Поддерживаем оба варианта, иначе ReceivedBySeller не
    # распознаётся и возврат не попадает на склад возвратов.
    visual = row.get("visual_status") or row.get("visual") or {}
    if isinstance(visual, dict):
        if isinstance(visual.get("status"), dict):
            visual = visual["status"]
        status_value = visual.get("sys_name") or visual.get("status_id") or visual.get("id") or visual.get("code")
        return (
            _str(status_value),
            _str(
                visual.get("display_name")
                or visual.get("name")
                or visual.get("status_name")
                or visual.get("sys_name")
            ),
        )
    return _str(visual), _str(visual)


def _ozon_normalized(row):
    visual = row.get("visual")
    status_changed_at = _dt(row.get("visual_status_change_moment"))
    if status_changed_at is None and isinstance(visual, dict):
        status_changed_at = _dt(visual.get("change_moment"))
    product = row.get("product") or {}
    exemplars = row.get("exemplars") or []
    exemplar = exemplars[0] if exemplars else {}
    return_label = row.get("return_label") or row.get("returnLabel") or {}
    if not isinstance(return_label, dict):
        return_label = {}
    return_label_barcodes = (
        row.get("return_label_barcodes")
        or row.get("returnLabelBarcodes")
        or row.get("return_barcodes")
        or []
    )
    if isinstance(return_label_barcodes, str):
        return_label_barcodes = [return_label_barcodes]
    logistic = row.get("logistic") or {}
    if not isinstance(logistic, dict):
        logistic = {}
    return_sticker = _str(
        row.get("return_label_barcode")
        or row.get("returnLabelBarcode")
        or row.get("return_barcode")
        or logistic.get("barcode")
        or row.get("return_sticker")
        or row.get("returnSticker")
        or return_label.get("barcode")
        or return_label.get("sticker")
        or return_label.get("id")
        or (return_label_barcodes[0] if return_label_barcodes else None)
        or row.get("sticker_id")
        or row.get("sticker")
        or row.get("return_number")
        or exemplar.get("barcode")
        or exemplar.get("id")
        or row.get("tracking_number")
    )
    barcode = _str(
        product.get("barcode") or row.get("product_barcode") or exemplar.get("product_barcode")
        or product.get("sku") or row.get("sku")
    )
    offer_id = _str(product.get("offer_id") or row.get("offer_id"))
    status_code, status_name = _ozon_visual_status(row)
    external_id = _stable_id(
        "ozon", row, [row.get("order_number"), row.get("posting_number"), offer_id, barcode]
    )
    place = row.get("place") or row.get("target_place") or {}
    location = " · ".join(filter(None, [_str(place.get("name")), _str(place.get("address"))]))
    sticker = return_sticker or external_id
    return {
        "external_id": external_id,
        "sticker_code": sticker,
        "tracking_number": _str(row.get("tracking_number")),
        "order_number": _str(row.get("order_number") or row.get("order_id")),
        "posting_number": _str(row.get("posting_number")),
        "product_name": _str(product.get("name") or row.get("product_name")),
        "offer_id": offer_id,
        "marketplace_product_id": _str(product.get("sku") or row.get("sku")),
        "product_barcode": barcode,
        "size": _str(product.get("size") or row.get("size")),
        "quantity": float(row.get("quantity") or product.get("quantity") or 1),
        "reason": _str(row.get("return_reason_name") or row.get("return_reason")),
        "return_type": _str(row.get("type") or row.get("schema")),
        "status_code": status_code,
        "status_name": status_name,
        "pickup_point": location,
        "available_at": _dt(
            row.get("logistic_return_date") or row.get("visual_status_change_moment")
            or logistic.get("return_date") or row.get("created_at")
        ),
        "expires_at": _dt(row.get("expiration_date") or row.get("giveout_expiration_date")),
        "source_updated_at": status_changed_at,
        "nomenclature": _find_nomenclature(
            barcode, offer_id,
            product_name=_str(product.get("name") or row.get("product_name")),
            size=_str(product.get("size") or row.get("size")),
        ),
    }


def _upsert_rows(marketplace, rows, normalizer, *, received_since=None):
    now = datetime.utcnow()
    created = updated = 0
    for source in rows:
        data = normalizer(source)
        received = data.get("status_code") == {
            "wb": "received", "ozon": "ReceivedBySeller",
        }[marketplace]
        received_at = data.get("source_updated_at")
        if received_since is not None and (
            not received or received_at is None or received_at < received_since
        ):
            continue
        external_id = data.pop("external_id")
        record = MarketplaceReturn.query.filter_by(
            marketplace=marketplace, external_id=external_id
        ).first()
        if record is None:
            record = MarketplaceReturn(marketplace=marketplace, external_id=external_id)
            db.session.add(record)
            created += 1
        else:
            updated += 1
        nomenclature = data.pop("nomenclature", None)
        for key, value in data.items():
            setattr(record, key, value if key == "quantity" else (value or None))
        record.nomenclature = nomenclature
        # Ozon присылает отдельный финальный статус ReceivedBySeller. Это уже
        # подтверждённый факт получения возврата продавцом, поэтому сразу
        # зачисляем его на служебный склад возвратов — ручная кнопка забора из
        # ПВЗ для таких строк не нужна.
        if received:
            warehouse = Warehouse.query.filter_by(code="RETURN_PVZ").first()
            if warehouse is None:
                ensure_return_warehouses()
                warehouse = Warehouse.query.filter_by(code="RETURN_PVZ").first()
            if record.picked_up_at is None and record.decision is None:
                record.picked_up_at = received_at or now
                record.current_warehouse = warehouse
                if not any(move.operation == "pickup" for move in record.movements):
                    db.session.add(MarketplaceReturnMovement(
                        marketplace_return=record,
                        operation="pickup",
                        to_warehouse=warehouse,
                        nomenclature=record.nomenclature,
                        quantity=record.quantity,
                    ))
        record.is_active = record.decision is None
        record.last_seen_at = now
        record.raw_payload = json.dumps(source, ensure_ascii=False, default=str)

    # Не убираем загруженные возвраты из списка только потому, что площадка
    # изменила статус или временно перестала возвращать строку в API. Возврат
    # снимается с актуального списка только фактическим сканированием и
    # принятым решением в ТСД.
    db.session.flush()
    return created, updated


def _sync_one(marketplace):
    today = datetime.now(_MOSCOW_TZ).date()
    if today < RETURNS_SYNC_START:
        return {"ok": True, "marketplace": marketplace, "received": 0, "created": 0}
    log = MarketplaceReturnSync(marketplace=marketplace)
    db.session.add(log)
    db.session.commit()
    try:
        if marketplace == "wb":
            token = get_wb_token()
            if not token:
                raise WbApiError("токен WB API не настроен")
            rows = fetch_wb_returns_at_pickup_points(
                token, RETURNS_SYNC_START.isoformat(), today.isoformat()
            )
            normalizer = _wb_normalized
        elif marketplace == "ozon":
            client_id, api_key = get_ozon_credentials()
            if not client_id or not api_key:
                raise OzonApiError("Client-Id или Api-Key Ozon не настроены")
            rows = fetch_returns_at_pickup_points(
                client_id, api_key, since=_RETURNS_CUTOFF_UTC.replace(tzinfo=timezone.utc)
            )
            normalizer = _ozon_normalized
        else:
            raise ValueError(f"Неизвестный маркетплейс: {marketplace}")
        created, updated = _upsert_rows(
            marketplace, rows, normalizer, received_since=_RETURNS_CUTOFF_UTC
        )
        log.received_count = created + updated
        log.created_count = created
        log.updated_count = updated
        log.finished_at = datetime.utcnow()
        db.session.commit()
        return {"ok": True, "marketplace": marketplace, "received": created + updated, "created": created}
    except Exception as exc:
        db.session.rollback()
        log = db.session.get(MarketplaceReturnSync, log.id)
        log.error = str(exc)[:2000]
        log.finished_at = datetime.utcnow()
        db.session.commit()
        return {"ok": False, "marketplace": marketplace, "error": str(exc)}


def sync_marketplace_returns():
    ensure_return_warehouses()
    return [_sync_one("wb"), _sync_one("ozon")]


@bp.cli.command("sync")
def sync_command():
    """Загрузить возвраты WB/Ozon (для systemd timer/cron)."""
    results = sync_marketplace_returns()
    for result in results:
        click.echo(json.dumps(result, ensure_ascii=False))
    if not all(item["ok"] for item in results):
        raise click.ClickException("Одна или несколько площадок не обновились")


@bp.cli.command("reset-pvz-stock")
def reset_pvz_stock_command():
    """Обнулить остаток склада «Возврат из ПВЗ» перед загрузкой из API."""
    warehouse = Warehouse.query.filter_by(code="RETURN_PVZ").first()
    if warehouse is None:
        raise click.ClickException("Склад «Возврат из ПВЗ» не найден")
    count = MarketplaceReturn.query.filter_by(current_warehouse_id=warehouse.id).update({
        MarketplaceReturn.current_warehouse_id: None,
        MarketplaceReturn.picked_up_at: None,
        MarketplaceReturn.is_active: False,
    })
    db.session.commit()
    click.echo(f"Снято со склада «Возврат из ПВЗ»: {count}")


@bp.cli.command("purge-before")
@click.option("--before", default="2026-12-25", show_default=True,
              help="Удалить возвраты, поступившие раньше этой даты (YYYY-MM-DD).")
def purge_before_command(before):
    """Удалить старую загрузку возвратов перед повторной синхронизацией.

    Удаляются только необработанные возвраты без истории перемещений и 1С.
    """
    try:
        cutoff_date = date.fromisoformat(before)
    except ValueError as exc:
        raise click.ClickException("Дата должна быть в формате YYYY-MM-DD") from exc
    count = _purge_unprocessed_returns(cutoff_date)
    click.echo(f"Удалено возвратов: {count}; дата отсечения: {cutoff_date.isoformat()}")


def _purge_unprocessed_returns(before, start=None):
    return_date = func.coalesce(
        MarketplaceReturn.source_updated_at, MarketplaceReturn.picked_up_at,
        MarketplaceReturn.first_seen_at,
    )
    protected_movement = or_(
        MarketplaceReturnMovement.document_id.isnot(None),
        MarketplaceReturnMovement.synced_to_1c_at.isnot(None),
        MarketplaceReturnMovement.operation != "pickup",
    )
    query = MarketplaceReturn.query.filter(
        MarketplaceReturn.decision.is_(None),
        ~MarketplaceReturn.movements.any(protected_movement),
        return_date < _moscow_day_start_utc(before),
    )
    if start is not None:
        query = query.filter(return_date >= _moscow_day_start_utc(start))
    records = query.all()
    for record in records:
        db.session.delete(record)
    db.session.commit()
    return len(records)


@bp.route("/")
def index():
    state = request.args.get("state", "active")
    marketplace = request.args.get("marketplace", "")
    q = request.args.get("q", "").strip()
    # Рабочий раздел показывает только возвраты, которые уже фактически
    # забрали из ПВЗ. Строки «в пути/готов к выдаче/ожидает забора» могут
    # оставаться в истории синхронизации, но не попадают в этот список.
    recent_return = func.coalesce(
        MarketplaceReturn.source_updated_at, MarketplaceReturn.picked_up_at
    ) >= _RETURNS_CUTOFF_UTC
    query = MarketplaceReturn.query.filter(
        MarketplaceReturn.picked_up_at.isnot(None), recent_return
    )
    if state == "active":
        query = query.filter(MarketplaceReturn.is_active.is_(True))
    elif state == "archive":
        query = query.filter(MarketplaceReturn.is_active.is_(False))
    if marketplace in ("wb", "ozon"):
        query = query.filter_by(marketplace=marketplace)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(
            MarketplaceReturn.sticker_code.ilike(like),
            MarketplaceReturn.tracking_number.ilike(like),
            MarketplaceReturn.order_number.ilike(like),
            MarketplaceReturn.product_name.ilike(like),
            MarketplaceReturn.offer_id.ilike(like),
            MarketplaceReturn.product_barcode.ilike(like),
        ))
    rows = query.order_by(MarketplaceReturn.expires_at.asc(), MarketplaceReturn.id.desc()).limit(1000).all()
    syncs = {}
    for name in ("wb", "ozon"):
        syncs[name] = MarketplaceReturnSync.query.filter_by(marketplace=name).order_by(
            MarketplaceReturnSync.id.desc()
        ).first()
    purge_token = None
    if current_user.is_admin or current_user.role == "developer":
        purge_token = session.get("marketplace_returns_purge_token")
        if not purge_token:
            purge_token = secrets.token_urlsafe(32)
            session["marketplace_returns_purge_token"] = purge_token
    return render_template(
        "marketplace_returns/index.html", rows=rows, state=state,
        selected_marketplace=marketplace, q=q, syncs=syncs,
        purge_token=purge_token, sync_start=RETURNS_SYNC_START,
    )


@bp.route("/warehouse/<int:warehouse_id>")
def warehouse_stock(warehouse_id):
    """Полный список возвратов, числящихся на выбранном служебном складе."""
    warehouse = Warehouse.query.get_or_404(warehouse_id)
    if warehouse.code not in set(RETURN_WAREHOUSES):
        abort(404)
    rows = (
        MarketplaceReturn.query.filter_by(current_warehouse_id=warehouse.id)
        .order_by(MarketplaceReturn.updated_at.desc(), MarketplaceReturn.id.desc())
        .all()
    )
    return render_template(
        "marketplace_returns/warehouse_stock.html",
        warehouse=warehouse,
        rows=rows,
    )


@bp.route("/sync", methods=["POST"])
def manual_sync():
    if not (current_user.is_admin or current_user.role == "developer"):
        abort(403)
    results = sync_marketplace_returns()
    for result in results:
        if result["ok"]:
            flash(
                f"{result['marketplace'].upper()}: получено {result['received']}, новых {result['created']}",
                "success",
            )
        else:
            flash(f"{result['marketplace'].upper()}: {result['error']}", "danger")
    return redirect(url_for("marketplace_returns.index"))


@bp.route("/purge", methods=["POST"])
def purge_period():
    if not (current_user.is_admin or current_user.role == "developer"):
        abort(403)
    token = session.get("marketplace_returns_purge_token")
    supplied = request.form.get("purge_token", "")
    if not token or not hmac.compare_digest(token.encode(), supplied.encode()):
        abort(400)
    try:
        start = date.fromisoformat(request.form.get("date_from", ""))
        end = date.fromisoformat(request.form.get("date_to", ""))
        if start > end:
            raise ValueError
        before = end + timedelta(days=1)
    except (ValueError, OverflowError):
        flash("Укажите корректные даты начала и конца периода.", "danger")
    else:
        count = _purge_unprocessed_returns(before, start)
        flash(f"Удалено необработанных возвратов: {count}.", "success")
    return redirect(url_for("marketplace_returns.index"))


@bp.route("/<int:return_id>/pickup", methods=["POST"])
def pickup(return_id):
    record = MarketplaceReturn.query.get_or_404(return_id)
    if not record.is_active:
        flash("Возврат больше не числится в ПВЗ и недоступен для забора", "danger")
        return redirect(url_for("marketplace_returns.index"))
    if record.picked_up_at is not None:
        flash("Возврат уже отмечен как забранный", "warning")
        return redirect(url_for("marketplace_returns.index"))
    warehouse = Warehouse.query.filter_by(code="RETURN_PVZ").first()
    if warehouse is None:
        ensure_return_warehouses()
        warehouse = Warehouse.query.filter_by(code="RETURN_PVZ").first()
    record.picked_up_at = datetime.utcnow()
    record.picked_up_by_id = current_user.id
    record.current_warehouse_id = warehouse.id
    db.session.add(MarketplaceReturnMovement(
        marketplace_return=record,
        operation="pickup",
        to_warehouse=warehouse,
        nomenclature=record.nomenclature,
        quantity=record.quantity,
        performed_by=current_user,
    ))
    db.session.commit()
    flash("Возврат принят на склад «Возврат из ПВЗ»", "success")
    return redirect(url_for("marketplace_returns.index"))


def _find_by_scan(code, unidentified=False):
    sticker_match = func.lower(MarketplaceReturn.sticker_code) == code.lower()
    query = MarketplaceReturn.query.filter(
        MarketplaceReturn.is_active.is_(True),
        MarketplaceReturn.decision.is_(None),
        ~MarketplaceReturn.external_id.startswith(OZON_BOX_PREFIX),
        or_(
            sticker_match,
            MarketplaceReturn.tracking_number == code,
            MarketplaceReturn.external_id == code,
            MarketplaceReturn.posting_number == code,
            MarketplaceReturn.product_barcode == code,
            MarketplaceReturn.offer_id == code,
            MarketplaceReturn.marketplace_product_id == code,
        ),
    )
    if unidentified:
        query = query.filter(
            or_(MarketplaceReturn.sticker_code.is_(None), MarketplaceReturn.sticker_code == "")
        )
    else:
        # Основной сканер работает только со стикером возврата. Товар без
        # стикера обрабатывается отдельным блоком ниже, где источник
        # перемещения выбирается вручную.
        query = query.filter(
            MarketplaceReturn.sticker_code.isnot(None), MarketplaceReturn.sticker_code != ""
        )
    return query.order_by(sticker_match.desc(), MarketplaceReturn.id.desc()).first()


@bp.route("/scan", methods=["GET", "POST"])
def scan():
    record = None
    processed_record = None
    wb_link_code = None
    selected_source_id = request.args.get("source_warehouse_id", type=int)
    mode = request.args.get("mode", "sticker")
    if mode not in ("sticker", "unidentified"):
        mode = "sticker"
    code = request.args.get("barcode", "").strip()
    if request.method == "GET" and mode == "sticker" and _is_wb_qr(code):
        alias = db.session.get(WbReturnStickerAlias, code)
        if alias is None:
            wb_link_code = code
        else:
            record, processed_record = _resolve_wb_qr(alias)
    if request.method == "POST":
        code = request.form.get("barcode", "").strip()
        mode = request.form.get("mode", mode)
        selected_source_id = request.form.get("source_warehouse_id", type=int)
        if mode == "sticker" and _is_wb_qr(code):
            return redirect(url_for("marketplace_returns.scan", barcode=code))
        if mode == "sticker" and re.fullmatch(r"bx[0-9]+", code, re.IGNORECASE):
            return _open_return_box(code)
        record = _find_by_scan(code, unidentified=mode == "unidentified")
        if record is None and mode == "sticker" and re.fullmatch(r"[0-9]{15,24}", code):
            return _open_return_box(code)
        if record is None:
            processed_query = MarketplaceReturn.query.filter(
                MarketplaceReturn.decision.isnot(None),
                or_(
                    func.lower(MarketplaceReturn.sticker_code) == code.lower(),
                    MarketplaceReturn.tracking_number == code,
                    MarketplaceReturn.external_id == code,
                    MarketplaceReturn.posting_number == code,
                    MarketplaceReturn.product_barcode == code,
                    MarketplaceReturn.offer_id == code,
                    MarketplaceReturn.marketplace_product_id == code,
                ),
            )
            if mode == "unidentified":
                processed_query = processed_query.filter(
                    or_(MarketplaceReturn.sticker_code.is_(None), MarketplaceReturn.sticker_code == "")
                )
            else:
                processed_query = processed_query.filter(
                    MarketplaceReturn.sticker_code.isnot(None), MarketplaceReturn.sticker_code != ""
                )
            processed_record = processed_query.order_by(MarketplaceReturn.id.desc()).first()
            if processed_record:
                flash("Этот возврат уже обработан и повторно недоступен", "warning")
            else:
                flash("Возврат с таким стикером не найден в актуальном списке", "danger")
    ensure_return_source_warehouses()
    source_warehouses = Warehouse.query.filter(Warehouse.code.in_(tuple(RETURN_SOURCE_CODES))).all()
    sale_warehouses = Warehouse.query.filter(
        Warehouse.is_active.is_(True),
        ~Warehouse.code.in_(tuple(RETURN_WAREHOUSES) + tuple(RETURN_SOURCE_CODES)),
    ).order_by(Warehouse.name).all()
    deferred_boxes = [
        (box, _box_remaining(json.loads(box.contents)))
        for box in OzonReturnBox.query.filter_by(finished_at=None).order_by(OzonReturnBox.id.desc())
    ]
    return render_template(
        "marketplace_returns/scan.html", record=record, code=code,
        decisions=DECISIONS, sale_warehouses=sale_warehouses,
        processed_record=processed_record, mode=mode, source_warehouses=source_warehouses,
        selected_source_id=selected_source_id,
        deferred_boxes=deferred_boxes,
        wb_link_code=wb_link_code,
    )


def _is_wb_qr(code):
    return bool(re.fullmatch(r"[*!][A-Za-z0-9_-]{5,64}", code))


def _wb_return_ready(record):
    return bool(record and record.is_active and record.picked_up_at and record.decision is None)


def _resolve_wb_qr(alias):
    record = MarketplaceReturn.query.filter_by(marketplace="wb", external_id=alias.external_id).first()
    if _wb_return_ready(record):
        return record, None
    if record and record.decision:
        flash("Этот возврат уже обработан.", "warning")
        return None, record
    flash("Связанный возврат WB сейчас отсутствует в актуальном списке.", "warning")
    return None, None


def _wb_qr_serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="wb-return-qr")


@bp.route("/wb-qr", methods=["POST"])
def wb_qr_lookup():
    code = request.form.get("qr_code", "").strip()
    if not _is_wb_qr(code):
        abort(400)
    if db.session.get(WbReturnStickerAlias, code) is not None:
        return redirect(url_for("marketplace_returns.scan", barcode=code))
    sticker = "".join(request.form.get("sticker", "").split())
    matches = []
    if re.fullmatch(r"[0-9]{8,24}", sticker):
        matches = MarketplaceReturn.query.filter_by(
            marketplace="wb", sticker_code=sticker, is_active=True, decision=None,
        ).filter(MarketplaceReturn.picked_up_at.isnot(None)).limit(2).all()
    if len(matches) != 1:
        flash(
            "В актуальных возвратах WB нет единственной записи с таким номером. "
            "Проверьте полный номер стикера.",
            "warning",
        )
        return redirect(url_for("marketplace_returns.scan", barcode=code))
    record = matches[0]
    token = _wb_qr_serializer().dumps({
        "user": current_user.id, "code": code, "return_id": record.id, "sticker": sticker,
    })
    return render_template("marketplace_returns/wb_qr_confirm.html", code=code, record=record, token=token)


@bp.route("/wb-qr/confirm", methods=["POST"])
def wb_qr_confirm():
    try:
        data = _wb_qr_serializer().loads(request.form.get("token", ""), max_age=600)
    except BadData:
        flash("Подтверждение устарело. Повторите сканирование QR.", "warning")
        return redirect(url_for("marketplace_returns.scan"))
    if data["user"] != current_user.id:
        abort(403)
    record = db.session.get(MarketplaceReturn, data["return_id"])
    code = data["code"]
    if not _wb_return_ready(record) or record.marketplace != "wb" or record.sticker_code != data["sticker"]:
        flash("Возврат больше недоступен для привязки.", "warning")
        return redirect(url_for("marketplace_returns.scan", barcode=code))
    alias = db.session.get(WbReturnStickerAlias, code)
    if alias is None:
        db.session.add(WbReturnStickerAlias(
            qr_code=code, external_id=record.external_id, created_by_id=current_user.id,
        ))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            alias = db.session.get(WbReturnStickerAlias, code)
    if alias is not None and alias.external_id != record.external_id:
        flash("QR уже связан с другим возвратом WB. Проверьте наклейку.", "danger")
        return redirect(url_for("marketplace_returns.scan"))
    flash("QR сохранён для этого возврата WB.", "success")
    return redirect(url_for("marketplace_returns.scan", barcode=code))


@bp.route("/<int:return_id>/decision", methods=["POST"])
def decide(return_id):
    record = MarketplaceReturn.query.get_or_404(return_id)
    if record.external_id.startswith(OZON_BOX_PREFIX):
        return redirect(url_for("marketplace_returns.box_scan"))
    if record.decision:
        flash("Решение по этому возврату уже принято", "warning")
        return redirect(url_for("marketplace_returns.scan"))
    decision = request.form.get("decision", "")
    if decision not in DECISIONS:
        abort(400)
    # Сначала сопоставляем возврат с карточкой WMS. Это нужно сделать до
    # создания движения «забор»: иначе в историю и последующий документ 1С
    # попадёт только название маркетплейса.
    resolved_nomenclature = _find_nomenclature(
        record.product_barcode, record.offer_id or "", record.product_name, record.size
    )
    if resolved_nomenclature is not None:
        record.nomenclature = resolved_nomenclature
    # Сканирование является фактом приёма возврата в работу. Поэтому
    # отдельная кнопка «Забрали из ПВЗ» не обязательна: если запись ещё не
    # была отмечена вручную, сразу создаём движение на склад возвратов.
    if record.picked_up_at is None:
        warehouse = Warehouse.query.filter_by(code="RETURN_PVZ").first()
        if warehouse is None:
            ensure_return_warehouses()
            warehouse = Warehouse.query.filter_by(code="RETURN_PVZ").first()
        record.picked_up_at = datetime.utcnow()
        record.picked_up_by_id = current_user.id
        record.current_warehouse = warehouse
        db.session.add(MarketplaceReturnMovement(
            marketplace_return=record,
            operation="pickup",
            to_warehouse=warehouse,
            nomenclature=record.nomenclature,
            quantity=record.quantity,
            performed_by=current_user,
        ))
    destination = _decision_destination(decision)
    if decision == "sale" and request.form.get("sale_warehouse_id"):
        # Старые ссылки/API-клиенты могут передавать склад явно; новая
        # форма всегда использует «Основной склад».
        try:
            selected = Warehouse.query.filter_by(
                id=int(request.form["sale_warehouse_id"]), is_active=True
            ).first()
        except (TypeError, ValueError):
            selected = None
        if selected is not None and selected.code not in RETURN_WAREHOUSES:
            destination = selected
    source_mode = request.form.get("source_mode", "sticker")
    if source_mode == "unidentified":
        try:
            selected_source = Warehouse.query.filter_by(
                id=int(request.form.get("source_warehouse_id", "")), is_active=True
            ).first()
        except (TypeError, ValueError):
            selected_source = None
        if selected_source is None or selected_source.code not in RETURN_SOURCE_CODES:
            flash("Для товара без стикера выберите склад-источник", "danger")
            return redirect(url_for("marketplace_returns.scan", mode="unidentified"))
        source = selected_source
    else:
        source = _decision_source(record)
    document = _return_document_for_route(source, destination, current_user)
    _add_return_decision(record, decision, document, request.form.get("comment", ""))
    db.session.commit()
    flash(
        f"Решение сохранено: {DECISIONS[decision]}. Возврат добавлен в перемещение "
        f"{document.number}; завершите его в разделе «Перемещения» для отправки в 1С",
        "success",
    )
    return redirect(url_for("marketplace_returns.scan"))


def _add_return_decision(record, decision, document, comment=""):
    record.decision = decision
    record.decision_comment = comment.strip() or None
    record.decided_at = datetime.utcnow()
    record.decided_by_id = current_user.id
    record.current_warehouse = document.to_warehouse
    record.is_active = False
    db.session.add(MarketplaceReturnMovement(
        marketplace_return=record,
        operation=decision,
        from_warehouse=document.from_warehouse,
        to_warehouse=document.to_warehouse,
        document=document,
        nomenclature=record.nomenclature,
        quantity=record.quantity,
        performed_by=current_user,
    ))
    # Только решение «вернуть в продажу» делает товар обычным складским
    # остатком. Служебные склады возвратов/благотворительности/утилизации
    # намеренно не связаны с UnplacedStock.
    if decision == "sale" and record.nomenclature is not None:
        UnplacedStock.add(document.to_warehouse_id, record.nomenclature.id, record.quantity)


def _box_token():
    return URLSafeTimedSerializer(current_app.secret_key, salt="ozon-removal-box")


def _box_records(return_id, box_id):
    prefix = f"{OZON_BOX_PREFIX}{return_id}:{box_id}:"
    return MarketplaceReturn.query.filter(
        MarketplaceReturn.marketplace == "ozon",
        MarketplaceReturn.external_id.startswith(prefix),
    )


@bp.route("/box", methods=["GET", "POST"])
def box_scan():
    if request.method == "GET":
        return redirect(url_for("marketplace_returns.scan"))
    return _open_return_box(request.form.get("barcode", "").strip())


def _open_return_box(code):
    if not code or len(code) > 160:
        abort(400)
    normalized = code.casefold()
    box_id = normalized[2:] if normalized.startswith("bx") else normalized
    box = OzonReturnBox.query.filter(
        or_(OzonReturnBox.box_id == box_id, func.lower(OzonReturnBox.barcode) == normalized)
    ).first()
    if box is None:
        today = datetime.now(_MOSCOW_TZ).date()
        try:
            boxes = find_removal_boxes(*get_ozon_credentials(), code, today - timedelta(days=59), today)
        except OzonApiError as exc:
            flash(f"Ozon: {exc}", "danger")
            return redirect(url_for("marketplace_returns.scan"))
        if len(boxes) != 1:
            flash(
                "По этому коду найдено несколько коробов." if boxes
                else "Короб не найден в отчётах Ozon за последние 60 дней.",
                "warning",
            )
            return redirect(url_for("marketplace_returns.scan"))
        (return_id, box_id), rows = next(iter(boxes.items()))
        if _box_records(return_id, box_id).filter(MarketplaceReturn.decision.isnot(None)).first():
            flash("Этот короб уже обработан в WMS.", "warning")
            return redirect(url_for("marketplace_returns.scan"))
        if not all(row.get("box_state") == "Получена" or _dt(row.get("given_out_date")) for row in rows):
            flash("Ozon ещё не подтвердил выдачу короба.", "warning")
            return redirect(url_for("marketplace_returns.scan"))
        contents = []
        for row in rows:
            qty = row.get("quantity_for_return")
            if not isinstance(qty, int) or qty < 1:
                flash("Ozon не передал корректное количество для всех товаров короба.", "danger")
                return redirect(url_for("marketplace_returns.scan"))
            contents.append({
                "name": _str(row.get("name")), "offer_id": _str(row.get("offer_id")),
                "barcode": _str(row.get("barcode")), "qty": qty, "counts": {},
            })
        box = OzonReturnBox(
            return_id=return_id, box_id=box_id,
            barcode=next((_str(row["box_barcode"]) for row in rows if row.get("box_barcode")), None),
            contents=json.dumps(contents, ensure_ascii=False),
            picked_up_at=next((_dt(row["given_out_date"]) for row in rows if row.get("given_out_date")), None),
        )
        db.session.add(box)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            box = OzonReturnBox.query.filter_by(return_id=return_id, box_id=box_id).one()
    if box.finished_at:
        flash("Этот короб уже завершён в WMS.", "warning")
        return redirect(url_for("marketplace_returns.scan"))
    return redirect(url_for("marketplace_returns.box_detail", box_key=box.id))


@bp.route("/box/<int:box_key>", methods=["GET", "POST"])
def box_detail(box_key):
    box = OzonReturnBox.query.get_or_404(box_key)
    if box.finished_at:
        flash("Этот короб уже завершён в WMS.", "warning")
        return redirect(url_for("marketplace_returns.scan"))
    lines = json.loads(box.contents)
    remaining = _box_remaining(lines)
    matched = None
    item = None
    if request.method == "POST":
        code = request.form.get("barcode", "").strip().casefold()
        candidates = []
        for idx, line in enumerate(lines):
            if sum(line["counts"].values()) >= line["qty"]:
                continue
            local_item = _find_nomenclature(line["barcode"], line["offer_id"])
            if local_item is not None and local_item.barcode and code and code in {
                line["barcode"].casefold(), local_item.barcode.casefold(),
                (local_item.barcode2 or "").casefold(),
            }:
                candidates.append((idx, local_item))
        if not candidates:
            flash("Товар не найден среди оставшихся позиций. Проверьте штрихкод и карточку WMS.", "warning")
        elif len({candidate.id for _, candidate in candidates}) > 1:
            flash("По штрихкоду найдено несколько карточек. Проверьте номенклатуру.", "warning")
        else:
            matched, item = candidates[0]
    token = _box_token().dumps({
        "user": current_user.id, "box": box.id, "revision": box.revision,
        "line": matched, "item": item.id if item else None,
    })
    return render_template("marketplace_returns/box.html", box=box, lines=lines,
                           remaining=remaining, matched=matched, item=item,
                           token=token, decisions=DECISIONS)


def _box_remaining(lines):
    return sum(line["qty"] - sum(line["counts"].values()) for line in lines)


@bp.route("/box/<int:box_key>/action", methods=["POST"])
def box_action(box_key):
    box = OzonReturnBox.query.get_or_404(box_key)
    detail = url_for("marketplace_returns.box_detail", box_key=box.id)
    try:
        token = _box_token().loads(request.form.get("token", ""), max_age=600)
    except BadData:
        flash("Срок подтверждения истёк. Повторите сканирование товара.", "warning")
        return redirect(detail)
    if token["user"] != current_user.id or token["box"] != box.id:
        abort(400)
    if box.finished_at or token["revision"] != box.revision:
        flash("Короб уже изменён. Проверьте текущий состав.", "warning")
        return redirect(detail)
    action = request.form.get("action", "")
    lines = json.loads(box.contents)
    try:
        if action in DECISIONS and token["line"] is not None:
            line = lines[token["line"]]
            if sum(line["counts"].values()) >= line["qty"]:
                flash("Все единицы этой позиции уже отсортированы.", "warning")
                return redirect(detail)
            if line.get("item_id") not in (None, token["item"]):
                flash("Карточка товара изменилась после начала сортировки.", "danger")
                return redirect(detail)
            line["item_id"] = token["item"]
            line["counts"][action] = line["counts"].get(action, 0) + 1
            box.contents = json.dumps(lines, ensure_ascii=False)
            db.session.commit()
            return redirect(detail)
        if action != "finish":
            abort(400)
        if any(sum(line["counts"].values()) != line["qty"] for line in lines):
            flash("Сначала отсканируйте и отсортируйте все товары короба.", "warning")
            return redirect(detail)
        numbers = _finish_return_box(box, lines)
        if numbers is None:
            db.session.rollback()
            flash("Проверьте карточки и штрихкоды отсортированных товаров.", "danger")
            return redirect(detail)
        db.session.commit()
    except (IntegrityError, StaleDataError):
        db.session.rollback()
        flash("Короб уже изменён другим сотрудником. Проверьте текущий состав.", "warning")
        return redirect(detail)
    flash(f"Короб завершён. Черновики перемещений: {', '.join(numbers)}.", "success")
    return redirect(url_for("marketplace_returns.scan"))


def _finish_return_box(box, lines):
    grouped = {}
    for line in lines:
        item = db.session.get(Nomenclature, line["item_id"])
        if item is None or not item.barcode:
            return None
        for decision, qty in line["counts"].items():
            items = grouped.setdefault(decision, {})
            items[item] = items.get(item, 0) + qty
    if not grouped:
        abort(400)
    box.finished_at = datetime.utcnow()
    db.session.flush()
    source = _warehouse_for_return("STICKER_SOURCE_OZON", "Склад Озон")
    numbers = []
    for decision, items in grouped.items():
        destination = _decision_destination(decision)
        document = _return_document_for_route(source, destination, current_user)
        numbers.append(document.number)
        for item, qty in items.items():
            record = MarketplaceReturn(
                marketplace="ozon", external_id=f"{OZON_BOX_PREFIX}{box.return_id}:{box.box_id}:{item.id}:{decision}",
                sticker_code=f"bx{box.box_id}", order_number=box.return_id, nomenclature=item,
                product_name=item.name, product_barcode=item.barcode, quantity=qty,
                picked_up_at=box.picked_up_at or box.finished_at,
            )
            db.session.add(record)
            _add_return_decision(record, decision, document)
    return numbers
