# SpotForecastFi

Avoimen lähdekoodin ennuste Suomen (FI) pörssisähkön vuorokausimarkkinahinnalle,
tarkoitettu ensisijaisesti kulutuksen ohjaukseen (lämminvesi, sähköauto, lämmitys).
Suunnitelma: [PLAN.md](PLAN.md).

*Open-source day-ahead electricity price forecast for the Finnish bidding zone. Docs are in Finnish for now.*

## Tila

Vaihe 0 (ennustearkistoija) on käytössä, ja vaiheen 1 tietokanta (PostgreSQL + Alembic-skeema)
käynnistyy samalla komennolla. Ennuste, API ja Home Assistant -sensori tulevat seuraavissa vaiheissa.

| Palvelu | Tehtävä |
|---|---|
| `archiver` | Fingridin ennusteiden raaka-arkisto (ei tarvitse tietokantaa) |
| `db` | PostgreSQL, vain sisäverkossa, ei porttia ulos |
| `migrate` | Ajaa tietokantamigraatiot käynnistyksessä ja sammuu |

### Miksi arkistoija ensin?

Fingridin rajapinta antaa ennusteista vain viimeisimmän version. Rehellinen backtest
tarvitsee sen version, joka oli saatavilla päätöshetkellä, joten arkistoija tallentaa
tuuli-, aurinko- ja kulutusennusteet 15 minuutin välein raakana levylle. Mitä
aikaisemmin se käynnistetään, sitä nopeammin Fingridin ennusteita voi käyttää mallissa.

| Dataset | Sisältö |
|---|---|
| 245 | Tuulivoimaennuste 72 h, päivittyy 15 min välein |
| 246 | Seuraavan päivän tuulivoimaennuste |
| 247 | Aurinkovoimaennuste, kerran päivässä |
| 248 | Aurinkovoimaennuste 72 h, päivittyy 15 min välein |
| 165 | Seuraavan päivän kulutusennuste |
| 166 | Kulutusennuste 72 h, päivittyy 15 min välein |

## Käyttöönotto

Tarvitset Dockerin ja Docker Composen sekä oman Fingridin API-avaimen
(rekisteröidy: https://data.fingrid.fi/instructions).

```sh
git clone https://github.com/valveo/SpotForecastFi.git
cd SpotForecastFi
cp .env.example .env        # lisää FINGRID_API_KEY ja POSTGRES_PASSWORD
docker compose up -d --build
docker compose logs -f archiver
```

Tarkista tila:

```sh
docker compose ps                       # archiver: healthy
docker compose exec archiver python -m spotforecast healthcheck
```

Arkisto tallentuu nimettyyn volumeen `archive`:

    fingrid/<dataset>/<YYYY-MM-DD>/<UTC-aikaleima>_p<sivu>.json.gz
    status.json

Jokainen tiedosto sisältää vastauksen sellaisenaan, hakuajan (UTC), pyynnön parametrit
ja SHA-256-tarkistussumman. Arkisto kasvaa noin 1–3 Mt vuorokaudessa.

### Varmuuskopio

Tietokanta:

```sh
docker compose exec db pg_dump -U spotforecast -Fc spotforecast > spotforecast-$(date +%F).dump
docker compose exec -T db pg_restore -U spotforecast -d spotforecast --clean < spotforecast-<päivä>.dump
```

Arkistoa ei voi myöhemmin hakea uudelleen, joten ota siitä varmuuskopio:

```sh
docker run --rm -v spotforecastfi_archive:/data -v "$PWD":/backup debian:trixie-slim \
  tar czf /backup/archive-$(date +%F).tar.gz -C /data .
```

Palautus: `tar xzf archive-<päivä>.tar.gz -C /data` samalla tavalla.

### Asetukset

Katso [.env.example](.env.example). Tärkeimmät: `FINGRID_API_KEY`, `ARCHIVE_DATASETS`,
`ARCHIVE_INTERVAL_MINUTES` ja `ARCHIVE_RETENTION_DAYS` (0 = säilytä kaikki; pidä 0,
kunnes data on tuotu tietokantaan).

Arkistoija tekee kuusi kyselyä 15 minuutin välein (576 / vrk), selvästi alle
Fingridin rajan 10 000 / vrk, ja pitää kyselyjen välillä vähintään 2,1 s.

## Kehitys

```sh
uv sync
uv run pytest                      # tietokantatestit ohitetaan ilman TEST_DATABASE_URL:ia
TEST_DATABASE_URL=postgresql+psycopg://postgres:pw@localhost:5432/spot_test uv run pytest
uv run ruff check . && uv run ruff format --check .
```

## Tietolähteet ja ehdot

Repo tai imaget eivät sisällä kolmansien osapuolten dataa. Jokainen asennus hakee datan
omilla tunnuksillaan, ja käyttäjä vastaa lähteiden käyttöehdoista.

- Fingrid avoin data: https://data.fingrid.fi/ (lisenssi CC BY 4.0, lähdemaininta "Fingrid").
  Älä jaa arkistoa eteenpäin tarkistamatta ehtoja.

## Lisenssi

[Apache-2.0](LICENSE). Katso myös [NOTICE](NOTICE).
