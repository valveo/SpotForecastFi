# SpotForecast FI – projektisuunnitelma
10.12.2026 | Versio 1.0

## 1. Tavoite ja rajaus
Suomen FI-hinta-alueen pörssisähkön vuorokausimarkkinahinnan ennustaminen omalla Debian-palvelimella. Ensimmäinen versio: 72 h, tuntitason ennuste, vahvistetut varttihinnat erillisenä sarjana; 7 vrk päivätason ennuste myöhemmin. Varttiennuste vasta kun sen lisäarvo on testattu. Kaikki laskenta verottomina EUR/MWh; käyttöliittymä muuntaa snt/kWh (EUR/MWh / 10) ja haluttaessa voimassa olevan ALV:n. Siirto, marginaali ja sähkövero eivät kuulu spot-hintaan. Negatiiviset hinnat säilytetään.

## 2. Ohjelmistot
| Ohjelmisto | Käyttö | Linkki |
|---|---|---|
| Debian | Käyttöjärjestelmä, 12 tai uudempi tuettu | https://www.debian.org/ |
| Python 3.11+ | Keräys, mallinnus | https://www.python.org/ |
| LightGBM | Ensisijainen regressio, kvantiilit | https://lightgbm.readthedocs.io/ |
| XGBoost | Vertailumalli | https://xgboost.readthedocs.io/ |
| scikit-learn | Vertailumallit, mittarit | https://scikit-learn.org/ |
| Pandas / NumPy | Aikasarjat | https://pandas.pydata.org/ / https://numpy.org/ |
| HTTPX | HTTP-asiakas | https://www.python-httpx.org/ |
| PostgreSQL | Tietokanta | https://www.postgresql.org/ |
| TimescaleDB | Valinnainen laajennus; tarkista lisenssi | https://github.com/timescale/timescaledb |
| SQLAlchemy / Alembic | Tietokantakerros, migraatiot | https://www.sqlalchemy.org/ / https://alembic.sqlalchemy.org/ |
| FastAPI / Uvicorn | REST API | https://fastapi.tiangolo.com/ / https://www.uvicorn.org/ |
| Vue 3 / TypeScript | Käyttöliittymä | https://vuejs.org/ / https://www.typescriptlang.org/ |
| ECharts | Kuvaajat | https://echarts.apache.org/ |
| Nginx | HTTPS ja reverse proxy | https://nginx.org/ |
| Ansible | Asennus ja päivitykset | https://docs.ansible.com/ |
| pytest | Testaus | https://docs.pytest.org/ |
| Home Assistant | Valinnainen integraatio | https://www.home-assistant.io/ |

## 3. Tietolähteet
### Pakolliset
| Aineisto | ID / käyttö | Linkki |
|---|---|---|
| Fingrid tuulivoimaennuste | 245, 72 h, 15 min päivitys | https://data.fingrid.fi/datasets/245 |
| Fingrid kulutusennuste | 166, 72 h, 15 min päivitys | https://data.fingrid.fi/datasets/166 |
| Fingrid seuraavan päivän kulutus | 165 | https://data.fingrid.fi/datasets/165 |
| Fingrid seuraavan päivän tuulivoima | 246 | https://data.fingrid.fi/datasets/246 |
| Fingrid toteutunut tuulivoima | 75, varttitieto | https://data.fingrid.fi/datasets/75 |
| Fingrid kokonaistuotanto | 74 | https://data.fingrid.fi/datasets/74 |
| ENTSO-E Transparency Platform | FI day-ahead -hinnat, tuotanto, siirtokapasiteetti, käyttökatkot; API-token | https://transparency.entsoe.eu/ |
| Sähkötin | Historiallinen spot-hinta, ei-kaupallinen käyttö | https://sahkotin.fi/api |
| Pörssisähkö.net | Vahvistetut hinnat ja varalähde | https://porssisahko.net/api |

