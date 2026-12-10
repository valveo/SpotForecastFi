# SpotForecastFi

Open-source forecasts of the day-ahead electricity spot price for the Finnish (FI) bidding
zone, built mainly for steering consumption (hot water, EV charging, heating): the goal is
to find the cheap and expensive periods ahead, not to hit every price exactly.
Project plan: [PLAN.md](PLAN.md).

## Status

Data collection works: the forecast archiver (phase 0), the database (phase 1) and the
collector for Fingrid, ENTSO-E and Open-Meteo data (phase 2). The forecast itself, the
API and the Home Assistant sensor come in later phases.

| Service | Role |
|---|---|
| `archiver` | Raw archive of Fingrid forecasts (does not need the database) |
| `db` | PostgreSQL, internal network only, no published port |
| `migrate` | Applies database migrations on startup, then exits |
| `collector` | Every 15 min: imports archived forecasts, fetches actual wind, consumption and production from Fingrid and day-ahead prices (FI, SE1, SE3, EE) and generation unit outages (hourly) from ENTSO-E, and the newest ECMWF IFS weather run from Open-Meteo |

### Why the archiver first?

Fingrid's API serves only the latest version of each forecast. An honest backtest needs
the version that was available at decision time, so the archiver snapshots the wind,
solar and consumption forecasts every 15 minutes as raw files. The sooner it runs, the
sooner Fingrid's forecasts can be used as model features.

| Dataset | Content |
|---|---|
| 245 | Wind power forecast, 72 h, updated every 15 min |
| 246 | Wind power forecast for the next day |
| 247 | Solar power forecast, updated once a day |
| 248 | Solar power forecast, 72 h, updated every 15 min |
| 165 | Consumption forecast for the next day |
| 166 | Consumption forecast, 72 h, updated every 15 min |

## Getting started

You need Docker with Docker Compose and your own API credentials:

- Fingrid API key: register at https://data.fingrid.fi/instructions.
- ENTSO-E security token: register at https://transparency.entsoe.eu/ and request
  "Restful API access" by email to transparency@entsoe.eu. This can take a few days; the
  collector runs without it and skips prices until the token is set.

```sh
git clone https://github.com/valveo/SpotForecastFi.git
cd SpotForecastFi
cp .env.example .env        # set FINGRID_API_KEY, ENTSOE_API_TOKEN and POSTGRES_PASSWORD
docker compose up -d --build
docker compose logs -f archiver
```

Check the state:

```sh
docker compose ps                       # archiver: healthy
docker compose exec archiver python -m spotforecast healthcheck
```

The archive is stored in the named volume `archive`:

    fingrid/<dataset>/<YYYY-MM-DD>/<UTC timestamp>_p<page>.json.gz
    status.json

Each file holds the response exactly as received, the fetch time (UTC), the request
parameters and a SHA-256 checksum. The archive grows by roughly 1–3 MB a day.

### Price and consumption history

The collector only fetches recent data. Fetch history once (safe to rerun, every write is
idempotent):

```sh
docker compose run --rm collector backfill --since 2023-01-01
docker compose run --rm collector backfill --since 2023-01-01 --only prices
docker compose run --rm collector backfill --since 2023-01-01 --only outages
```

Weather history comes from Open-Meteo Single Runs (ECMWF IFS from 14 Mar 2024), the 00 and
12 UTC runs by default. Each run is stored with its initialisation time and, for history,
an availability time of initialisation + 6 h, so backtests only see runs that were
published by the decision time. Live runs use their real fetch time instead.

Generation unit outages (for example Olkiluoto and Loviisa nuclear units) keep every
revision of every message with its creation time, so a backtest sees only the outage
information that had been published by the decision time.

Prices are stored without tax in EUR/MWh at their original resolution (60 min before
1 Oct 2025, 15 min after). Realised Fingrid values are hourly before 13 Jun 2023.

### Backtest

Score the baseline models on the stored FI prices (needs price history, see above):

```sh
docker compose run --rm collector backtest --since 2025-10-01 --until 2026-11-30
```

For each decision day at 10:00 Finnish time (before that day's prices are published) the
models forecast D+1, D+2 and D+3, using only prices public at that moment. The table shows,
per day offset: how many of the forecast's 3 and 6 cheapest hours fall among the 6 and 12
actually cheapest (`cheapest_hit_3`, `cheapest_hit_6`), Spearman rank correlation, the
start error of the cheapest 3-hour block, regret (extra EUR/MWh paid for the 3-hour block
the forecast picked versus the best one, computed from 15-minute prices where they exist),
MAE, bias, RMSE, and the regret of always running at 01:00 for comparison.

### WeatherModel (local training)

The first learned model is a LightGBM median (P50) forecast from weather runs (temperature,
100 m wind, radiation, cloud cover at 11 points), lagged FI and neighbour prices, nuclear
outages known at the decision time, and calendar features. Train it from your own data and
score it on a locked test period against the baselines:

```sh
docker compose --profile trainer run --rm trainer train --since 2024-04-01 --until 2026-11-30
docker compose --profile trainer run --rm trainer backtest --since 2026-09-01 --until 2026-11-30 \
  --models weather:/data/models/<dir> last-week median-4w
```

The last 90 days are the locked test, the 60 days before them the validation period
(early stopping and the empirical P10/P90 band). The model is saved as LightGBM's text
format plus a JSON manifest with the feature list and a SHA-256 checksum; loading
refuses a changed file or a different feature schema.

### Backups

Database:

```sh
docker compose exec db pg_dump -U spotforecast -Fc spotforecast > spotforecast-$(date +%F).dump
docker compose exec -T db pg_restore -U spotforecast -d spotforecast --clean < spotforecast-<date>.dump
```

The archive cannot be fetched again later, so back it up:

```sh
docker run --rm -v spotforecastfi_archive:/data -v "$PWD":/backup debian:trixie-slim \
  tar czf /backup/archive-$(date +%F).tar.gz -C /data .
```

Restore the same way with `tar xzf archive-<date>.tar.gz -C /data`.

### Configuration

See [.env.example](.env.example). The main settings are `FINGRID_API_KEY`,
`POSTGRES_PASSWORD`, `ARCHIVE_DATASETS`, `ARCHIVE_INTERVAL_MINUTES` and
`ARCHIVE_RETENTION_DAYS` (0 keeps everything; keep it at 0 until the data has been
imported into the database).

The archiver makes six requests every 15 minutes (576 a day), well under Fingrid's limit
of 10,000 a day, and waits at least 2.1 s between requests.

## Development

```sh
uv sync
uv run pytest                      # database tests are skipped without TEST_DATABASE_URL
TEST_DATABASE_URL=postgresql+psycopg://postgres:pw@localhost:5432/spot_test uv run pytest
uv run ruff check . && uv run ruff format --check .
```

## Data sources and terms

Neither the repository nor the images contain third-party data. Each installation fetches
data with its own credentials, and the operator is responsible for each source's terms.

- Fingrid open data: https://data.fingrid.fi/ (CC BY 4.0, attribution "Fingrid").
  Check the terms before sharing the archive with anyone.
- Open-Meteo: https://open-meteo.com/ (data CC BY 4.0; the free API is for
  non-commercial use only, see https://open-meteo.com/en/terms).
- ENTSO-E Transparency Platform: https://transparency.entsoe.eu/ (see its terms and
  conditions; attribute "ENTSO-E Transparency Platform").

## License

[Apache-2.0](LICENSE). See also [NOTICE](NOTICE).
