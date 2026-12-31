# SpotForecastFi

Open-source forecasts of the day-ahead electricity spot price for the Finnish (FI) bidding
zone, built mainly for steering consumption (hot water, EV charging, heating): the goal is
to find the cheap and expensive periods ahead, not to hit every price exactly.
Project plan: [PLAN.md](PLAN.md).

The screenshots below use synthetic data.

![Prices view: confirmed prices, the hourly forecast for days 1-3 with its P10-P90 range, days 4-5 as 8-hour means and the cheapest 3-hour period](docs/screenshots/prices.png)

<details>
<summary>More screenshots</summary>

Total price with your own margin, transfer, electricity tax and VAT, with a per-hour
breakdown:

![Total price view with a tooltip breaking the price down](docs/screenshots/prices-total.png)

Accuracy of the forecasts made before the day-ahead auction:

![Accuracy view: confirmed price vs. the forecast made the day before, mean error per lead day](docs/screenshots/accuracy.png)

Fingrid wind, solar and consumption, net load and nuclear outages:

![Production view: wind, solar and consumption forecasts, net load and power plant outages](docs/screenshots/production.png)

</details>

## Status

The MVP (PLAN.md phases 0 to 6) is in place:

- Data collection: Fingrid forecasts and realised values, day-ahead prices and generation
  outages from ENTSO-E (primary) with Elering as the FI/EE price fallback, and ECMWF IFS
  weather runs from Open-Meteo.
- Backtesting against baselines, and the WeatherModel: LightGBM quantile models (P10, P50,
  P90) that forecast up to five days ahead, accepted per lead day.
- The forecast service with its REST API, the web UI (Vue 3, Finnish and English) and a
  Home Assistant sensor, including the total price from your own price profile and VAT.
- Signed prebuilt model releases that new installations fetch automatically.
- Docker images for amd64 and arm64 on GHCR.

| Service | Role |
|---|---|
| `archiver` | Raw archive of Fingrid forecasts (does not need the database) |
| `db` | PostgreSQL, internal network only, no published port |
| `migrate` | Applies database migrations on startup, then exits |
| `collector` | Every 15 min: imports archived forecasts, fetches actual wind, consumption and production from Fingrid and day-ahead prices (FI, SE1, SE3, EE) and generation unit outages (hourly) from ENTSO-E, FI and EE prices also from Elering (fallback), and the newest ECMWF IFS weather run from Open-Meteo |
| `model-updater` | At start and daily: installs signed prebuilt models from GitHub Releases into the `models` volume |
| `forecaster` | At :07 every hour: forecasts the hours after the last confirmed price, up to 72 h ahead and up to D+5 where the model is accepted and weather reaches |
| `api` | REST API, web UI and Home Assistant sensor, on `127.0.0.1:8000` by default |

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
- ENTSO-E security token (optional for prices, needed for outages): register at
  https://transparency.entsoe.eu/ and request "Restful API access" by email to
  transparency@entsoe.eu. This can take a few days. Without it FI/EE day-ahead prices
  come from Elering (on by default), and power plant outages are not fetched.
- `ADMIN_TOKEN` is optional for viewing; it is needed only to change settings in the UI.

```sh
git clone https://github.com/valveo/SpotForecastFi.git
cd SpotForecastFi
cp .env.example .env        # set FINGRID_API_KEY, POSTGRES_PASSWORD, API_DB_PASSWORD; optional ENTSOE_API_TOKEN, ADMIN_TOKEN
docker compose up -d --build   # builds from source; see "Image versions" for prebuilt images
docker compose logs -f collector
```

Then open http://127.0.0.1:8000/ for the web UI (API docs at `/docs`). The API listens on
`127.0.0.1` only by default; to reach it from other machines on your network (Home
Assistant, a phone), set `API_BIND=0.0.0.0` in `.env` and run `docker compose up -d`
again. The API has no login for reading, so do not expose it to the internet without a
reverse proxy that adds one. `ADMIN_TOKEN` is needed to save settings in the UI (price
profile, VAT table, time zone); without it they are read-only. Plain HTTP sends that token
in clear text, so on a LAN too, allow inbound access only from trusted clients and change
settings over HTTPS (a reverse proxy such as Caddy or Traefik) or from the host itself.

