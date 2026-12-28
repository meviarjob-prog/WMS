"""Направления из таблиц графика поставок МВБ."""

from .mvb_tariffs import tariff_city_key


REFERENCE_DESTINATIONS = {
    "ozon": (
        "Софьино", "Гривно", "Ногинск", "Хоругвино", "Домодедово",
        "Пушкино 1", "Пушкино 2", "Петровское", "Ватутинки", "Жуковский",
        "Казань", "Самара", "Ростов", "Ростов 2", "СПб Софийская", "Бугры",
        "Шушары", "Колпино", "Порошкино", "Невинномысск", "Краснодар Южный 1",
        "Екатеринбург Новый", "Воронеж 2", "Ярославль", "Тверь",
        "Нижний Новгород 1", "Нижний Новгород 2", "Уфа",
    ),
    "wb": (
        "Обухово", "Радумля", "Радумля 2", "Никольское", "Никольское 2",
        "Подольск 4", "Домодедово 2", "Коледино", "Тула", "Истра",
        "Ногинск Парк", "Софьино", "Рязань", "Ярославль", "Владимир",
        "Тверь", "Казань", "Казань Столбище", "Самара", "Крыловская",
        "Тахтамукай", "Адыгея", "Невинномысск", "ЕКБ Перспективный",
        "ЕКБ Черняховского", "Шушары", "Шушары 2", "Красный Бор",
    ),
    "yandex": ("Софьино", "Ростов 2"),
    "lamoda": ("Софьино", "Софьино Быково"),
}


def seed_reference_destinations(db, preset_schedule):
    """Добавляет отсутствующие пункты и графики для них при первом запуске."""
    import json

    from ..models import AppSetting, MvbCity, MvbDestination

    version = "mvb_reference_destinations_v1"
    if db.session.get(AppSetting, version) is not None:
        return

    cities = {tariff_city_key(city.name): city for city in MvbCity.query.order_by(MvbCity.id)}
    existing = {
        (dest.marketplace, tariff_city_key(dest.value))
        for dest in MvbDestination.query.all()
    }
    for marketplace, names in REFERENCE_DESTINATIONS.items():
        for name in names:
            key = tariff_city_key(name)
            if (marketplace, key) in existing:
                continue
            city = cities.get(key)
            if city is None:
                city = MvbCity(name=name)
                db.session.add(city)
                cities[key] = city
            schedule = preset_schedule(marketplace, city.name)
            db.session.add(MvbDestination(
                marketplace=marketplace,
                city=city.name,
                schedule_json=json.dumps(schedule, ensure_ascii=False) if schedule else None,
            ))
    db.session.add(AppSetting(key=version, value="1"))
    db.session.commit()
