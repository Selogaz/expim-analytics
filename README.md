# EXPIM — прототип управленческой аналитики

Себестоимость по FIFO, остатки и P&L по товарам и маркетплейсам (Ozon, Wildberries) с детализацией каждого показателя.

## Запуск

Нужен Python ≥ 3.10.

```bash
git clone https://github.com/Selogaz/expim-analytics.git && cd expim-analytics
uv run uvicorn app.main:app
# без uv: python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt && uvicorn app.main:app
```

Открыть http://127.0.0.1:8000 — база создаётся и заполняется тестовыми данными при первом запуске.

Тесты: `uv run pytest -q`

## Проверка на изменённых данных

- Формы «+ Поступление» / «+ Продажа» в интерфейсе — показатели пересчитываются сразу.
- Свои исходные данные: правка `data/seed_receipts.json`, `data/mock/*.json` (имитация API Ozon/WB) и кнопка «Сбросить к тестовым данным».

На тестовых данных: выручка 6 900 ₽, себестоимость 4 000 ₽, расходы 1 290 ₽, прибыль 1 610 ₽ (23,3 %), в остатках 2 800 ₽.

## Ответы по заданиям

1. Архитектура и структура БД — [docs/architecture.md](docs/architecture.md), DDL — [app/schema.sql](app/schema.sql)
2. Прототип — этот репозиторий; SQL-запрос отчёта — [app/sql/pnl_report.sql](app/sql/pnl_report.sql)
3. Развитие и эксплуатация — [docs/answers.md](docs/answers.md)

## Ограничения

- Возвраты описаны в модели данных, но в прототипе не реализованы.
- Операции можно только добавлять (без редактирования и удаления); нет авторизации.
- API маркетплейсов имитируются JSON-файлами.