Forecasts start once there is a model and some data: `model-updater` installs the newest
signed release model, and until then (or without weather data) the forecaster shows the
four-week median baseline, marked `degraded`. No public model has been released yet (it
waits for enough ENTSO-E and weather history), so for now train your own (see
WeatherModel below) or use the baseline. A fresh installation shows confirmed prices
right away, but the baseline needs at least a week of price history (four weeks for the
full median) before it can forecast anything: run the [price backfill](#price-and-consumption-history) first. The
weather history is needed for backtests and your own training.

Check the state:

```sh
docker compose ps                       # archiver, collector, api: healthy
docker compose exec archiver python -m spotforecast healthcheck
docker compose exec collector python -m spotforecast healthcheck --collector
```

The collector writes each source's last success, last error and row count to
`status.json` in the `raw` volume. Its healthcheck fails when no cycle has run
recently or every enabled source is stale. A single stale source, for example prices
while ENTSO-E is down, prints `degraded: stale prices` but keeps the container healthy.
Sources without a key are `disabled` and never count. `collect --once` and `backfill`
exit with status 1 if any enabled source or chunk failed, so they can be scripted.

#### Image versions

`docker compose up -d` without `--build` pulls `ghcr.io/valveo/spotforecastfi:latest`
(amd64 and arm64), the newest release (a `vX.Y.Z` tag). There is no release yet: until
there is, or to follow `main`, set `SPOTFORECAST_VERSION=edge` in `.env`. To pin a release, set for example
`SPOTFORECAST_VERSION=0.1`.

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

The free Open-Meteo API allows 10 000 calls a day and counts one weather run for 11
locations as about 11 calls, so weather history takes several days. By default the
backfill makes at most 600 weather requests per UTC day (leaving room for live
collection) and then stops; run the same command again the next day to continue (runs
already stored cost nothing). Or let it run unattended until done:

```sh
docker compose run -d --name weather-backfill collector backfill --since 2024-04-01 \
  --only weather --wait-for-quota --newest-first
docker logs -f weather-backfill
```

Quickest route to a first model: training decides at 10:00 Finnish time, when the
newest run available is 00 UTC, so `--run-hours 0` fetches a trainable history for a
quarter of the quota (a year of 00 UTC runs is about 4 000 Open-Meteo calls, under one
day's free limit). Run it again later without the flag to fill in the other runs, which
the hourly forecaster uses.

`--newest-first` fetches the latest runs first and works back to `--since`, so the most
recent (and most relevant) history is ready for training while older runs still arrive.

`--weather-runs-per-day 0` removes the cap (with an API key, for example). When the API
reports its hourly or daily limit the backfill stops cleanly instead of marking runs
failed, or waits for the limit to reset with `--wait-for-quota`.

Weather history comes from Open-Meteo Single Runs (ECMWF IFS from 14 Mar 2024), the 00 and
12 UTC runs by default. Each run is stored with its initialisation time and, for history,
an availability time of initialisation + 6 h, so backtests only see runs that were
published by the decision time. Live runs use their real fetch time instead.

Open-Meteo serves a run while its far hours are still arriving. The collector therefore
fetches a run that came back short again, about once an hour until it is complete or a
day old, and stores the added hours with their own fetch time. `backfill` likewise
completes runs that were last fetched within a day of their initialisation.

Generation unit outages (for example Olkiluoto and Loviisa nuclear units) keep every
revision of every message with its creation time, so a backtest sees only the outage
information that had been published by the decision time.

Prices are stored without tax in EUR/MWh at their original resolution (60 min before
1 Oct 2025, 15 min after).

FI and EE prices are also fetched from Elering's open API (no key needed), so prices and
their history work before you have an ENTSO-E token. Both sources are stored; for each
area and day the API, backtests and training use ENTSO-E when it has that day and Elering
otherwise. SE1 and SE3 come only from ENTSO-E: a model trained without them sees those
features as missing, so train it again once ENTSO-E history is in. `ELERING_ENABLED=false`
turns Elering off. Realised Fingrid values are hourly before 13 Jun 2023.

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

The learned model is a set of LightGBM quantile forecasts (P10, P50, P90) from weather runs (temperature,
100 m wind, radiation, cloud cover at 11 points), lagged FI and neighbour prices, nuclear
outages known at the decision time, and calendar features. Train it from your own data and
score it on a locked test period against the baselines:

```sh
docker compose --profile trainer run --rm trainer train --since 2024-04-01 --until 2026-11-30
docker compose --profile trainer run --rm trainer backtest --since 2026-09-01 --until 2026-11-30 \
  --models weather:/data/models/<dir> last-week median-4w
```

`--target residual` trains on the deviation from the 4-week median of the same hour
(with the price features also taken relative to it) instead of the price itself, so a
shift in the price level between training and use (season, fuel prices, a gap in the
training data) does not turn into a constant forecast bias. `--target scaled` goes
one step further: it divides that deviation (and the relative price features) by
yesterday's price range, at least 20 EUR/MWh, so the forecast's daily swing follows how
volatile prices are now. A model trained on calmer years otherwise draws winter peaks
too flat. Compare them on the same locked test before choosing.

The last 90 days are the locked test, the 60 days before them the validation period
(early stopping, and calibrating P10..P90 per lead day so that about 80 % of prices fall
inside). The models are saved in LightGBM's text format plus a JSON manifest with the feature list and a SHA-256 checksum; loading
refuses a changed file or a different feature schema.

Forecasts reach D+5 (local days after today), but only hours that a weather run covers:
each hour uses the newest run available at the decision time that reaches it. Weather runs
are fetched 144 h long, which covers D+5 from the 00 UTC run (runs stored earlier are
120 h, enough for D+4). Nothing is filled in past the weather: those hours are not
forecast. Each lead day is judged separately (below), and the forecaster shows only the
lead days that beat the baselines; within the first 72 h a rejected lead day falls back to
the 4-week median baseline, marked `degraded`.

`train` ends with an acceptance check (PLAN.md section 9) on the locked test, for D+2:
the model must beat the best baseline in cheapest-3-hours hit rate, MAE and regret, on
the same test days (at least 30). A 10 % improvement is the target and is reported, not
required. The same rule is applied to every lead day D+1..D+5; the result, with the
accepted lead days, is stored in the manifest as `acceptance`.

### Prebuilt models (signed releases)

A new installation does not need its own history to forecast: `model-updater` fetches the
newest compatible model from this repository's GitHub Releases and the forecaster uses it
from its next run. Each release archive (`spotforecast-model-<schema>-<cutoff>-<sha>.tar.gz`,
LightGBM's text model plus `manifest.json` with the training cutoff, metrics and
checksum; no pickle) comes with a Sigstore bundle made by the
[model-release workflow](.github/workflows/model-release.yml) when the release is
published. Before a model is used the updater checks that the bundle was signed by that
workflow file, in this repository, for that release's tag (keyless signing with GitHub
OIDC, so there is no key to leak), unpacks only the two expected files, checks the
SHA-256 and feature schema by loading the model, and only then moves it into place with
one rename. A refused or failed download leaves the installed models untouched; the three
newest are kept, and a model that no longer loads is skipped in favour of the previous
one.

Settings: `MODEL_UPDATES=false` turns fetching off, `MODEL_PIN=<asset name>` installs one
release only, `MODEL_REPO` points at a fork. Your own model from the trainer is used when
no release model loads, or when `MODEL_DIR` pins it. Among your own models, one that
passed the acceptance check is preferred, then the newest by training time (not by
directory name); one that failed it is used only if nothing else loads. A directory whose
name starts with `.` is never picked up, which is a safe place for experiments.

With several local models (for example `--target level` and `--target residual`), the
forecaster picks a model per lead day: among those accepted for that day, the one with
the lowest regret on its locked test (the cheapest-period cost, the metric that matters
for steering consumption). The log line "lead days by model" shows the choice; each
forecast row records the model version that made it.

Check an archive by hand:

```sh
docker compose run --rm --no-deps -v "$PWD":/work:ro model-updater verify-model \
  /work/<archive> --bundle /work/<archive>.sigstore.json --tag <release tag>
```

Maintainers publish a model with `python -m spotforecast package-model <model dir>` and
attach the archive to a new release; the workflow signs it. Prefer a model trained on
ENTSO-E prices for a public release: `manifest.json` lists the price sources it was
trained on, and `package-model` warns about any other source. It also writes
`<archive>.md`, release notes with the acceptance result and the locked-test metrics of the
model and the baselines per lead day: paste it into the release description so the metrics
are published with the model. `package-model` refuses a
model that failed the acceptance check (`--force` overrides, for testing), and the release
workflow signs only models that pass it (`verify-model --require-accepted`).

### Forecast, API and web UI

The `forecaster` uses the newest signed release model that loads, then your own local
models, or the one directory named by `MODEL_DIR`. Without a model, or when weather data is missing, it falls back to
the four-week median baseline and marks those hours `degraded`, so the API always has
something to show. Open `http://127.0.0.1:8000/` for the web UI; the API docs are at `/docs`.

Level correction: each model's forecast (P10, P50 and P90 alike) is shifted by the mean
error of that model's own D+1 forecasts over the last `LEVEL_CORRECTION_DAYS` (default 14)
days with known prices. The past days are re-forecast from the model itself, so stored
forecasts never feed back. On the 2026 autumn test period this cut the bias from about
-30 to -4 EUR/MWh and left the cheapest-hours ranking unchanged; MAE rose by about
1 EUR/MWh. `train` reports this variant under `metrics.variants`. Set
`LEVEL_CORRECTION_DAYS=0` to turn it off.

The P10–P90 band is recalibrated from the same window. For each lead day, the model's
own band on the recent known days, re-forecast as it would have been issued that many
days earlier, is widened or narrowed so that about 10 % of hours fall below P10 and
10 % above P90 (asymmetric split-conformal). A band calibrated once on the training
validation period does not follow a change in price volatility; this does. `train`
prints and stores the band's coverage on the locked test period, with and without the
recalibration (`metrics.variants.band`). `LEVEL_CORRECTION_DAYS=0` turns this off as well.

`LEVEL_CORRECTION_MODE` is `linear` by default: it fits `actual ≈ scale × P50 − shift`
on the same recent D+1 hours (scale limited to 0.5–2.5), so a model whose peaks are
too flat after a regime change gets them stretched; a positive rescale leaves the hour
ranking unchanged. `shift` uses the shift alone. On the locked test period 2026-09-15..
12-13 (level model, 14-day window), `linear` against `shift` gave: D+1 MAE 26.7 vs 35.2
EUR/MWh, error on the day's three dearest hours -22 vs -33, MAE of the first six hours
17 vs 24, P10–P90 coverage 0.77–0.80 with a narrower band. `train` compares both with
7- and 14-day windows: coverage, width, MAE, bias and the error on each day's three
most expensive hours.

`LEVEL_ANCHOR_HOURS` (default `0`, off) anchors the start of the forecast to the
latest known prices. The calibrated forecast's mean error on the last six known hours
is added to the following hours, fading with `exp(-hours / LEVEL_ANCHOR_HOURS)`. That
removes the step at the boundary between confirmed prices and the forecast when the
level has just moved. `train` reports anchors of 6 and 24 hours (`start_mae` = error
on the first six hours of the day).

`LEVEL_CONTINUITY_HOURS` (default `0`, off) starts the forecast from the last confirmed
price itself. When the first forecast hour directly follows the last known price, the
gap between that price and the forecast's first hour is added to P10/P50/P90 with weight
`exp(-hours / LEVEL_CONTINUITY_HOURS)`, so the chart has no step at the boundary and the
forecast returns to the model's level over the next hours. It is applied after the level
correction and the anchor above, and the forecaster logs the gap it used.
The live forecaster uses the prices it has actually received, so the forecast follows
them from the first run after they arrive; training, backtests and all other parts of the
forecast still treat them as known only from 14:30 Finnish time.

The web UI (Finnish or English, following the browser; switch at the top right) has five views:

- **Prices**: confirmed prices and the 72 h forecast with its P10–P90 range, the price now,
  the cheapest 1–6 h periods and an hourly table; spot or total price, spot with or
  without VAT. Days 1–3 are shown hourly and days 4–5 as night (00–08), day (08–16)
  and evening (16–24) means, in the site time zone; their range is the mean of the hourly
  P10 and P90 values, not a calibrated interval for the block mean. A lead day the
  model was not accepted for, or a block the weather run does not fully cover, is left out.
- **Accuracy**: how the forecasts made before the day-ahead auction did against the
  confirmed prices: mean error 1–3 days ahead next to a naive guess (the same hour a week
  earlier), how often the actual price fell inside P10–P90, and how often the forecast's
  cheapest hours were the day's truly cheapest. It fills up day by day.
- **Production**: Fingrid wind, solar and consumption forecasts and realised values, the
  net load, and power plant outages (ENTSO-E) with the nuclear capacity they take out.
- **Status**: data source freshness and failures, installed models, recent forecast runs.
- **Settings**: your price profile, the VAT rate table and the installation settings
  (time zone, VAT on negative prices), see below.

The pages use hash routes (`/#/accuracy`), so the UI also works behind a reverse proxy
under a sub-path.

| Endpoint | Content |
|---|---|
| `GET /health` | `ok`, or `degraded` when the newest forecast is over 3 h old or no confirmed price covers the current time; active model, data freshness |
| `GET /api/v1/prices?start=&end=&area=FI` | Confirmed prices, native resolution (15 min since Oct 2025), ISO 8601 with offset, at most 31 days |
| `GET /api/v1/forecast?hours=72` | Newest forecast per hour, P50 with P10/P90 band |
| `GET /api/v1/timeline?hours=72&past_hours=0&day_ahead=false` | Confirmed prices followed by forecast hours; `state` is `confirmed`, `forecast`, `stale`, `degraded` or `unavailable`. `day_ahead=true` adds `day_ahead_forecast`: for confirmed hours, the forecast available before the day-ahead auction (lead 1) |
| `GET /api/v1/cheap-periods?hours=3&within=48&count=3` | Cheapest non-overlapping blocks, time-weighted |
| `GET /api/v1/ha/sensor?hours=3` | Compact payload for Home Assistant |
| `GET /api/v1/metrics?days=30` | Realised accuracy per lead day (1–3), naive reference, P10–P90 coverage, cheapest-hours hit rate, hourly lead-1 series |
| `GET /api/v1/production/forecast?hours=72&past_hours=24` | Wind, solar and consumption forecasts and realised values, net load, unavailable nuclear MW; hourly |
| `GET /api/v1/outages?days=14` | Generation outages (ENTSO-E A80) in FI that apply now or within `days` |
| `GET /api/v1/status` | Data source freshness and failures (no error texts), price coverage, models, recent forecast runs |
| `GET /api/v1/tariff-profile` | Your price profile (current version) |
| `PUT /api/v1/tariff-profile` | Save a new version; needs `Authorization: Bearer <ADMIN_TOKEN>` |
| `GET /api/v1/rates/vat` | VAT rate table: rows of `valid_from` (UTC) and rate %, plus `vat_on_negative` |
| `PUT /api/v1/rates/vat` | Replace the VAT rate table; needs the admin token |
| `GET /api/v1/settings` | Installation settings: `timezone` (default `Europe/Helsinki`), `vat_on_negative` (default `true`) |
| `PUT /api/v1/settings` | Save installation settings; needs the admin token |

Add `price_mode=total` to `/prices`, `/forecast`, `/timeline`, `/cheap-periods` or
`/ha/sensor` to get the total price from your price profile, with a breakdown per period
(`spot`, `margin`, `transfer`, `electricity_tax`, `vat`, `total_net`, `total_gross`, plus
`low_gross`/`high_gross` for the forecast range) and the profile version used. The cheapest
periods are then compared on the total with VAT, priced piece by piece where a period
crosses a transfer tariff boundary.

All prices in the API are stored and returned without VAT; VAT is added only in
`price_mode=total` and in the web UI's VAT toggle. All times are UTC intervals (ISO 8601
with offset); the API has no notion of a "day". Grouping into days and displaying times
use the installation's time zone (`timezone` setting), so a day can have 23 or 25 hours.
Market rules (the 12:00 CET day-ahead auction, transfer tariff windows) stay in Finnish
time.

