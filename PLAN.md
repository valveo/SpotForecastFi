# SpotForecast FI – project plan
11 Dec 2026 | Version 1.5 (5-day forecast instead of 7 days; v1.4 = English translation of v1.3)

## 1. Goal and scope
An open-source system for forecasting the day-ahead electricity spot price of the Finnish (FI) bidding zone. Anyone can install it on their own server with Docker containers and use it however they like. The main use is steering consumption (e.g. hot water, EV charging, heating): what matters most is spotting the coming cheap and expensive periods, not hitting every price exactly.

First version: 72 h hourly forecast, with confirmed 15-minute prices as a separate series; a 5-day forecast later (D+4 and D+5 shown as blocks with an uncertainty range). A 15-minute forecast only once its added value has been tested. The spot forecast itself, training and market price data stay in EUR/MWh without tax; the user interface converts to c/kWh (EUR/MWh / 10). Already in the MVP the user can define their own contract's retail margin, variable network (transfer) fee, electricity tax and VAT rate. The service shows the spot price and each price component separately, plus their sum (total price without and with VAT). Negative spot and total prices are kept, and the user's settings never affect the market price forecast itself.

### User price profile (MVP)
- Retail margin, transfer fee and electricity tax (including the security of supply fee if the user wants): c/kWh values entered by the user. No automatic tariff or tax lookup and no assumption about the user's contract.
- For each fee the user chooses whether the entered value excludes or includes VAT. The user enters the VAT rate as a percentage; values including VAT are normalised to VAT-exclusive by dividing by (1 + VAT/100). VAT is added once, to the computed VAT-exclusive total. The user is responsible for entering values matching their own bill.
- The transfer fee can be fixed or depend on day, night, weekday and, if needed, season. Tariff periods get unambiguous local-time (Europe/Helsinki) boundaries, a default price and possible exceptions; overlapping or gapped rules are rejected. Daylight saving time is handled.
- Calculation per period: spot_snt = spot_eur_mwh / 10; total_net = spot_snt + margin_net + transfer_net + electricity_tax_net; vat = total_net × vat_rate / 100; total_gross = total_net + vat. The same additions apply to the lower and upper bounds of the forecast. Rounding only at display time.
- The breakdown shows spot, retail margin, transfer, electricity tax, VAT, total without VAT and total with VAT. The user can switch the total price view on or off. Settings are stored locally and never sent to data sources.
- Spot view by default; additional fees are unknown until the user enters them. A missing setting is not interpreted as a real zero fee; zero can be entered explicitly. Confirmed and forecast prices use the same price profile. "Total price" here means the variable, consumption-dependent unit price; fixed monthly fees and capacity fees are not part of it or of the optimisation.

