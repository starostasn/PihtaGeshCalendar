"""Федеральная пятидневка. XMLCalendar перечисляет исключения из обычной недели."""
import logging
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree as ET

import requests
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from .models import ProductionYear

SOURCE = "https://raw.githubusercontent.com/xmlcalendar/data/master/ru/{}/calendar.xml"
BUNDLED = Path(__file__).parent / "data" / "workdays"
HOLIDAYS = {f"01.{day:02d}" for day in range(1, 9)} | {"02.23", "03.08", "05.01", "05.09", "06.12", "11.04"}
WEEKEND = ("weekend", "вых", "Выходной")
log = logging.getLogger(__name__)


def parse_year(content, year):
    root = ET.fromstring(content)
    if root.tag != "calendar" or root.get("year") != str(year) or root.get("country", "ru") != "ru":
        raise ValueError("Другой год или страна")
    revision = datetime.strptime(root.attrib["date"], "%Y.%m.%d").date()
    names = {node.attrib["id"]: node.attrib["title"] for node in root.findall("holidays/holiday")}
    days = {}
    holidays = set()
    for node in root.findall("days/day"):
        key = node.attrib["d"]
        when = datetime.strptime(f"{year}.{key}", "%Y.%m.%d").date()
        if when.strftime("%m.%d") != key or key in days:
            raise ValueError("Некорректная или повторная дата")
        kind = node.attrib["t"]
        if kind == "1" and node.get("f"):
            origin = datetime.strptime(f"{year}.{node.attrib['f']}", "%Y.%m.%d")
            value = ("transfer", "↔", f"Выходной перенесён с {origin:%d.%m}")
        elif kind == "1" and node.get("h"):
            value = ("holiday", "★", names[node.attrib["h"]])
            holidays.add(key)
        elif kind == "1":
            value = WEEKEND
        elif kind == "2":
            label = "Рабочая суббота, сокращена на час" if when.weekday() == 5 else "Рабочее воскресенье, сокращено на час" if when.weekday() >= 5 else "Рабочий день сокращён на час"
            value = ("short", "−1ч", label)
        elif kind == "3":
            value = ("working", "раб", "Рабочий день по переносу")
        else:
            raise ValueError("Неизвестный тип дня")
        days[key] = value
    if not HOLIDAYS.issubset(holidays):
        raise ValueError("Неполный годовой календарь")
    return revision, days


@lru_cache(maxsize=32)
def bundled(year):
    path = BUNDLED / f"{year}.xml"
    return parse_year(path.read_bytes(), year) if path.is_file() else (None, {})


def local_years(first, last):
    years = range(first.year, last.year + 1)
    saved = ProductionYear.objects.in_bulk(years)
    return {y: (saved[y].revision, saved[y].days) if y in saved else bundled(y) for y in years}


def day_info(when, calendars):
    revision, days = calendars[when.year]
    value = days.get(when.strftime("%m.%d"))
    if not value and when.weekday() >= 5:
        value = WEEKEND if revision else ("weekend", "сб/вс", "Суббота или воскресенье · переносы не подтверждены")
    if value:
        return dict(kind=value[0], mark=value[1], label=value[2])
    return None


def refresh_year(year):
    source = SOURCE.format(year)
    response = requests.get(source, timeout=(3, 5))
    response.raise_for_status()
    revision, days = parse_year(response.content, year)
    with transaction.atomic():
        existing = ProductionYear.objects.select_for_update().filter(pk=year).first()
        previous = existing.revision if existing else bundled(year)[0]
        if previous and revision < previous:
            raise ValueError("Источник вернул более старую редакцию")
        ProductionYear.objects.update_or_create(year=year, defaults=dict(revision=revision, days=days, source=source))


def update_year(year):
    try:
        refresh_year(year)
        return True
    except (requests.RequestException, ET.ParseError, ValueError, KeyError) as exc:
        log.warning("Производственный календарь %s: %s", year, exc)
        return False


def refresh_due():
    current = timezone.localdate().year
    for year in range(current - 1, current + 2):
        if ProductionYear.objects.filter(pk=year, checked_at__gt=timezone.now()-timedelta(days=7)).exists():
            continue
        if cache.add(f"production-calendar-attempt-{year}", True, 6 * 3600):
            update_year(year)
