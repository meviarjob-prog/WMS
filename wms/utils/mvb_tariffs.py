"""Тарифы из прайс-листов МВБ для Ozon, WB, Яндекс Маркета и Lamoda."""

import re
from collections import defaultdict


# Стоимость коробов хранится по городу. Ставки общих для площадок городов
# в таблицах совпадают. В строке указываем город и варианты его названия.
BOX_TARIFFS = (
    (
        {1: 550, 11: 420},
        (
            "Гривно", "Ногинск", "Ногинск Парк", "Петровское", "Софьино",
            "Хоругвино", "Пушкино", "Пушкино 1", "Пушкино 2", "Домодедово",
            "Ватутинки", "Жуковский", "Обухово", "Радумля", "Радумля 2",
            "Никольское", "Никольское 2", "Подольск", "Подольск 4", "Домодедово 2",
            "Коледино", "Истра", "Тула", "Софьино Быково",
        ),
    ),
    ({1: 600, 11: 420}, ("Казань", "Казань Столбище", "Самара")),
    (
        {1: 750, 11: 550},
        (
            "Санкт-Петербург", "СПб Софийская", "Бугры", "Шушары", "Шушары 2",
            "Колпино", "Порошкино", "Красный Бор",
        ),
    ),
    ({1: 450, 11: 400}, ("Ростов 2", "Воронеж 2")),
    (
        {1: 950, 11: 750, 16: 690},
        ("Екатеринбург", "Екатеринбург Новый", "ЕКБ Перспективный", "ЕКБ Черняховского"),
    ),
    (
        {1: 650, 11: 480},
        ("Нижний Новгород", "Нижний Новгород 1", "Нижний Новгород 2",
         "Ярославль", "Тверь", "Рязань", "Владимир"),
    ),
    ({1: 300}, ("Краснодар", "Краснодар Южный 1", "Тахтамукай", "Адыгея")),
    ({1: 330}, ("Крыловская",)),
    ({1: 1050, 11: 870, 16: 790}, ("Уфа",)),
    ({1: 150}, ("Невинномысск",)),
)

PALLET_PRICE_KEY = "mvb_pallet_price"
PALLET_PRICE = 500
WB_PETERSBURG_PALLET_PRICE = 550


def tariff_city_key(name):
    name = re.sub(r"[-–—]", " ", (name or "").lower().replace("ё", "е"))
    name = re.sub(r"\b(?:сц|рфц|спб|fbo/fbs)\b", " ", name)
    name = " ".join(name.split()).replace("софино", "софьино")
    return re.sub(r"^ниж новгород\b", "нижний новгород", name)


def pallet_price_for(marketplace, destination, default):
    if marketplace == "wb" and tariff_city_key(destination) in {"шушары", "шушары 2", "красный бор"}:
        return WB_PETERSBURG_PALLET_PRICE
    return default


def apply_reference_tariffs(db, pickup_zones):
    """Однократно обновляет городские ступени и стандартные зоны забора."""
    from ..models import AppSetting, MvbCity, MvbPickupZone, MvbPriceTier

    version = "mvb_reference_tariffs_v1"
    if db.session.get(AppSetting, version) is not None:
        return

    cities_by_key = defaultdict(list)
    for city in MvbCity.query.all():
        cities_by_key[tariff_city_key(city.name)].append(city)
    for prices, names in BOX_TARIFFS:
        for name in names:
            cities = cities_by_key[tariff_city_key(name)]
            if not cities:
                city = MvbCity(name=name)
                db.session.add(city)
                db.session.flush()
                cities.append(city)
            for city in cities:
                existing = set()
                for tier in MvbPriceTier.query.filter_by(kind="sc", city_id=city.id).order_by(MvbPriceTier.id):
                    if tier.min_boxes not in prices or tier.min_boxes in existing:
                        db.session.delete(tier)
                    else:
                        tier.price_per_box = prices[tier.min_boxes]
                        existing.add(tier.min_boxes)
                for threshold in prices.keys() - existing:
                    db.session.add(MvbPriceTier(
                        kind="sc", city_id=city.id, min_boxes=threshold, price_per_box=prices[threshold],
                    ))

    zones = {tariff_city_key(zone.name): zone for zone in MvbPickupZone.query.all()}
    for name, price in pickup_zones:
        zone = zones.get(tariff_city_key(name))
        if zone is None:
            db.session.add(MvbPickupZone(name=name, price=price))
        else:
            zone.price = price

    standard = db.session.get(AppSetting, PALLET_PRICE_KEY) or AppSetting(key=PALLET_PRICE_KEY)
    standard.value = str(PALLET_PRICE)
    db.session.add_all([standard, AppSetting(key=version, value="1")])
    db.session.commit()