Next-day prices are normally published around 13:55 Finnish time (Nord Pool's normal result time 12:55 CET); data provider delays and exceptional situations are taken into account. A price is marked confirmed only when it has actually been received, never based on the clock. Source: https://support.nordpoolgroup.com/support/solutions/articles/8000077444-about-the-day-ahead-auction-in-nordics-baltics. Already published prices are not forecast, so the actual forecasting task is the delivery days whose prices are not yet known: D+1 before publication, D+2 and D+3. The MVP's 72 h is a rolling window from the forecast time; D+3 does not always fit entirely. Delivery-day metrics are computed only for full days, or partial days are reported separately.

## 2. Open source and distribution
- Code in a public GitHub repository, licensed under Apache-2.0 (decided 10 Dec 2026).
- Distributed as a Docker Compose stack. The user copies `.env.example` → `.env`, adds their own API keys and runs `docker compose up -d`.
- GitHub Actions builds images into GitHub Container Registry (GHCR) for every release, for amd64 and arm64 (Raspberry Pi users).
- The maintainer's own environment: a VirtualBox virtual machine (Debian) + Docker, with WSL on Windows for local testing. Any Docker host works.
- The repository and images contain no third-party data whose terms do not allow redistribution. Each installation fetches the data itself with its own credentials, and the user is responsible for the sources' terms of use. Before a prebuilt model is published, the training data terms are checked separately for distributing model weights and derived data. If the rights are unclear, a model trained on that data is not distributed; local training is offered instead. The README lists the sources, their licenses and required attributions.
- Data sources are swappable (collector interface), so a non-commercial source can be replaced with another.
- Later: a Home Assistant add-on built from the same images.

## 3. Software
| Software | Use | Link |
|---|---|---|
| Docker / Docker Compose | Distribution and runtime | https://docs.docker.com/compose/ |
| Debian | Maintainer's VM and image base (slim) | https://www.debian.org/ |
| Python 3.11+ | Collection, modelling | https://www.python.org/ |
| LightGBM | Primary regression, quantiles | https://lightgbm.readthedocs.io/ |
| XGBoost | Comparison model, only if a benefit is shown | https://xgboost.readthedocs.io/ |
| scikit-learn | Baseline models, metrics | https://scikit-learn.org/ |
| Pandas / NumPy | Time series | https://pandas.pydata.org/ / https://numpy.org/ |
| HTTPX | HTTP client | https://www.python-httpx.org/ |
| PostgreSQL | Database (own container) | https://www.postgresql.org/ |
| SQLAlchemy / Alembic | Database layer, migrations | https://www.sqlalchemy.org/ / https://alembic.sqlalchemy.org/ |
| FastAPI / Uvicorn | REST API | https://fastapi.tiangolo.com/ / https://www.uvicorn.org/ |
| ECharts | Charts (one static page at first) | https://echarts.apache.org/ |
| Home Assistant | Main consumer, REST sensors in the MVP | https://www.home-assistant.io/ |
| GitHub Actions | Tests, images, model releases | https://docs.github.com/actions |
| pytest | Testing | https://docs.pytest.org/ |
| Cosign | Signing model and container releases | https://docs.sigstore.dev/cosign/ |
| SHAP | Optional explainability later | https://shap.readthedocs.io/ |
| Optuna | Optional hyperparameter tuning later | https://optuna.org/ |
| Vue 3 / TypeScript | Richer user interface later | https://vuejs.org/ |
| Caddy or Nginx | Optional HTTPS proxy if the API is exposed | https://caddyserver.com/ / https://nginx.org/ |

Ansible and TimescaleDB are not needed; Docker Compose replaces installation automation.

## 4. Data sources
### Required
| Dataset | ID / use | Link |
|---|---|---|
| Fingrid wind power forecast | 245, 72 h, updated every 15 min | https://data.fingrid.fi/datasets/245 |
| Fingrid next-day wind power | 246 | https://data.fingrid.fi/datasets/246 |
| Fingrid solar power forecast | 248 (72 h, updated every 15 min), 247 (once a day) | https://data.fingrid.fi/datasets/248 / https://data.fingrid.fi/datasets/247 |
| Fingrid consumption forecast | 166, 72 h, updated every 15 min | https://data.fingrid.fi/datasets/166 |
| Fingrid next-day consumption | 165 | https://data.fingrid.fi/datasets/165 |
| Fingrid actual wind power | 75, 15-minute data | https://data.fingrid.fi/datasets/75 |
| Fingrid actual consumption | 124, 15-minute data; training data for the weather-based consumption model | https://data.fingrid.fi/datasets/124 |
| Fingrid total production | 74 | https://data.fingrid.fi/datasets/74 |
| ENTSO-E Transparency Platform | Default source for price history: FI, SE1, SE3, EE day-ahead prices; production, transfer capacity, generation outages (nuclear); API token | https://transparency.entsoe.eu/ |
| Open-Meteo Single Runs | Primary backtest: a complete weather model run, ECMWF IFS HRES from March 2024, most other models from April 2026 | https://open-meteo.com/en/docs/single-runs-api |
| Open-Meteo Previous Runs | Fixed 24–168 h lead times, complementary comparison; used only if availability before the decision time can be shown | https://open-meteo.com/en/docs/previous-runs-api |
| Open-Meteo | Current weather forecast: temperature, wind at 100 m, radiation | https://open-meteo.com/en/docs |

### Optional / fallback sources
| Dataset | Use | Link |
|---|---|---|
| Fingrid real-time consumption | 193, 3 min, snapshot | https://data.fingrid.fi/datasets/193 |
| Sähkötin | Fallback spot price source, non-commercial use | https://sahkotin.fi/api |
| Pörssisähkö.net | Confirmed prices, fallback | https://porssisahko.net/api |
| Finnish Meteorological Institute | HARMONIE and ECMWF weather models | https://en.ilmatieteenlaitos.fi/open-data-manual-forecast-models |
| Nord Pool UMM / REMIT | Outage messages; check the terms of use | https://umm.nordpoolgroup.com/ |
| Nordic hydro situation | Reservoir levels (NVE, SMHI etc.), slow feature for the 5-day model | – |
| Fingrid power system state | Operational comparison | https://www.fingrid.fi/en/electricity-market-information/power-system-state/ |

Fingrid API: https://data.fingrid.fi/instructions. Register and use the x-api-key header; limits 10,000 requests a day and one request every 2 s. Each installation uses its own key. Open-Meteo's free service and Sähkötin are for non-commercial use; the README says so and the sources can be swapped. The redistribution terms of Fingrid and ENTSO-E data are checked before any data (e.g. the forecast archive) is published.

Nuclear outages (especially OL3) and neighbouring area prices are the main drivers of FI price spikes, which is why they are required.

## 5. Architecture
Containers (docker compose):
- `db`: PostgreSQL, data in a named volume, internal network only.
- `collector`: collectors with their own internal scheduler (APScheduler or similar), raw responses compressed into a volume.
- `forecaster`: features and forecast every hour, with the loaded model.
- `trainer`: optional local training (compose profile, not started by default).
- `api`: FastAPI, static chart page and Home Assistant compatible endpoints.

Scheduling: collection every 15 min, weather every 1–3 h, forecast every hour. Actual prices refreshed every 15–30 min after the afternoon publication. Configuration through environment variables. The lightweight setup aims to run on 2 GB RAM / Raspberry Pi 4 class hardware; memory use and performance are verified by measuring on a real arm64 device. Local training: 4 vCPU and 8 GB RAM recommended. No GPU required.

## 6. Model: prebuilt model and local training
Both are supported:
1. **Prebuilt model (default).** The maintainer trains the model centrally and publishes it in a GitHub Release: LightGBM's own model file (no Pickle/joblib deserialisation), a JSON manifest, model type, feature schema version, training cutoff date, metrics, compatibility information and a SHA-256 checksum. `forecaster` loads the newest compatible model at startup and checks for updates (e.g. once a day; the user can pin a version). A new installation produces forecasts as soon as the required current data and the short price history the model needs have been fetched; no long local history is needed. The release is signed (e.g. Cosign); the signature and checksum are verified before the model is used, and a new model is validated and activated atomically. The previous working version is kept for rollback; a failed update must not interrupt forecasting.
2. **Local training (optional).** The `trainer` profile trains a model from the installation's own data with the same code. A local model is activated only if it beats the prebuilt model on the same test rows; otherwise the prebuilt model stays.

The feature schema is versioned, and a model refuses to run with the wrong schema. Training and production use the same feature construction and definitions (order, units, source, availability delays, missing values). If features are missing, a compatible fallback model is chosen and the state is flagged (`degraded`). For the baseline model of a new installation, the needed price history is fetched (at least four weeks for the four-week median); if even the history cannot be fetched, `unavailable` is returned instead of a made-up price.

## 7. Database
- source_runs: source, dataset, retrieved_at, issued_at (if available), status, payload_hash.
- observations: source, metric, area, valid_from, valid_to, value, unit, received_at.
- input_forecasts: source, metric, area, issued_at, retrieved_at, valid_from, valid_to, value, unit, run_id. Versions are kept.
- market_prices: area, valid_from, valid_to, price_eur_mwh, published_at, received_at, source.
- model_versions: version, origin (release/local), training_cutoff, feature_schema, artifact_path, sha256, metrics, active.
- price_forecasts: model_version, issued_at, valid_from, valid_to, p10, p50, p90, p_negative, p_high, feature_run_ids.
- evaluation: model_version, issued_at, valid_from, actual, errors, delivery_day_offset.
- tariff_profiles: id, name, margin_snt_kwh, electricity_tax_snt_kwh, transfer_default_snt_kwh, transfer_rules (local-time schedules), vat_rate, input_vat_flags, valid_from, valid_to, updated_at. Values are validated, versioned and stored per installation; changing the price profile does not change the original spot prices or forecasts. Historical cost calculations use the profile valid for that period.

UTC in the database; Europe/Helsinki in the user interface, handling 23/25-hour days at DST changes. Keys and indexes by source, area, validity time and forecast run. Idempotent import. Old forecasts are never overwritten. `issued_at` is often missing: in real-time collection always store `retrieved_at` and conservatively use the later of the known publication and fetch times as the availability limit. Raw responses are kept compressed for auditing. Historical imports separate the original, verifiable availability time from the current import time: `available_at` and its basis (`availability_basis`) are stored, and a model initialisation time alone is never taken as the publication time. If availability cannot be shown reliably, the data is not used in backtests. `retrieved_at` always remains the real fetch time. Backtests on an archive imported afterwards use a documented, conservative `available_at`, not the current import time. Raw data is kept 90 days by default (configurable); the normalised forecast archive is kept for training; compression, deduplication, a disk space alert and retention limits are implemented. Retention respects the sources' terms of use.

## 8. Modelling
Residual load = consumption forecast – wind – solar. In addition: available capacity of nuclear and other power plants, transfer capacity, neighbouring area (SE1, SE3, EE) prices published only by the decision time and the load forecasts available then, season, hour of day, weekday, public holidays and prices published by the forecast time. The FI price is often coupled with SE1 or EE, so Finnish residual load alone is not enough. Unconfirmed neighbouring prices for the same delivery period, loads realised later and actual cross-border flows are not valid features. The MVP uses lagged, already published prices; separate neighbouring area forecasts are later work. For outages and transfer capacity, only the message versions known at the decision time are used.

Structural changes: 15-minute market from 1 Oct 2025, new interconnectors (Aurora Line SE1–FI) and growing wind capacity. Wind production is normalised to installed capacity, recent data is weighted more and a regime feature is added if needed.

Baselines: same hour of the previous week, median of the last 4 weeks and a regularised regression. XGBoost alongside LightGBM only if an improvement is shown. In the MVP, P50 (median regression) and an empirical range from the residuals of a separate validation period, by forecast horizon; residuals of the locked test period are not used for calibration; later P10/P90 with quantile models and calibration. Later, binary classifiers for negative prices and prices above 200 EUR/MWh, with calibrated probabilities.

Already in the MVP a weather-based WeatherModel is built, deriving wind and consumption features from weather forecasts; also a solar production estimate if needed. The 5-day version extends this model to D+5, only as far as the weather runs reach (no filled-in hours), with P10/P90 quantile models calibrated per lead day. The models use wind speed at 100 m, temperature and radiation from several regions. The wind power curve is not linear; estimate regional capacity weights and validate against actual production. A weather model ensemble if the data and terms allow.

CRITICAL – data leakage: Fingrid 245 takes the spot price into account in the production forecast at around 15:30 on the previous day, and 246 takes the price into account for the first hour of the next day. Whether historical forecast versions are available from Fingrid's API must be verified in practice; the latest version alone is not enough for an honest 72 h backtest. Therefore:
- Our own forecast archive starts immediately (day 1), before anything else.
- The historical backtest is done with the WeatherModel, primarily from Open-Meteo Single Runs data. The latest complete model run whose publication was possible before the simulated decision time is chosen, taking model-specific computation and distribution delays into account (global models typically 4–6 h, regional 1–3 h). Previous Runs is suitable for complementary comparison, not automatically for reconstructing a given decision time. Production uses the same weather model and feature transformations as the backtest. This is part of the MVP, not deferred to the 5-day phase.
- Once enough of our own archive has accumulated, a separate GridModel is trained with weather features and Fingrid forecasts, using only the versions available before the decision time and the publication of the target price. The price-driven forecast for the first delivery hour of 246 is left out. GridModel is activated only if it beats the WeatherModel on the same test rows; the WeatherModel remains the working fallback. An experiment based on actual production is reported separately, not as a forecast test.

For the hourly model, 15-minute prices are aggregated into a time-weighted mean. Old hourly prices are not treated as four independent 15-minute observations. The 15-minute model is trained on real 15-minute data from 1 Oct 2025.

## 9. Testing and success criteria
Chronological train/validation/test split: rolling backtest and the last 90 days as a locked test set. No random split. Every feature is reconstructed as of the forecast's issue time.

Evaluation by delivery day and forecast time, not as uniform 24 h blocks: D+1 in the morning before publication, D+2, D+3 and later D+4 and D+5. Each lead day must beat its baselines on its own (cheapest-hours hit rate, MAE, regret on the same test rows); a lead day that does not is neither shown nor released. Also by season and during price spikes.

Primary metrics (consumption steering):
- Cheapest-hours hit rate: the N cheapest hours chosen by the forecast fall within the 2N actually cheapest hours (share of days).
- Intraday ranking: Spearman correlation between forecast and actual.
- Start-time error of the cheapest contiguous 3 h period.
- Economic steering benefit (regret): the actual cost of the consumption period chosen by the forecast minus the cost of the best allowed period in hindsight (EUR and c/kWh). Also compared with a fixed night schedule and simple baseline models. Use the same decision time, energy, power, deadline and allowed times for every comparison; compute the cost from confirmed actual prices at their original resolution; also simulate rescheduling as prices are confirmed. Report the absolute cost difference with negative prices too. The forecast model's comparison metrics are based on the spot price; the consumption steering cost comparison can also be computed with the user's price profile, in which case a time-varying transfer fee is applied on the same terms to every comparison.

Secondary: MAE in c/kWh, RMSE, bias, pinball loss, P10–P90 coverage (target about 80 %), Brier score, spike precision/recall (probability metrics only once the classifiers exist). All are compared with the baseline on the same test rows.

The MVP is accepted when data collection is reproducible, leakage tests pass and the model beats the baseline in cheapest-hours hit rate and MAE for D+2; the target is at least a 10 % improvement, not a promise. Regret is reported on the same test rows and must be smaller than the baseline's before the model is recommended for steering consumption. Metrics are published with the model in the Release.

Also test time zones, negative prices, pagination, missing values, API errors and limits, freshness, model loading and checksum, rejection of a wrong schema and rollback to an earlier model version. Also test the user price profiles: inputs with and without VAT, VAT added only once, negative spot prices, day/night tariff changes and DST, the sum of price components and missing/invalid values. CI runs the tests and builds images for every PR; amd64 and arm64 runs and memory use are tested before a release. Also test the fallback model for missing sources, the history import of a new installation and recovery from failures.

## 10. API and user interface
GET /api/v1/prices?start=&end= – confirmed prices
GET /api/v1/forecast?hours=72&resolution=60 – forecast, empirical range in the MVP, quantiles later
GET /api/v1/timeline?hours=72 – a single series of confirmed 15-minute prices and hourly forecasts; a confirmed price replaces the forecast for the same period
GET /api/v1/cheap-periods?hours=3&within=48 – cheapest contiguous periods
GET /api/v1/tariff-profile – the user's price profile
PUT /api/v1/tariff-profile – validated price profile update (authorised local administrator only)
GET /api/v1/ha/sensor – compact response for a Home Assistant REST sensor (current price, next hours, cheapest period)
GET /api/v1/production/forecast – wind, solar and consumption
GET /api/v1/metrics – the model's realised accuracy
GET /health – dependencies, data freshness, active model

Price endpoints default to the spot price. With the optional price_mode=total parameter, the /timeline, /prices, /forecast, /cheap-periods and /ha/sensor endpoints return the price computed from the price profile plus a breakdown (spot, margin, transfer, electricity_tax, vat, total_net, total_gross; c/kWh) and the profile id/version. The cheapest-period comparison uses the selected price mode and the time-varying transfer fee; the calculation is weighted by period length and periods crossing a tariff boundary are split if needed, without changing the forecast's hourly resolution. With an incomplete profile the total price is unavailable, but the spot price is shown normally.

Every response includes timestamps, units, sources, model version and state (confirmed/forecast/stale/degraded/unavailable). Missing forecast values and not yet implemented probabilities are returned as null; no pretended finer resolution. Using the API in Home Assistant: https://www.home-assistant.io/integrations/rest/. Documentation via FastAPI OpenAPI.

MVP: Home Assistant REST sensors and a ready example configuration (e.g. an ApexCharts card) in the README, plus one static ECharts page (confirmed as a solid line, forecast dashed, range shaded). On the MVP settings page the user enters and edits the margin, transfer price (fixed or scheduled), electricity tax and VAT, chooses VAT-inclusive/exclusive input and switches between the spot and total price views. The chart tooltip and table break down the components; Home Assistant can use either price mode. The Vue user interface (`frontend/`, built into the image) adds wind/consumption and outages, a realised forecast error report, and model and source status; the 5-day view follows the 5-day forecast: D+1–D+3 hourly, D+4–D+5 as night/day/evening blocks with the uncertainty band.

## 11. Project structure
    spotforecast/
      collectors/
      features/
      models/
      evaluation/
      api/
      web/
      db/migrations/
    docker/
    tests/
    config/
    docs/
    .github/workflows/
    docker-compose.yml
    pyproject.toml
    .env.example
    LICENSE
    README.md

API keys in the `.env` file (not in Git; `.env.example` as the template). Database only on the compose internal network. The API listens locally by default; if exposed to a network, an HTTPS proxy, rate limiting and optional Bearer token authentication (mandatory for a public API) are documented. Home Assistant LAN use is documented separately. Dependency versions are locked and container base images pinned to managed versions. Containers run as a non-root user. Log rotation via Docker logging settings. The README covers backing up and restoring volumes. No secrets in logs. Retries with exponential backoff. The latest valid forecast can be shown marked as stale.

## 12. Phases and effort (indicative)
| Phase | Work | Done when |
|---|---|---|
| 0, now | Lightweight archiver (245, 246, 247, 248, 165, 166), raw to disk | Forecast archive accumulates (done, PR 4) |
| 1, 1–2 d | Repo, license, Docker Compose, DB schema, CI | `docker compose up` works on a clean machine (done, PR 5) |
| 2, 2–4 d | Collectors, ENTSO-E price history (FI + neighbours), outages, Open-Meteo Single Runs, actual consumption | Fresh and auditable data, API tests |
| 3, 3–5 d | Baselines, WeatherModel, weather-based backtest, LightGBM P50 and regret | Chronological backtest and primary metrics |
| 4, 2–3 d | FastAPI, HA sensor, static chart page, price profile and breakdown | HA shows the forecast, the user's total costs and settings work, API documented |
| 5, 2–3 d | Signed model release, safe model loading, optional trainer, arm64 tests | A new installation forecasts without its own history |
| 6, 4–8 d | GridModel once the archive is sufficient, quantiles, classifiers, 5 days, Vue UI, HA add-on | Improvement proven, uncertainty calibrated |

MVP (phases 0–5) an estimated 10–17 working days. The accumulation of the forecast archive limits when Fingrid's forecasts can be used as features; until then the weather-based model is the main model. Hourly forecast first, 15-minute forecast later. The software is free; commercial weather or price data is the user's own choice.

## 13. Comparison services
- https://openwindcast.com/fi/wind-power-forecast/finland/ – forecast tracking.
- https://sahkotk.fi/ennuste/miten/ – multi-day forecast.
- https://porssisahkot.fi/ennuste/ – comparison models.
These are used as a benchmark, not as a source of training data without permission.

## 14. First deliverables
1. Start the forecast archiver immediately (phase 0) and register the Fingrid and ENTSO-E API credentials; getting an ENTSO-E token can take days.
2. Create the repository skeleton: license, Docker Compose, CI and database schema.
3. Implement the collectors and the ENTSO-E price history import.
4. Build the baselines and the WeatherModel's weather-based Single Runs backtest before the user interface; also measure regret.
5. Publish the first prebuilt model only when it beats the baseline on the primary metrics.

Source descriptions checked 10 Dec 2026; API calls and license suitability not tested in practice. Software choices and schedules are planning proposals, not binding requirements.
