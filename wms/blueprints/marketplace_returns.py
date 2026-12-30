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
from sqlalchemy import false, func, or_
from sqlalchemy.orm import joinedload
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from ..extensions import db
from ..models import (
    MarketplaceReturn,
    MarketplaceReturnAccount,
    MarketplaceReturnMovement,
    MarketplaceReturnSync,
    MovementDocument,
    Nomenclature,
    OzonArticleMapping,
    OzonReturnBox,
    UnplacedStock,
    Warehouse,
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
from .integration_wb import describe_token, get_wb_token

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
# Склады-источники для возвратов Ozon и WB.
STICKER_SOURCE_WAREHOUSES = {
    "STICKER_SOURCE_OZON": "Склад Озон",
    "STICKER_SOURCE_WB": 'Склад WB ООО "ГОРСАН"',
}

SORT_ACTIONS = {
    "sale": "Вернуть в продажу",
    "charity": "Благотворительность",
    "foreign": "Чужой",
}
DECISIONS = {**SORT_ACTIONS, "disposal": "Утилизация"}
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
    if record.account_id is not None:
        return record.account.source_warehouse if record.account else None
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
    if decision == "foreign":
        warehouse = _warehouse_for_return("RETURN_FOREIGN", "Чужой")
        warehouse.fulfillment_1c_name = "Чужой"
        return warehouse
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


def _upsert_rows(marketplace, rows, normalizer, *, received_since=None, account_id=None):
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
        if account_id is not None:
            prefix = f"account:{account_id}:"
            if len(prefix + external_id) > 160:
                external_id = hashlib.sha256(external_id.encode("utf-8")).hexdigest()
            external_id = prefix + external_id
        record = MarketplaceReturn.query.filter_by(
            marketplace=marketplace, external_id=external_id
        ).first()
        if record is None:
            record = MarketplaceReturn(marketplace=marketplace, external_id=external_id, account_id=account_id)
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


def _sync_one(marketplace, account=None):
    account_id = account.id if account else None
    label = account.name if account else marketplace.upper()
    today = datetime.now(_MOSCOW_TZ).date()
    if today < RETURNS_SYNC_START:
        return {"ok": True, "marketplace": marketplace, "label": label, "received": 0, "created": 0}
    log = MarketplaceReturnSync(marketplace=marketplace, account_id=account_id)
    db.session.add(log)
    db.session.commit()
    try:
        if account and account.seller_id == _primary_seller_id(marketplace):
            raise ValueError("Кабинет уже подключён как основной.")
        if marketplace == "wb":
            token = account.api_key if account else get_wb_token()
            if not token:
                raise WbApiError("токен WB API не настроен")
            rows = fetch_wb_returns_at_pickup_points(
                token, RETURNS_SYNC_START.isoformat(), today.isoformat()
            )
            normalizer = _wb_normalized
        elif marketplace == "ozon":
            client_id, api_key = (account.seller_id, account.api_key) if account else get_ozon_credentials()
            if not client_id or not api_key:
                raise OzonApiError("Client-Id или Api-Key Ozon не настроены")
            rows = fetch_returns_at_pickup_points(
                client_id, api_key, since=_RETURNS_CUTOFF_UTC.replace(tzinfo=timezone.utc)
            )
            normalizer = _ozon_normalized
        else:
            raise ValueError(f"Неизвестный маркетплейс: {marketplace}")
        created, updated = _upsert_rows(
            marketplace, rows, normalizer, received_since=_RETURNS_CUTOFF_UTC, account_id=account_id
        )
        log.received_count = created + updated
        log.created_count = created
        log.updated_count = updated
        log.finished_at = datetime.utcnow()
        db.session.commit()
        return {"ok": True, "marketplace": marketplace, "label": label,
                "received": created + updated, "created": created}
    except Exception as exc:
        message = str(exc)
        if account and account.api_key:
            message = message.replace(account.api_key, "[скрыто]")
        db.session.rollback()
        log = db.session.get(MarketplaceReturnSync, log.id)
        log.error = message[:2000]
        log.finished_at = datetime.utcnow()
        db.session.commit()
        return {"ok": False, "marketplace": marketplace, "label": label, "error": log.error}


def sync_marketplace_returns():
    ensure_return_warehouses()
    results = [_sync_one("wb"), _sync_one("ozon")]
    for account in MarketplaceReturnAccount.query.filter_by(enabled=True).order_by(MarketplaceReturnAccount.id):
        results.append(_sync_one(account.marketplace, account))
    return results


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


def _pickup_address(location):
    """Сокращает адрес для списка, сохраняя исходные данные площадки."""
    address = (location or "").rsplit(" · ", 1)[-1].strip()
    parts = [part.strip() for part in address.split(",") if part.strip()]
    if len(parts) > 1 and parts[0].casefold() in {"россия", "российская федерация", "рф"}:
        parts.pop(0)
    if len(parts) > 2 and re.search(
        r"\b(?:область|обл|край|республика|респ|автономный округ)\b", parts[0], re.IGNORECASE
    ):
        parts.pop(0)
    return ", ".join(parts)


def _account_rows():
    return MarketplaceReturnAccount.query.order_by(
        MarketplaceReturnAccount.marketplace, MarketplaceReturnAccount.name,
    ).all()


def _primary_seller_id(marketplace):
    if marketplace == "wb":
        token = get_wb_token()
        return (describe_token(token) or {}).get("seller_id") if token else None
    client_id, _ = get_ozon_credentials()
    return str(int(client_id)) if client_id and re.fullmatch(r"[0-9]+", client_id) else client_id


@bp.route("/accounts", methods=["GET", "POST"])
def accounts():
    if not current_user.is_admin:
        abort(403)
    if request.method == "POST":
        expected = session.get("marketplace_return_accounts_token")
        supplied = request.form.get("token", "")
        if not expected or not hmac.compare_digest(expected.encode(), supplied.encode()):
            abort(400)
        try:
            _save_return_account()
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
        except IntegrityError:
            db.session.rollback()
            flash("Кабинет этого продавца уже добавлен.", "warning")
        else:
            flash("Кабинет сохранён.", "success")
        return redirect(url_for("marketplace_returns.accounts"))
    token = session.get("marketplace_return_accounts_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["marketplace_return_accounts_token"] = token
    warehouses = Warehouse.query.filter_by(is_active=True).order_by(Warehouse.name).all()
    return render_template(
        "marketplace_returns/accounts.html", accounts=_account_rows(), warehouses=warehouses, token=token,
    )


def _save_return_account():
    account_id = request.form.get("account_id", type=int)
    account = MarketplaceReturnAccount.query.get_or_404(account_id) if account_id is not None else None
    marketplace = account.marketplace if account else request.form.get("marketplace", "")
    name = request.form.get("name", "").strip()
    key = request.form.get("api_key", "").strip()
    if marketplace not in ("ozon", "wb") or not 1 <= len(name) <= 120 or len(key) > 8192:
        raise ValueError("Укажите площадку, название и корректный API-ключ.")
    if not account and not key:
        raise ValueError("Введите API-ключ кабинета.")
    if marketplace == "wb" and key:
        key = "".join(key.split())
        info = describe_token(key) or {}
        seller_id = info.get("seller_id")
        if not seller_id or len(seller_id) > 100 or not info.get("has_analytics") or info.get("test"):
            raise ValueError("Для Wildberries нужен рабочий токен продавца с категорией «Аналитика».")
        if info["expires"] and info["expires"] <= datetime.utcnow():
            raise ValueError("Срок действия токена Wildberries истёк.")
    elif marketplace == "ozon" and not account:
        client_id = request.form.get("client_id", "").strip()
        if not re.fullmatch(r"[0-9]{1,32}", client_id) or not int(client_id):
            raise ValueError("Укажите числовой Client-Id кабинета Ozon.")
        seller_id = str(int(client_id))
    else:
        seller_id = account.seller_id
    if account is not None and account.seller_id != seller_id:
        raise ValueError("Новый ключ принадлежит другому кабинету. Добавьте его отдельно.")
    if seller_id == _primary_seller_id(marketplace):
        raise ValueError("Этот кабинет уже настроен как основной.")

    warehouse_id = request.form.get("source_warehouse_id", type=int)
    if warehouse_id is not None and not Warehouse.query.filter_by(id=warehouse_id, is_active=True).first():
        raise ValueError("Выберите действующий склад-отправитель.")
    if account is None:
        account = MarketplaceReturnAccount(marketplace=marketplace, seller_id=seller_id)
        db.session.add(account)
    account.name = name
    if key:
        account.api_key = key
    account.enabled = request.form.get("enabled") == "1"
    account.source_warehouse_id = warehouse_id
    db.session.commit()


@bp.route("/")
def index():
    state = request.args.get("state", "active")
    marketplace = request.args.get("marketplace", "")
    q = request.args.get("q", "").strip()
    selected_account = request.args.get("account", "")
    selected_address = request.args.get("address", "").strip()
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
    if selected_account == "main":
        query = query.filter(MarketplaceReturn.account_id.is_(None))
    elif re.fullmatch(r"[0-9]{1,10}", selected_account):
        query = query.filter_by(account_id=int(selected_account))
    addresses = {}
    for (raw_address,) in query.with_entities(MarketplaceReturn.pickup_point).distinct():
        if address := _pickup_address(raw_address):
            addresses.setdefault(address, []).append(raw_address)
    if selected_address:
        raw_addresses = addresses.get(selected_address)
        query = query.filter(MarketplaceReturn.pickup_point.in_(raw_addresses) if raw_addresses else false())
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
    rows = query.options(joinedload(MarketplaceReturn.account)).order_by(
        MarketplaceReturn.expires_at.asc(), MarketplaceReturn.id.desc(),
    ).limit(1000).all()
    syncs = {}
    for name in ("wb", "ozon"):
        syncs[name] = MarketplaceReturnSync.query.filter_by(marketplace=name, account_id=None).order_by(
            MarketplaceReturnSync.id.desc()
        ).first()
    account_rows = _account_rows()
    account_syncs = {
        account.id: MarketplaceReturnSync.query.filter_by(account_id=account.id)
        .order_by(MarketplaceReturnSync.id.desc()).first()
        for account in account_rows
    }
    purge_token = None
    if current_user.is_admin or current_user.role == "developer":
        purge_token = session.get("marketplace_returns_purge_token")
        if not purge_token:
            purge_token = secrets.token_urlsafe(32)
            session["marketplace_returns_purge_token"] = purge_token
    return render_template(
        "marketplace_returns/index.html", rows=rows, state=state,
        selected_marketplace=marketplace, q=q, syncs=syncs,
        pickup_addresses={row.id: _pickup_address(row.pickup_point) for row in rows},
        addresses=sorted(addresses, key=str.casefold), selected_address=selected_address,
        accounts=account_rows, account_syncs=account_syncs, selected_account=selected_account,
        purge_token=purge_token, sync_start=RETURNS_SYNC_START,
    )


@bp.route("/warehouse/<int:warehouse_id>")
def warehouse_stock(warehouse_id):
    """Полный список возвратов, числящихся на выбранном служебном складе."""
    warehouse = Warehouse.query.get_or_404(warehouse_id)
    if warehouse.code not in RETURN_WAREHOUSES and warehouse.code != "RETURN_FOREIGN" and warehouse.name != "Чужой":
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
    ensure_return_warehouses()
    account_id = request.form.get("account_id", type=int)
    if account_id is None:
        results = [_sync_one("wb"), _sync_one("ozon")]
    else:
        account = MarketplaceReturnAccount.query.filter_by(id=account_id, enabled=True).first_or_404()
        results = [_sync_one(account.marketplace, account)]
    for result in results:
        if result["ok"]:
            flash(
                f"{result['label']}: получено {result['received']}, новых {result['created']}",
                "success",
            )
        else:
            flash(f"{result['label']}: {result['error']}", "danger")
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


def _find_by_scan(code):
    sticker_match = func.lower(MarketplaceReturn.sticker_code) == code.lower()
    query = MarketplaceReturn.query.filter(
        MarketplaceReturn.is_active.is_(True),
        MarketplaceReturn.decision.is_(None),
        MarketplaceReturn.sticker_code.isnot(None),
        MarketplaceReturn.sticker_code != "",
        ~MarketplaceReturn.external_id.startswith(OZON_BOX_PREFIX),
        or_(
            sticker_match,
            MarketplaceReturn.tracking_number == code,
            MarketplaceReturn.external_id == code,
            MarketplaceReturn.external_id.endswith(f":{code}", autoescape=True),
            MarketplaceReturn.posting_number == code,
            MarketplaceReturn.product_barcode == code,
            MarketplaceReturn.offer_id == code,
            MarketplaceReturn.marketplace_product_id == code,
        ),
    )
    exact = query.filter(sticker_match)
    if exact.with_entities(MarketplaceReturn.account_id).distinct().limit(2).count() > 1:
        raise ValueError("Этот стикер найден в нескольких кабинетах. Проверьте номер отправления.")
    record = exact.order_by(MarketplaceReturn.id.desc()).first()
    if record is None:
        if query.with_entities(MarketplaceReturn.account_id).distinct().limit(2).count() > 1:
            raise ValueError("Код найден в нескольких кабинетах. Сканируйте стикер конкретного возврата.")
        record = query.order_by(MarketplaceReturn.id.desc()).first()
    return record


def _gs1_unit_key(code):
    """GTIN и серийный номер, без служебного префикса сканера и группы проверки."""
    code = _str(code).removeprefix("]d2").lstrip("\x1d")
    if code.startswith("(01)"):
        match = re.fullmatch(r"\(01\)([0-9]{14})\(21\)([!-~]{1,20}?)(?:\([0-9]{2,4}\).*)?", code)
    else:
        match = re.fullmatch(r"01([0-9]{14})21([!-~]{1,20})", code.split("\x1d", 1)[0])
    return match.groups() if match else None


def _wb_marked_returns(key):
    # GTIN позволяет отобрать кандидатов и для уже загруженных возвратов.
    # Серийный номер сравниваем целиком с учётом регистра после разбора JSON.
    candidates = MarketplaceReturn.query.filter(
        MarketplaceReturn.marketplace == "wb",
        MarketplaceReturn.is_active.is_(True),
        MarketplaceReturn.decision.is_(None),
        MarketplaceReturn.picked_up_at.isnot(None),
        MarketplaceReturn.raw_payload.contains(key[0]),
    )
    matches = []
    for candidate in candidates:
        try:
            data = json.loads(candidate.raw_payload)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict) and _gs1_unit_key(data.get("kiz")) == key:
            matches.append(candidate)
            if len(matches) == 2:
                break
    return matches


@bp.route("/scan", methods=["GET", "POST"])
def scan():
    record = None
    processed_record = None
    submitted = request.method == "POST"
    fields = request.form if submitted else request.args
    code = fields.get("barcode", "").strip()
    if fields.get("mode") == "unidentified":
        abort(400)
    if code:
        if submitted and re.fullmatch(r"bx[0-9]+", code, re.IGNORECASE):
            return _open_return_box(code)
        unit_key = _gs1_unit_key(code)
        matches = _wb_marked_returns(unit_key) if unit_key else []
        if matches:
            ozon_match = MarketplaceReturn.query.filter_by(
                marketplace="ozon", sticker_code=code, is_active=True, decision=None,
            ).first()
            if len(matches) != 1 or ozon_match is not None:
                flash("По коду маркировки найдено несколько возвратов. Используйте номер стикера.", "warning")
                return redirect(url_for("marketplace_returns.scan"))
            record = matches[0]
        else:
            try:
                record = _find_by_scan(code)
            except ValueError as exc:
                flash(str(exc), "warning")
                return redirect(url_for("marketplace_returns.scan"))
        if record is None and submitted and re.fullmatch(r"[0-9]{15,24}", code):
            return _open_return_box(code)
        if record is None:
            processed_query = MarketplaceReturn.query.filter(
                MarketplaceReturn.decision.isnot(None),
                MarketplaceReturn.sticker_code.isnot(None),
                MarketplaceReturn.sticker_code != "",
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
            processed_record = processed_query.order_by(MarketplaceReturn.id.desc()).first()
            if processed_record:
                flash("Этот возврат уже обработан и повторно недоступен", "warning")
            else:
                flash("Возврат с таким стикером не найден в актуальном списке", "danger")
    deferred_boxes = [
        (box, _box_remaining(json.loads(box.contents)))
        for box in OzonReturnBox.query.filter_by(finished_at=None).order_by(OzonReturnBox.id.desc())
    ]
    return render_template(
        "marketplace_returns/scan.html", record=record, decisions=DECISIONS,
        processed_record=processed_record,
        deferred_boxes=deferred_boxes,
    )


@bp.route("/<int:return_id>/decision", methods=["POST"])
def decide(return_id):
    record = MarketplaceReturn.query.get_or_404(return_id)
    if record.external_id.startswith(OZON_BOX_PREFIX):
        return redirect(url_for("marketplace_returns.box_scan"))
    if record.decision:
        flash("Решение по этому возврату уже принято", "warning")
        return redirect(url_for("marketplace_returns.scan"))
    decision = request.form.get("decision", "")
    if decision not in SORT_ACTIONS or request.form.get("source_mode") == "unidentified":
        abort(400)
    source = _decision_source(record)
    if record.account_id is not None and (source is None or not source.is_active):
        flash("Настройте склад-отправитель этого кабинета перед обработкой возврата.", "warning")
        return redirect(url_for("marketplace_returns.scan", barcode=record.sticker_code))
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
    document = _return_document_for_route(source, destination, current_user)
    _add_return_decision(record, decision, document)
    db.session.commit()
    flash(
        f"Решение сохранено: {DECISIONS[decision]}. Возврат добавлен в перемещение "
        f"{document.number}; завершите его в разделе «Перемещения» для отправки в 1С",
        "success",
    )
    return redirect(url_for("marketplace_returns.scan"))


def _add_return_decision(record, decision, document):
    record.decision = decision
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
        if action in SORT_ACTIONS and token["line"] is not None:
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