### Laajennukset
| Aineisto | Käyttö | Linkki |
|---|---|---|
| Ilmatieteen laitos | HARMONIE ja ECMWF -säämallit | https://en.ilmatieteenlaitos.fi/open-data-manual-forecast-models |
| Open-Meteo | 7 vrk sääennuste, lämpötila, tuuli 100 m, säteily | https://open-meteo.com/en/docs |
| Open-Meteo Previous Runs | Historialliset ennusteet kiinteillä ennustepituuksilla, useimmat mallit 2024 alkaen | https://open-meteo.com/en/docs/previous-runs-api |
| Open-Meteo Historical Forecast | Lähiajan arkistoitu säämallidata; ei korvaa oikean ennustehorisontin arkistoa | https://open-meteo.com/en/docs/historical-forecast-api |
| Nord Pool | Markkinahinnat ja markkinatiedot; tarkista käyttöehdot | https://www.nordpoolgroup.com/ |
| Fingrid sähköjärjestelmän tila | Operatiivinen vertailu | https://www.fingrid.fi/sahkomarkkinat/sahkojarjestelman-tila/ |

Fingrid API: https://data.fingrid.fi/instructions. Rekisteröidy ja käytä x-api-key-otsaketta; rajat 10 000 kyselyä/vrk ja yksi haku / 2 s. Open-Meteon ilmainen palvelu on ei-kaupalliseen käyttöön; tarkista mahdollisen julkaisun lisenssit, lähdemaininnat sekä ENTSO-E:n ja hintalähteiden ehdot ennen kaupallista käyttöä. Suorat markkinatiedot voivat olla lisensoituja.

## 4. Arkkitehtuuri
Fingrid / ENTSO-E / sää-API / hintalähde -> Python-kerääjät -> PostgreSQL -> piirteiden muodostus -> LightGBM -> ennustetaulut -> FastAPI -> Nginx -> Vue / Home Assistant.
Yksi palvelin riittää alussa. Ehdotus: 4 vCPU, 8 GB RAM, 80 GB SSD; kuormitustestaus ennen laajentamista. Ei GPU-vaatimusta. Ajastus systemd timer -yksiköillä, keräys 15 min välein, sää 1–3 h välein, ennuste tunnin välein. Toteutuneiden hintojen päivitys 15–30 min välein iltapäivän julkaisun jälkeen; jo julkaistua hintaa ei ennusteta käyttöliittymässä. Koulutus aluksi viikoittain; vain validoitu malli tuotantoon.

## 5. Tietokanta
- source_runs: lähde, dataset, retrieved_at, issued_at (jos saatavilla), status, payload_hash.
- observations: source, metric, area, valid_from, valid_to, value, unit, received_at.
- input_forecasts: source, metric, area, issued_at, retrieved_at, valid_from, valid_to, value, unit, run_id. Säilytä versiot.
- market_prices: area, valid_from, valid_to, price_eur_mwh, published_at, received_at, source.
- model_versions: version, training_cutoff, feature_schema, artifact_path, metrics.
- price_forecasts: model_version, issued_at, valid_from, valid_to, p10, p50, p90, p_negative, p_high, feature_run_ids.
- evaluation: model_version, issued_at, valid_from, actual, errors, horizon.
UTC tietokannassa; Europe/Helsinki käyttöliittymässä, kesäaika 23/25 h vuorokaudet huomioitava. Avaimet ja indeksit lähteen, alueen, voimassaoloajan ja ennusteajon mukaan. Idempotentti tuonti. Älä ylikirjoita vanhoja ennusteita. Aineiston raakavastaukset pakattuna tarvittaessa auditointia varten.

