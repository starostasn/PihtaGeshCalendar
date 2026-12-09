"""Read-only comparison with dated offers from Yandex Travel's partner API."""
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from time import sleep
from urllib.parse import urlsplit

import requests


@dataclass
class Listing:
    item_id: str
    title: str
    area: int
    total: int
    url: str


class SearchUnavailable(Exception):
    pass


def fetch(path, token, **params):
    for attempt in range(2):
        response = requests.get(
            f"https://whitelabel.travel.yandex-net.ru/hotels/{path}/",
            params=params, headers={"Authorization": f"OAuth {token}"}, timeout=(2, 4),
            allow_redirects=False,
        )
        response.raise_for_status()
        data = response.json()
        if data.get("complete", True):
            return data
        if not attempt:
            sleep(0.3)
    raise SearchUnavailable("Площадка ещё подбирает предложения. Повторите поиск позже.")


def find_house(snippet, rooms, low, high, area):
    choices = []
    for room in rooms:
        name = room.get("name") or ""
        if not re.match(r"^(?:(?:отдельный|загородный|двухэтажный|гостевой)\s+)?(?:дом|коттедж|шале|вилла|бунгало)\b", name, re.I):
            continue
        if re.search(r"\b(?:номер|комнат[ауы]|часть|этаж|апартаменты)\b", name, re.I):
            continue
        size = room.get("area") or {}
        meters = size.get("value")
        if size.get("unit") != "SQUARE_METERS" or not isinstance(meters, (int, float)) or not low <= meters <= high:
            continue
        for offer in room.get("offers", []):
            price = offer.get("price") or {}
            total = price.get("value")
            if offer.get("is_corporate") or price.get("currency") != "RUB" or type(total) is not int or total <= 0:
                continue
            url = snippet.get("landing_url") or offer.get("booking_url") or ""
            if urlsplit(url).scheme == "https" and urlsplit(url).hostname:
                choices.append(Listing(str(snippet["hotel_id"]), f"{snippet['name']} · {name}", meters, total, url))
    return min(choices, key=lambda x: (abs(x.area-area), x.total), default=None)


def search(house, start, checkout, guests, low, high):
    token = os.environ.get("YANDEX_TRAVEL_TOKEN")
    if not token:
        return [], "Для автоматического поиска подключите партнёрский доступ Яндекс Путешествий."
    params = dict(checkin_date=start.isoformat(), checkout_date=checkout.isoformat(), adults=guests)
    try:
        regions = fetch("suggest", token, query="Шерегеш", hotel_limit=0).get("regions", [])
        region = next((r for r in regions if r.get("name", "").casefold() == "шерегеш"), None)
        if not region:
            return [], "Яндекс не нашёл регион Шерегеш."
        page = fetch("search", token, geo_id=region["geo_id"], page_limit=50, **params)
        candidates = {}
        for hotel in page["hotel_snippets"]:
            location = hotel.get("location") or {}
            if (location.get("settlement") or {}).get("name", "").casefold() != "шерегеш":
                continue
            if hotel.get("top_offers") and hotel.get("name", "").casefold() != house.name.casefold():
                candidates[hotel["hotel_id"]] = hotel

        def lookup(hotel):
            try:
                rooms = fetch("hotel/offers", token, hotel_id=hotel["hotel_id"], **params)["rooms"]
                return find_house(hotel, rooms, low, high, house.area_m2), True
            except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError, SearchUnavailable):
                return None, False

        with ThreadPoolExecutor(max_workers=6) as pool:
            checked = list(pool.map(lookup, list(candidates.values())[:12]))
        rows = [row for row, ok in checked if row]
        notice = "Часть предложений площадки не удалось проверить." if any(not ok for _, ok in checked) else ""
        return sorted(rows, key=lambda x: (abs(x.area-house.area_m2), x.item_id))[:5], notice
    except SearchUnavailable as exc:
        return [], str(exc)
    except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
        return [], "Не удалось получить цены Яндекс Путешествий. Проверьте доступ и повторите поиск."