Spot prices are c/kWh without VAT, transfer fees or margins. Forecast hours are a guide for
planning, not a promise: check `state` before acting on one.

The API listens only on the host's loopback address. To reach it from Home Assistant on
another machine, set `API_BIND` in `.env` to the host's LAN address and keep the port
closed from the internet: the API has no authentication.

### Price profile (total price)

Open **Settings** in the web UI (`http://127.0.0.1:8000/#/settings`) and enter, in c/kWh, your contract's retail margin,
the transfer fee (one price or local-time windows such as night 22:00-07:00 or a winter
weekday rate) and the electricity tax, and for each fee whether the value
you entered includes VAT. Nothing is looked up for you, and an empty field is not taken
as zero: the total price stays unavailable until every field is filled (enter 0 where a
fee really is zero). Only the variable unit price is covered; monthly and capacity fees
are not.

Saving needs `ADMIN_TOKEN` from `.env` (empty keeps saving off). Each save is a new
version: the first one applies to all history, later ones from the moment they are
saved, so older periods keep the profile that was valid then. Spot prices and forecasts
are never changed by the profile.

VAT is not part of the profile (its old `vat_rate` field is ignored). It comes from a dated
table: each row applies from its `valid_from` until the next row, and every period gets the
rate in force at its start, history included. The table starts with the Finnish rates for
electricity: 24 % until 30.11.2022, 10 % 1.12.2022-30.4.2023, 24 % 1.5.2023-31.8.2024 and
25.5 % from 1.9.2024. Add a row in **Settings** when the rate changes. By default VAT is
also applied to negative prices (-2.00 c becomes -2.51 c), as a credit is taxed like a
charge; turn `vat_on_negative` off if your contract leaves negative hours without VAT.
The setting looks at the hour's total (spot + margin + transfer + tax), not the spot price
alone: an hour with a negative spot price but a positive total always pays VAT on the
total. Check how your own retailer bills negative hours before relying on either choice.