## 6. Mallinnus
Jäännöskuorma = kulutusennuste – tuuli – aurinko. Lisää voimalaitosten käytettävissä oleva kapasiteetti, siirtokapasiteetti, naapurialueiden ennustetut kuormat ja tuulituotanto, vuodenaika, kellonaika, pyhäpäivät sekä ennustehetkellä julkaistut aiemmat hinnat. Tuulivoimakapasiteetin kasvu huomioidaan normalisoimalla tuotanto asennettuun kapasiteettiin ja painottamalla tuoreita aineistoja.
Perusmallit: edellisen viikon vastaava tunti, viimeisen 4 viikon mediaani ja säännöllistetty regressio. LightGBM:n rinnalle XGBoost vain jos parannus osoitetaan. Ennusta P10/P50/P90 erillisillä kvantiilimalleilla ja kalibroi haarukka. Erillinen binääriluokittelija negatiiviselle hinnalle ja yli 200 EUR/MWh (20 snt/kWh verottomana) hinnalle. Kalibroi todennäköisyydet.
7 päivän versiossa sääennusteista rakennetaan tuuli- ja kulutusmallit (useita alueita, tuulennopeus 100 m, lämpötila, säteily). Tuulivoimaloiden tuotantokäyrä ei ole lineaarinen; arvioi alueiden kapasiteettipainot ja validoi mallit toteutunutta tuotantoa vastaan. Käytä säämallien ensemblea, mikäli sopiva aineisto on saatavilla ja käyttöehdot sallivat.
KRIITTINEN: Fingrid 245 huomioi spot-hinnan tuotantoennusteessa noin klo 15.30 edeltävänä päivänä. Aineisto 246 huomioi hinnan seuraavan vuorokauden ensimmäiselle tunnille. Tästä voi syntyä kohdetietovuoto. Käytä vain sellaisia historiallisia ennusteversioita, jotka olivat käytettävissä ennen kohdehinnan julkaisua; 246:n ensimmäinen tunti suljetaan pois kyseisen ennusteen piirteistä, ja myös muut lähteet tarkastetaan. Älä oleta historiarajapinnan sisältävän kaikkia julkaisuversioita. Aloita arkistointi heti. Jos arkistoa ei ole, käytä aidosti saatavilla olleita arkistoituja sääennusteita tai erottele toteutuneeseen tuotantoon perustuva kokeilu rehellisesti varsinaisesta ennustetestistä.
Tuntimalliin varttihinnat aggregoidaan aikapainotetuksi keskiarvoksi. Älä käsittele vanhoja tuntihintoja neljänä itsenäisenä varttihavaintona. Varttimalli koulutetaan aidolla varttidatalla 1.10.2025 alkaen.

## 7. Testaus ja onnistumiskriteerit
2–3 vuotta soveltuvaa historiatietoa, mikäli ennusteversiot ovat saatavilla; aikajärjestyksessä koulutus/validointi/testi, esimerkiksi liukuva backtest ja viimeiset 90 päivää lukittuna testinä. Ei satunnaista jakoa. Jokainen piirre rekonstruoidaan ennusteen julkaisuhetken mukaan. Arvioi erikseen 0–24 h, 24–48 h, 48–72 h ja 4–7 vrk, eri vuodenaikoina ja hintapiikeissä.
Mittarit: MAE snt/kWh, RMSE, bias, pinball loss, P10–P90-kattavuus (tavoite noin 80 %), Brier score, hintapiikkien precision/recall sekä päivän halvimpien tuntien löytyminen. Vertaa samoilla testiriveillä perusmalliin. MVP hyväksytään, kun datakeruu on toistettava, tietovuototestit läpäisty, ja malli voittaa perusmallin MAE:ssa; tavoite vähintään 10 % parannus, ei lupaus. Jos 72 h aineisto puuttuu, käytä lyhyempää validoitua ennustetta. Älä julkaise epäluotettavaa mallia vahvistettuna tietona.
Testaa myös aikavyöhyke, negatiiviset hinnat, sivutus, puuttuvat arvot, API:n virheet ja käyttörajat, tuoreus ja mallin palautus aiempaan versioon.

