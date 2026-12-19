# Карта PihtaGeshCalendar

Один гостевой дом сдаётся целиком. Django 5.2 на Python 3.12, приложение `booking`. Пути ниже относительно корня репозитория.

```mermaid
flowchart TD
    Browser[Телефон или компьютер] --> Caddy[Caddy · HTTPS]
    Caddy --> Web[web · Gunicorn · Django]
    Local[run_local.py · Waitress] --> Django
    Web --> Django[config/urls.py · представления и формы]
    Django --> Services[Брони · цены · расходы · отчёты]
    Django --> UI[Шаблоны · JS · CSS · Chart.js]
    Services --> DB[(SQLite · WAL)]
    Django --> Media[Фото в DATA_DIR/media]
    Django --> Market[Яндекс Путешествия · поиск]
    Worker[worker · sync_loop] --> Sync[iCal · Авито API · XMLCalendar]
    Django --> Sync
    Sync --> DB
    Sync --> TG[Telegram]
    DB --> Backup[backup_db · SQLite backup]
```

## Пути изменений

| Область | Вход и хранение | Кто ещё зависит |
|---|---|---|
| Запросы и права | `config/settings.py`, `config/urls.py`, `booking/middleware.py`, `permissions.py`, `accounts.py`, `context_processors.py` | Роли, приглашения, сессии, защита входа и видимость меню. Публичные маршруты включают приглашение, обложку, манифест и iCal с токеном |
| Календарь | `views.calendar_view`, `_build_month`, `workdays.py`, `ProductionYear`, XML в `booking/data/workdays/` | `calendar.html`, `calendar.js`, даты клининга, конфликты, выбор заезда и выезда |
| Бронь и гости | `views._booking_form_view` → `forms.BookingForm` → `services.save_booking` → `Booking`, `Guest`. `guests.py`, `phones.py` | Ручные брони, занятость, экспорт, платежи, статистика, поиск гостя. Внешние импорты идут собственными путями |
| Оплаты и залоги | `views.payment_add`, `payment_delete`, `record_payout`, `deposit_operation`, `booking_money.py` → `Payment`, `SecurityDeposit` | Долг и комиссия в `models.py`, карточки гостя и брони, `stats.py`, `expenses.py`, объединение дублей |
| Тарифы | `forms.py` → `PriceRule`, `House` → `pricing.PriceCalculator` | Календарь, предварительный расчёт суммы, Авито. `market_prices.py` обслуживает отдельные маршруты сравнения, `yandex_market.py` запрашивает предложения, `ComparableOffer` хранит ручные аналоги |
| Синхронизация | `ical.py`, `avito.py`, `avito_views.py`, `platforms.py`, `merge.py` → `Channel`, `AvitoAccount`, `LinkedEvent`, `Booking`, `SyncLog` | События площадок, подавление дублей, расчёты с гостем, предупреждения через `notify.py` |
| Архив броней | `import_views.py` → `importer.py` → `ImportBatch`, гости, брони, платежи | Предпросмотр, дополнение существующих броней, повтор и отмена загрузки RealtyCalendar |
| Финансы | `stats._load` и `_core` → `build_dashboard`, `build_comparison`, `expenses.monthly_results` | Выручка, загрузка, комиссии и себестоимость. Отчёт о прибыли зависит от подтверждённых расходов и налога |
| Расходы | `expense_import.parse_workbook` → `expenses.stage` → `Expense`. Взносы хранятся в `PayerContribution` | Подтверждение, группировка, `expense_stats.dashboard`, сравнение лет, окупаемость |
| Дом и интерфейс | `house.py`, `HousePhoto`, `booking/templates/booking/`, `booking/static/booking/`, `templatetags/booking_extras.py` | Обложка, фотографии, служебные сведения, темы. Внешние JS-файлы из-за CSP. Логотип собирается через `scripts/brand_assets.py` |

## Процессы и данные

- `docker-compose.yml` запускает Caddy, web и worker. В образе `Dockerfile` собирается статика WhiteNoise. При старте web применяет миграции, worker ждёт успешной проверки web. Оба используют общий каталог `/data`. Вход приложения задан в `config/wsgi.py`, также есть `asgi.py`.
- SQLite в `DATA_DIR/db.sqlite3`, режим WAL и транзакции IMMEDIATE. Граница записи важна для проверки пересечений и денежных операций. Файловый кэш живёт в `DATA_DIR/cache`. Исходные справочные файлы `booking/data/` входят в Git, рабочий каталог `data/` исключён.
- `booking/management/commands/sync_loop.py` по умолчанию каждые 600 секунд проверяет обновления производственного календаря, iCal и Авито. Между циклами проверяет отправку изменений Авито раз в 30 секунд. `sync_calendars` запускает iCal и Авито разово. Обе команды могут вызвать внешние изменения.
- `run_local.py` готовит локальную базу, статику и пользователя, запускает Waitress и фоновый поток iCal и XMLCalendar. Цикл Авито из контейнера здесь отсутствует. Упаковка для Windows — `scripts/build_windows.sh`.
- `backup_db` копирует SQLite через backup API. `scripts/offsite_backup.sh` отвечает за внешние копии базы и медиа, `scripts/harden_server.sh` меняет настройки хоста. Эти сценарии не входят в CI. `telegram_chat_id` — служебный поиск чата.
- Подробные правила и точки проверки собраны в [бизнес-правилах](rules.md). При изменении связей обнови карту вместе с кодом.