### Home Assistant

A REST sensor (in `configuration.yaml`) that polls every 10 minutes:

```yaml
rest:
  - resource: http://spotforecast.lan:8000/api/v1/ha/sensor?hours=3
    scan_interval: 600
    sensor:
      - name: Spot price
        unique_id: spotforecast_price
        value_template: "{{ value_json.state }}"
        unit_of_measurement: "c/kWh"
        json_attributes:
          - price_mode
          - price_state
          - next_hours
          - cheapest_start
          - cheapest_end
          - cheapest_mean
      - name: Spot cheapest 3 h start
        unique_id: spotforecast_cheapest_start
        value_template: "{{ value_json.cheapest_start }}"
        device_class: timestamp
```

Add `&price_mode=total` to the resource to get the total price with VAT instead (the
sensor's `state` and `next_hours` prices, and the cheapest period). An automation can
then start the water heater at `sensor.spot_cheapest_3_h_start`
(a time trigger on a timestamp sensor). `next_hours` holds up to 48 hours with their
`state`, so a chart card (for example ApexCharts card with `data_generator` mapping
`entity.attributes.next_hours` to `[start, price]`) can show confirmed and forecast
hours apart.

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

See [.env.example](.env.example) for every setting with its default. The main ones:

| Setting | Purpose |
|---|---|
| `FINGRID_API_KEY` | Fingrid open data key (archiver and collector) |
| `ENTSOE_API_TOKEN` | ENTSO-E security token; optional for FI/EE prices when Elering is on, required for outages |
| `ELERING_ENABLED` | FI/EE prices from Elering as a fallback (default `true`) |
| `OPEN_METEO_API_KEY` | Optional, for the commercial Open-Meteo API |
| `POSTGRES_PASSWORD`, `API_DB_PASSWORD` | Database owner and the API's read-mostly role |
| `ADMIN_TOKEN` | Bearer token for saving the price profile, VAT table and settings (optional for viewing; use HTTPS) |
| `API_BIND`, `API_PORT` | Where the API and web UI listen (default `127.0.0.1:8000`) |
| `SPOTFORECAST_VERSION` | Image tag: `latest`, `edge` or a release such as `0.1` |
| `MODEL_UPDATES`, `MODEL_PIN`, `MODEL_REPO`, `MODEL_DIR` | Prebuilt model fetching, see above |
| `LEVEL_CORRECTION_DAYS` | Forecaster level correction window in days, `0` = off (default 14) |
| `LEVEL_CORRECTION_MODE` | `linear` (default, also rescales peaks) or `shift` |
| `LEVEL_ANCHOR_HOURS` | Fade-out of the anchor to the latest known prices in hours, `0` = off |
| `LEVEL_CONTINUITY_HOURS` | Fade-out of the start from the last confirmed price in hours, `0` = off |
| `ARCHIVE_DATASETS`, `ARCHIVE_INTERVAL_MINUTES`, `ARCHIVE_RETENTION_DAYS` | Fingrid archive; retention 0 keeps everything (keep it at 0 until the data has been imported into the database) |

Each container gets only the settings and secrets it needs. `docker-compose.yml`
passes them one by one instead of sharing the whole `.env`. The archiver never sees the
database password, and the API has no data-source keys. The API logs in as the
database role `spotforecast_api`, which `migrate` creates or updates from
`API_DB_PASSWORD`. It can read every table but write only the price profile. Upgrading an existing installation: add `API_DB_PASSWORD` to `.env`,
then run `docker compose up -d`.

The archiver makes six requests every 15 minutes (576 a day), well under Fingrid's limit
of 10,000 a day, and waits at least 2.1 s between requests.

## Development

```sh
uv sync
uv run pytest                      # database tests are skipped without TEST_DATABASE_URL
TEST_DATABASE_URL=postgresql+psycopg://postgres:pw@localhost:5432/spot_test uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The web UI is in `frontend/` (Vue 3, TypeScript, Vite, ECharts; Node 22). The Docker image
builds it; for a source install or UI work:

```sh
cd frontend
npm ci
npm run dev        # http://localhost:5173, proxies /api to SPOTFORECAST_API (default http://127.0.0.1:8000)
npm run build      # type check, then build into spotforecast/web/ui, which the API serves
npm test
```

Without a build, `/` explains how to make one; the API itself works either way.

## Data sources and terms

Neither the repository nor the images contain third-party data. Each installation fetches
data with its own credentials, and the operator is responsible for each source's terms.

- Fingrid open data: https://data.fingrid.fi/ (CC BY 4.0, attribution "Fingrid").
  Check the terms before sharing the archive with anyone.
- Open-Meteo: https://open-meteo.com/ (data CC BY 4.0; the free API is for
  non-commercial use only, see https://open-meteo.com/en/terms).
- ENTSO-E Transparency Platform: https://transparency.entsoe.eu/ (see its terms and
  conditions; attribute "ENTSO-E Transparency Platform").
- Elering open data: https://dashboard.elering.ee/ (Nord Pool day-ahead prices published
  by Elering; no licence is stated, so use it for your own installation only and do not
  redistribute the data).

## License

[Apache-2.0](LICENSE). See also [NOTICE](NOTICE).