## 8. Rajapinta ja käyttöliittymä
GET /api/v1/prices?start=&end= – vahvistetut hinnat
GET /api/v1/forecast?hours=72&resolution=60 – ennuste, kvantiilit
GET /api/v1/production/forecast – tuuli ja kulutus
GET /api/v1/cheap-periods?hours=3&within=48 – halvimmat yhtäjaksoiset jaksot
GET /api/v1/metrics – mallin toteutunut tarkkuus
GET /health – riippuvuudet ja datan tuoreus
Kaikki vastaukset sisältävät aikaleimat, yksiköt, lähteet, malliversion ja tilan (confirmed/forecast/stale). Dokumentaatio FastAPI OpenAPI.
Sivut: etusivun hintakäyrä (vahvistettu yhtenäinen, ennuste katkoviiva, P10–P90 varjostus), 7 päivän näkymä, tuuli/kulutus, halvimmat jaksot, ennustevirheiden raportti, mallin ja lähteiden tila. Home Assistant REST-sensorit myöhemmin.

## 9. Projektirakenne
    spotforecast/
      collectors/
      features/
      models/
      evaluation/
      api/
      frontend/
      migrations/
      deploy/ansible/
      tests/
      config/
      docs/
      pyproject.toml
      .env.example
      README.md
Erilliset systemd-palvelut keräykselle, ennusteelle, koulutukselle ja API:lle. API-avaimet ympäristötiedostossa suojattuna (ei Git-repoon); tietokanta vain sisäverkossa/localhost, TLS Nginxissä, rajoitettu palvelutunnus, julkisen API:n rate limit ja lokien kierto. Varmuuskopioi päivittäin, testaa palautus. Älä tallenna salaisuuksia lokiin. Uudelleenyritykset eksponentiaalisella viiveellä. Viimeisin kelvollinen ennuste voidaan näyttää vanhentuneeksi merkittynä.

## 10. Vaiheistus ja työmäärä (suuntaa antava)
| Vaihe | Työ | Valmis kun |
|---|---|---|
| 1, 1–2 pv | Repo, DB, avaimet, skeema, Ansible | Palvelin ja tietokanta toimivat |
| 2, 2–4 pv | Keräys ja historian tuonti, ennusteversiot | Tuore ja auditoitava data, rajapintatestit |
| 3, 2–4 pv | Vertailumalli, piirteet ja LightGBM | Aikajaksotettu backtest ja mittarit |
| 4, 2–3 pv | FastAPI ja Vue-kuvaajat | Vahvistettu/ennustettu eroteltu, API dokumentoitu |
| 5, 1–2 pv | Valvonta, varmistukset ja käyttöönotto | Häiriötilanteet testattu |
| 6, 4–8 pv | Säämallit, 7 vrk, ENTSO-E-laajennukset, kvantiilit | Parannus todistettu, epävarmuus kalibroitu |
MVP arviolta 8–15 työpäivää. Ennusteiden oikeiden historiallisten versioiden saatavuus voi siirtää luotettavan 72 h mallin valmistumista; tuotantoarkiston keruu aloitetaan heti. Tuntiennuste ensin, varttiennuste myöhemmin. Ohjelmistot voidaan käyttää ilman lisenssimaksuja soveltuvin ehdoin, palvelinkustannus, mahdollinen kaupallinen sää- tai hintadata erikseen.

## 11. Vertailupalvelut
- https://openwindcast.com/fi/wind-power-forecast/finland/ – ennusteiden jälkiseuranta.
- https://sahkotk.fi/ennuste/miten/ – usean päivän ennuste.
- https://porssisahkot.fi/ennuste/ – vertailumallit.
Näitä käytetään vertailutasona, ei koulutusdatan lähteenä ilman käyttöoikeutta.

## 12. Ensimmäinen toteutettava kokonaisuus
Luo Git-repo, rekisteröi Fingridin ja tarvittaessa ENTSO-E:n API-tunnukset, toteuta kolme kerääjää (245, 166, hinta) sekä historiatuonti. Varmista ensin, mitä historiallisia ennusteversioita aidosti saatavilla on. Tee vuorokausitason ja tuntitason perusmalli ennen käyttöliittymää. Päätä pidemmän aikavälin malli vasta mitatun tarkkuuden perusteella.

Lähteiden kuvaukset tarkistettu 10.12.2026; API-kutsuja ja lisenssien kaupallista soveltuvuutta ei testattu käytännössä. Ohjelmistovalinnat ja aikataulut ovat suunnitteluehdotuksia, eivät sitovia vaatimuksia.
