# SpotForecast FI – projektisuunnitelma
10.12.2026 | Versio 1.3

## 1. Tavoite ja rajaus
Avoimen lähdekoodin järjestelmä Suomen FI-hinta-alueen pörssisähkön vuorokausimarkkinahinnan ennustamiseen. Kuka tahansa voi asentaa sen omalle palvelimelleen Docker-konteilla ja käyttää miten haluaa. Ensisijainen käyttötarkoitus on kulutuksen ohjaus (esim. lämminvesi, sähköauto, lämmitys): tärkeintä on tunnistaa tulevat halvat ja kalliit jaksot, ei osua jokaiseen hintaan täsmälleen.

Ensimmäinen versio: 72 h, tuntitason ennuste, vahvistetut varttihinnat erillisenä sarjana; 7 vrk päivätason ennuste myöhemmin. Varttiennuste vasta kun sen lisäarvo on testattu. Varsinainen spot-ennuste, koulutus ja markkinahintadata säilyvät verottomina EUR/MWh; käyttöliittymä muuntaa snt/kWh (EUR/MWh / 10). Käyttäjä voi jo MVP:ssä määritellä oman sähkösopimuksensa myyntimarginaalin, muuttuvan sähkönsiirtohinnan, sähköveron ja ALV-kannan. Palvelu näyttää erikseen spot-hinnan ja jokaisen hintakomponentin sekä niiden summan (kokonaishinta verottomana ja verollisena). Negatiiviset spot- ja kokonaishinnat säilytetään, eikä käyttäjän asetukset vaikuta itse markkinahintaennusteeseen.

### Käyttäjän hintaprofiili (MVP)
- Myyntimarginaali, siirtomaksu ja sähkövero (sisältäen käyttäjän halutessa huoltovarmuusmaksun): käyttäjän itse syöttämät snt/kWh-arvot. Ei automaattista tariffi- tai verotietojen hakua eikä oletusta käyttäjän sopimuksesta.
- Kullekin maksulle valitaan, onko syötetty arvo veroton vai sisältääkö se ALV:n. Käyttäjä syöttää ALV-kannan prosentteina; verolliset syötteet normalisoidaan verottomiksi jakamalla luvulla (1 + ALV/100). Sama ALV lisätään laskettuun verottomaan kokonaisuuteen vain kerran. Käyttäjän vastuulla on syöttää oman laskunsa mukaiset arvot.
- Siirtohinta voi olla kiinteä tai päivään, yöhön, viikonpäivään ja tarvittaessa kauteen sidottu. Tariffijaksoille määritellään yksiselitteiset paikallisajan (Europe/Helsinki) rajat, oletushinta ja mahdolliset poikkeukset; päällekkäiset tai kattamattomat säännöt hylätään. Kesäaika huomioidaan.
- Laskenta per jakso: spot_snt = spot_eur_mwh / 10; total_net = spot_snt + margin_net + transfer_net + electricity_tax_net; vat = total_net × vat_rate / 100; total_gross = total_net + vat. Samat lisät sovelletaan ennusteen ala- ja ylärajaan. Pyöristys vasta näyttövaiheessa.
- Erittelyssä näytetään spot, myyntimarginaali, siirto, sähkövero, ALV, veroton summa ja verollinen summa. Käyttäjä voi kytkeä kokonaishintanäkymän päälle tai pois. Asetukset tallennetaan paikallisesti eikä niitä välitetä tietolähteille.
- Oletuksena spot-näkymä; lisämaksut eivät ole tiedossa ennen käyttäjän syöttämistä. Puuttuvaa asetusta ei tulkita todelliseksi nollamaksuksi; nolla voidaan syöttää erikseen. Vahvistetulle ja ennustetulle hinnalle käytetään samaa hintaprofiilia. Kokonaishinnaksi kutsutaan tässä muuttuvaa, kulutuksesta riippuvaa yksikköhintaa; kiinteät kuukausimaksut ja tehomaksut eivät kuulu siihen eivätkä optimointiin.

Seuraavan päivän hinnat julkaistaan tavallisesti noin klo 13.55 Suomen aikaa (Nord Poolin normaali tulosaika 12.55 CET); datantoimittajan viive ja poikkeustilanteet huomioidaan. Vahvistetuksi merkitään vain todella saatu hinta, ei kellonaikaolettaman perusteella. Lähde: https://support.nordpoolgroup.com/support/solutions/articles/8000077444-about-the-day-ahead-auction-in-nordics-baltics. Jo julkaistua hintaa ei ennusteta, joten varsinainen ennustetehtävä on toimituspäivät, joiden hintaa ei vielä tiedetä: D+1 ennen julkaisua, D+2 ja D+3. MVP:n 72 h on liukuva aikaväli ennustehetkestä; D+3 ei aina mahdu kokonaan mukaan. Toimituspäivän mittarit lasketaan vain kokonaisille päiville tai raportoidaan erikseen osapäivistä.

## 2. Avoin lähdekoodi ja jakelu
- Koodi julkisessa GitHub-repossa, lisenssi MIT tai Apache-2.0 (päätetään ennen ensimmäistä julkaisua).
- Jakelu Docker Compose -kokonaisuutena. Käyttäjä kopioi `.env.example` → `.env`, lisää omat API-avaimensa ja ajaa `docker compose up -d`.
- GitHub Actions rakentaa imaget GitHub Container Registryyn (GHCR) jokaisesta julkaisusta, arkkitehtuurit amd64 ja arm64 (Raspberry Pi -käyttäjät).
- Ylläpitäjän oma ajoympäristö: VirtualBox-virtuaalikone (Debian) + Docker. Mikä tahansa Docker-isäntä kelpaa.
- Repoon tai imageihin ei pakata kolmansien osapuolten dataa, jonka ehdot eivät salli uudelleenjakelua. Jokainen asennus hakee datan itse omilla tunnuksillaan, ja käyttäjä vastaa lähteiden käyttöehdoista. Ennen valmiin mallin julkaisemista tarkistetaan erikseen koulutusaineistojen ehdot myös mallipainojen ja johdettujen aineistojen jakelulle. Jos oikeudet eivät ole selvät, kyseisellä aineistolla koulutettua mallia ei jaeta; tarvittaessa tarjotaan paikallinen koulutus. README listaa lähteet, niiden lisenssit ja vaaditut lähdemaininnat.
- Tietolähteet ovat vaihdettavia (collector-rajapinta), jotta ei-kaupallisen lähteen voi korvata toisella.
- Myöhemmin: Home Assistant -lisäosa (add-on) samoista imageista.

## 3. Ohjelmistot
| Ohjelmisto | Käyttö | Linkki |
|---|---|---|
| Docker / Docker Compose | Jakelu ja ajo | https://docs.docker.com/compose/ |
| Debian | Ylläpitäjän VM ja imagejen pohja (slim) | https://www.debian.org/ |
| Python 3.11+ | Keräys, mallinnus | https://www.python.org/ |
| LightGBM | Ensisijainen regressio, kvantiilit | https://lightgbm.readthedocs.io/ |
| XGBoost | Vertailumalli, vain jos hyöty osoitetaan | https://xgboost.readthedocs.io/ |
| scikit-learn | Vertailumallit, mittarit | https://scikit-learn.org/ |
| Pandas / NumPy | Aikasarjat | https://pandas.pydata.org/ / https://numpy.org/ |
| HTTPX | HTTP-asiakas | https://www.python-httpx.org/ |
| PostgreSQL | Tietokanta (oma kontti) | https://www.postgresql.org/ |
| SQLAlchemy / Alembic | Tietokantakerros, migraatiot | https://www.sqlalchemy.org/ / https://alembic.sqlalchemy.org/ |
| FastAPI / Uvicorn | REST API | https://fastapi.tiangolo.com/ / https://www.uvicorn.org/ |
| ECharts | Kuvaajat (aluksi yksi staattinen sivu) | https://echarts.apache.org/ |
| Home Assistant | Pääasiallinen kuluttaja, REST-sensorit MVP:ssä | https://www.home-assistant.io/ |
| GitHub Actions | Testit, imaget, mallijulkaisut | https://docs.github.com/actions |
| pytest | Testaus | https://docs.pytest.org/ |
| Cosign | Malli- ja konttijulkaisujen allekirjoitus | https://docs.sigstore.dev/cosign/ |
| SHAP | Valinnainen selitettävyys myöhemmin | https://shap.readthedocs.io/ |
| Optuna | Valinnainen hyperparametrien optimointi myöhemmin | https://optuna.org/ |
| Vue 3 / TypeScript | Laajempi käyttöliittymä myöhemmin | https://vuejs.org/ |
| Caddy tai Nginx | Valinnainen HTTPS-proxy, jos API avataan verkkoon | https://caddyserver.com/ / https://nginx.org/ |

Ansiblea ja TimescaleDB:tä ei tarvita; Docker Compose korvaa asennusautomaation.

## 4. Tietolähteet
### Pakolliset
| Aineisto | ID / käyttö | Linkki |
|---|---|---|
| Fingrid tuulivoimaennuste | 245, 72 h, 15 min päivitys | https://data.fingrid.fi/datasets/245 |
| Fingrid seuraavan päivän tuulivoima | 246 | https://data.fingrid.fi/datasets/246 |
| Fingrid aurinkovoimaennuste | 248 (72 h, 15 min päivitys), 247 (kerran päivässä) | https://data.fingrid.fi/datasets/248 / https://data.fingrid.fi/datasets/247 |
| Fingrid kulutusennuste | 166, 72 h, 15 min päivitys | https://data.fingrid.fi/datasets/166 |
| Fingrid seuraavan päivän kulutus | 165 | https://data.fingrid.fi/datasets/165 |
| Fingrid toteutunut tuulivoima | 75, varttitieto | https://data.fingrid.fi/datasets/75 |
| Fingrid toteutunut sähkönkulutus | 124, varttitieto; sääpohjaisen kulutusmallin koulutusaineisto | https://data.fingrid.fi/datasets/124 |
| Fingrid kokonaistuotanto | 74 | https://data.fingrid.fi/datasets/74 |
| ENTSO-E Transparency Platform | Oletuslähde hintahistorialle: FI, SE1, SE3, EE day-ahead -hinnat; tuotanto, siirtokapasiteetti, tuotannon käyttökatkot (ydinvoima); API-token | https://transparency.entsoe.eu/ |
| Open-Meteo Single Runs | Ensisijainen backtest: kokonainen säämalliajo, ECMWF IFS HRES maaliskuusta 2024, useimmat muut mallit huhtikuusta 2026 | https://open-meteo.com/en/docs/single-runs-api |
| Open-Meteo Previous Runs | Kiinteät 24–168 h ennustepituudet, täydentävä vertailu; käytetään vain, jos saatavuus ennen päätöshetkeä voidaan osoittaa | https://open-meteo.com/en/docs/previous-runs-api |
| Open-Meteo | Ajantasainen sääennuste: lämpötila, tuuli 100 m, säteily | https://open-meteo.com/en/docs |

### Valinnaiset / varalähteet
| Aineisto | Käyttö | Linkki |
|---|---|---|
| Fingrid reaaliaikainen sähkönkulutus | 193, 3 min, tilannekuva | https://data.fingrid.fi/datasets/193 |
| Sähkötin | Spot-hinnan varalähde, ei-kaupallinen käyttö | https://sahkotin.fi/api |
| Pörssisähkö.net | Vahvistetut hinnat, varalähde | https://porssisahko.net/api |
| Ilmatieteen laitos | HARMONIE ja ECMWF -säämallit | https://en.ilmatieteenlaitos.fi/open-data-manual-forecast-models |
| Nord Pool UMM / REMIT | Käyttökatkoilmoitukset; tarkista käyttöehdot | https://umm.nordpoolgroup.com/ |
| Pohjoismainen vesitilanne | Vesivarastot (NVE, SMHI tms.), hidas piirre 7 vrk -malliin | – |
| Fingrid sähköjärjestelmän tila | Operatiivinen vertailu | https://www.fingrid.fi/sahkomarkkinat/sahkojarjestelman-tila/ |

Fingrid API: https://data.fingrid.fi/instructions. Rekisteröidy ja käytä x-api-key-otsaketta; rajat 10 000 kyselyä/vrk ja yksi haku / 2 s. Jokainen asennus käyttää omaa avaintaan. Open-Meteon ilmainen palvelu ja Sähkötin ovat ei-kaupalliseen käyttöön; tämä mainitaan README:ssä ja lähteet voi vaihtaa. Fingridin ja ENTSO-E:n datan uudelleenjakelun ehdot tarkistetaan ennen kuin mitään dataa (esim. ennustearkistoa) julkaistaan.

Ydinvoiman käyttökatkot (erityisesti OL3) ja naapurialueiden hinnat ovat FI-hinnan piikkien tärkeimpiä selittäjiä, siksi ne ovat pakollisissa.

## 5. Arkkitehtuuri
Kontit (docker compose):
- `db`: PostgreSQL, data nimettyyn volumeen, vain sisäverkossa.
- `collector`: kerääjät omalla sisäisellä ajastimellaan (APScheduler tai vastaava), raakavastaukset pakattuna volumeen.
- `forecaster`: piirteet ja ennuste tunnin välein, ladattu malli.
- `trainer`: valinnainen paikallinen koulutus (compose-profiili, ei käynnisty oletuksena).
- `api`: FastAPI, staattinen kuvaajasivu ja HA-yhteensopivat endpointit.

Ajastus: keräys 15 min välein, sää 1–3 h välein, ennuste tunnin välein. Toteutuneiden hintojen päivitys 15–30 min välein iltapäivän julkaisun jälkeen. Konfiguraatio ympäristömuuttujilla. Kevyen kokoonpanon tavoitteena on toimia 2 GB RAM / Raspberry Pi 4 -luokassa; muistinkäyttö ja suorituskyky varmistetaan mittaamalla aidolla arm64-laitteella. paikallinen koulutus suositus 4 vCPU, 8 GB RAM. Ei GPU-vaatimusta.

## 6. Malli: valmis malli ja paikallinen koulutus
Molemmat tuetaan:
1. **Valmis malli (oletus).** Ylläpitäjä kouluttaa mallin keskitetysti ja julkaisee sen GitHub Releaseen: LightGBM:n oma mallitiedosto (ei Pickle/joblib-deserialisointia), JSON-manifesti, mallityyppi, piirreskeeman versio, koulutusrajan päivämäärä, mittarit, yhteensopivuustiedot ja SHA-256-tarkistussumma. `forecaster` lataa uusimman yhteensopivan mallin käynnistyessä ja tarkistaa päivitykset (esim. kerran päivässä, käyttäjä voi lukita version). Uusi asennus antaa ennusteita heti, kun tarvittava ajantasainen data ja mallin vaatima lyhyt hintahistoria on haettu; pitkää paikallista historiaa ei tarvita. Julkaisu allekirjoitetaan (esim. Cosign), allekirjoitus ja tarkistussumma varmistetaan ennen lataamista käyttöön, uusi malli validoidaan ja aktivoidaan atomisesti. Säilytä edellinen toimiva versio palautusta varten; epäonnistunut päivitys ei saa katkaista ennustamista.
2. **Paikallinen koulutus (valinnainen).** `trainer`-profiili kouluttaa mallin asennuksen omasta datasta samalla koodilla. Paikallinen malli otetaan käyttöön vain, jos se voittaa valmiin mallin samoilla testiriveillä; muuten pysytään valmiissa mallissa.

Piirreskeema versioidaan, ja malli kieltäytyy ajamasta väärällä skeemalla. Mallin koulutus ja tuotanto käyttävät samaa piirteiden muodostusta ja määrittelyä (järjestys, yksiköt, lähde, saatavuusviiveet, puuttuvat arvot). Jos piirteitä puuttuu, valitaan yhteensopiva varamalli ja tila merkitään (`degraded`). Uuden asennuksen perusmallille haetaan tarvittava hintahistoria (vähintään neljä viikkoa neljän viikon mediaania varten); jos historiaakaan ei saada, palautetaan `unavailable` eikä keksittyä hintaa.

## 7. Tietokanta
- source_runs: lähde, dataset, retrieved_at, issued_at (jos saatavilla), status, payload_hash.
- observations: source, metric, area, valid_from, valid_to, value, unit, received_at.
- input_forecasts: source, metric, area, issued_at, retrieved_at, valid_from, valid_to, value, unit, run_id. Säilytä versiot.
- market_prices: area, valid_from, valid_to, price_eur_mwh, published_at, received_at, source.
- model_versions: version, origin (release/local), training_cutoff, feature_schema, artifact_path, sha256, metrics, active.
- price_forecasts: model_version, issued_at, valid_from, valid_to, p10, p50, p90, p_negative, p_high, feature_run_ids.
- evaluation: model_version, issued_at, valid_from, actual, errors, delivery_day_offset.
- tariff_profiles: id, name, margin_snt_kwh, electricity_tax_snt_kwh, transfer_default_snt_kwh, transfer_rules (paikallisajan aikataulut), vat_rate, input_vat_flags, valid_from, valid_to, updated_at. Arvot validoidaan, versioidaan ja säilytetään asennuskohtaisesti; hintaprofiilin muuttaminen ei muuta alkuperäisiä spot-hintoja tai ennusteita. Historialliseen kustannuslaskentaan käytetään ajanjaksolle voimassa ollutta profiilia.

UTC tietokannassa; Europe/Helsinki käyttöliittymässä, kesäaika 23/25 h vuorokaudet huomioitava. Avaimet ja indeksit lähteen, alueen, voimassaoloajan ja ennusteajon mukaan. Idempotentti tuonti. Älä ylikirjoita vanhoja ennusteita. `issued_at` puuttuu usein: reaaliaikaisessa keräyksessä tallenna aina `retrieved_at` ja käytä saatavuusrajana konservatiivisesti myöhäisempää tunnetuista julkaisu- ja hakuajoista. Raakavastaukset pakattuna auditointia varten. Historiallisessa tuonnissa erotetaan alkuperäinen, todennettavissa oleva saatavuusaika nykyisestä tuontiajasta: `available_at` ja sen peruste (`availability_basis`) tallennetaan, eikä pelkkää mallin alustusaikaa pidetä julkaisuhetkenä. Jos saatavuutta ei voida luotettavasti osoittaa, havaintoa ei käytetä backtestissä. `retrieved_at` säilyy aina todellisena hakuhetkenä. Jälkikäteen tuodun arkiston backtestissä käytetään dokumentoitua konservatiivista `available_at`-arvoa, ei nykyistä tuontiaikaa. Raakadatasta säilytetään oletuksena 90 päivää (konfiguroitava), normalisoitu ennustearkisto säilytetään koulutusta varten; pakkaus, deduplikointi, levytilahälytys ja säilytysrajat toteutetaan. Säilytys huomioi lähteiden käyttöehdot.

## 8. Mallinnus
Jäännöskuorma = kulutusennuste – tuuli – aurinko. Lisäksi ydinvoiman ja muiden voimalaitosten käytettävissä oleva kapasiteetti, siirtokapasiteetti, naapurialueiden (SE1, SE3, EE) vain päätöshetkellä julkaistut hinnat ja tuolloin saatavilla olevat kuormaennusteet, vuodenaika, kellonaika, viikonpäivä, pyhäpäivät sekä ennustehetkellä julkaistut aiemmat hinnat. FI-hinta kytkeytyy usein SE1:een tai EE:hen, joten pelkkä Suomen jäännöskuorma ei riitä. Naapurialueiden saman toimitusjakson vahvistamattomat hinnat, myöhemmin toteutuneet kuormat ja siirtovirrat eivät kelpaa piirteiksi. MVP käyttää viivästettyjä, jo julkaistuja hintoja; erilliset naapurialueiden ennusteet ovat jatkokehitystä. Käyttökatkoista ja siirtokapasiteetista käytetään vain päätöshetkellä tiedossa olleita ilmoitusversioita.

Rakennemuutokset: varttimarkkina 1.10.2025, uudet siirtoyhteydet (Aurora Line SE1–FI) ja tuulikapasiteetin kasvu. Tuulituotanto normalisoidaan asennettuun kapasiteettiin, tuoreita aineistoja painotetaan ja tarvittaessa lisätään regiimipiirre.

Perusmallit: edellisen viikon vastaava tunti, viimeisen 4 viikon mediaani ja säännöllistetty regressio. LightGBM:n rinnalle XGBoost vain jos parannus osoitetaan. MVP:ssä P50 (mediaaniregressio) ja empiirinen haarukka erillisen validointijakson residuaaleista, ennustehorisontin mukaan; lukitun testijakson residuaaleja ei käytetä kalibrointiin; myöhemmin P10/P90 kvantiilimalleilla ja kalibroituna. Myöhemmin binääriluokittelijat negatiiviselle hinnalle ja yli 200 EUR/MWh hinnalle, kalibroidut todennäköisyydet.

Jo MVP:ssä rakennetaan sääpohjainen WeatherModel, jossa sääennusteista muodostetaan tuuli- ja kulutuspiirteet; tarvittaessa myös aurinkotuotannon arvio. 7 päivän versiossa laajennetaan tätä mallia pidemmälle. Mallit käyttävät useiden alueiden tuulennopeutta 100 m, lämpötilaa ja säteilyä. Tuulivoiman tehokäyrä ei ole lineaarinen; arvioi alueiden kapasiteettipainot ja validoi toteutunutta tuotantoa vastaan. Säämallien ensemble, jos aineisto ja ehdot sallivat.

KRIITTINEN – tietovuoto: Fingrid 245 huomioi spot-hinnan tuotantoennusteessa noin klo 15.30 edeltävänä päivänä, ja 246 huomioi hinnan seuraavan vuorokauden ensimmäiselle tunnille. Fingridin rajapinnan historiallisten ennusteversioiden saatavuus on varmistettava käytännössä; viimeisin versio ei yksin riitä rehelliseen 72 h -backtestiin. Siksi:
- Oma ennustearkisto käynnistetään heti (päivä 1), jo ennen muuta toteutusta.
- Historiallinen backtest tehdään WeatherModelilla ensisijaisesti Open-Meteo Single Runs -datasta. Valitaan viimeisin kokonainen malliajo, jonka julkaisu oli mahdollinen ennen simuloitua päätöshetkeä; huomioi mallikohtainen laskenta- ja jakeluviive (globaalit mallit tyypillisesti 4–6 h, alueelliset 1–3 h). Previous Runs soveltuu täydentävään vertailuun, ei automaattisesti tietyn päätöshetken rekonstruointiin. Käytetään tuotannossa samaa säämallia ja piirremuunnoksia kuin backtestissä. Tämä tuodaan MVP:hen, ei vasta 7 vrk -vaiheeseen.
- Kun omaa arkistoa on kertynyt riittävästi, koulutetaan erillinen GridModel käyttäen sääpiirteitä ja Fingridin ennusteita vain niiltä versioilta, jotka olivat saatavilla ennen päätöshetkeä ja kohdehinnan julkaisua. 246:n ensimmäisen toimitustunnin hintaohjattu ennuste jätetään pois. GridModel otetaan käyttöön vain, jos se voittaa WeatherModelin samoilla testiriveillä; WeatherModel jää toimivaksi varamalliksi. Toteutuneeseen tuotantoon perustuva kokeilu raportoidaan erikseen, ei ennustetestinä.

Tuntimalliin varttihinnat aggregoidaan aikapainotetuksi keskiarvoksi. Vanhoja tuntihintoja ei käsitellä neljänä itsenäisenä varttihavaintona. Varttimalli koulutetaan aidolla varttidatalla 1.10.2025 alkaen.

## 9. Testaus ja onnistumiskriteerit
Aikajärjestyksessä koulutus/validointi/testi: liukuva backtest ja viimeiset 90 päivää lukittuna testinä. Ei satunnaista jakoa. Jokainen piirre rekonstruoidaan ennusteen julkaisuhetken mukaan.

Arviointi toimituspäivän ja ennustehetken suhteen, ei tasaisina 24 h lohkoina: D+1 aamulla ennen julkaisua, D+2, D+3 ja myöhemmin D+4…D+7. Lisäksi vuodenajoittain ja hintapiikeissä.

Ensisijaiset mittarit (kulutuksen ohjaus):
- Halvimpien tuntien osuma: ennusteen valitsemat N halvinta tuntia osuvat toteutuneiden 2N halvimman joukkoon (osuus päivistä).
- Päivän sisäinen järjestys: Spearman-korrelaatio ennusteen ja toteuman välillä.
- Halvimman yhtäjaksoisen 3 h jakson aloitushetken virhe.
- Taloudellinen ohjaushyöty (regret): ennusteen valitseman toteutuneen kulutusjakson kustannus miinus jälkikäteen optimaalisen sallitun jakson kustannus (EUR ja snt/kWh). Verrataan lisäksi kiinteään yöajoitukseen ja yksinkertaisiin vertailumalleihin. Käytä samaa päätöshetkeä, energiaa, tehoa, määräaikaa ja sallittuja ajankohtia kaikille vertailuille; laske kustannus vahvistetuista toteutuneista hinnoista alkuperäisellä resoluutiolla; simuloi myös uudelleenajoitus hintojen vahvistuessa. Raportoi absoluuttinen kustannusero myös negatiivisilla hinnoilla. Ennustemallin vertailumittarit perustuvat spot-hintaan; kulutuksen ohjauksen kustannusvertailu voidaan laskea myös käyttäjän hintaprofiililla, jolloin aikavaihteluun sidottu siirtomaksu huomioidaan samoilla ehdoilla kaikille vertailuille.

Toissijaiset: MAE snt/kWh, RMSE, bias, pinball loss, P10–P90-kattavuus (tavoite noin 80 %), Brier score, hintapiikkien precision/recall (todennäköisyysmittarit vasta luokittelijoiden valmistuttua). Kaikkia verrataan samoilla testiriveillä perusmalliin.

MVP hyväksytään, kun datakeruu on toistettava, tietovuototestit läpäisty ja malli voittaa perusmallin halvimpien tuntien osumassa ja MAE:ssa D+2:lle; tavoite vähintään 10 % parannus, ei lupaus. Regret raportoidaan samoilla testiriveillä ja sen tulee olla vertailumallia pienempi ennen kulutuksen ohjaukseen suosittelemista. Mittarit julkaistaan mallin mukana Releasessa.

Testaa myös aikavyöhyke, negatiiviset hinnat, sivutus, puuttuvat arvot, API:n virheet ja käyttörajat, tuoreus, mallin lataus ja tarkistussumma, väärän skeeman hylkäys sekä palautus aiempaan malliversioon. Testaa lisäksi käyttäjän hintaprofiilit: verolliset ja verottomat syötteet, ALV:n lisääminen vain kerran, negatiivinen spot-hinta, päivä-/yötariffin vaihtuminen ja kesäaika, hintakomponenttien summa sekä puuttuvat/virheelliset arvot. CI ajaa testit ja rakentaa imaget jokaisesta PR:stä; amd64- ja arm64-ajot sekä muistinkäyttö testataan ennen julkaisua. Testataan myös puuttuvien lähteiden varamalli, uuden asennuksen historiatuonti ja häiriötilanteen palautuminen.

## 10. Rajapinta ja käyttöliittymä
GET /api/v1/prices?start=&end= – vahvistetut hinnat
GET /api/v1/forecast?hours=72&resolution=60 – ennuste, empiirinen haarukka MVP:ssä, kvantiilit myöhemmin
GET /api/v1/timeline?hours=72 – yhtenäinen vahvistettujen varttihintojen ja tuntiennusteiden sarja; vahvistettu hinta syrjäyttää ennusteen samalla jaksolla
GET /api/v1/cheap-periods?hours=3&within=48 – halvimmat yhtäjaksoiset jaksot
GET /api/v1/tariff-profile – käyttäjän hintaprofiili
PUT /api/v1/tariff-profile – validoitu hintaprofiilin päivitys (vain valtuutettu paikallinen ylläpitäjä)
GET /api/v1/ha/sensor – Home Assistantin REST-sensorille sopiva tiivis vastaus (nykyhinta, seuraavat tunnit, halvin jakso)
GET /api/v1/production/forecast – tuuli, aurinko ja kulutus
GET /api/v1/metrics – mallin toteutunut tarkkuus
GET /health – riippuvuudet, datan tuoreus, aktiivinen malli

Hintarajapintojen oletus säilyy spot-hintana. Valinnaisella price_mode=total-parametrilla /timeline-, /prices-, /forecast-, /cheap-periods- ja /ha/sensor-endpointit palauttavat hintaprofiilin perusteella lasketun hinnan sekä erittelyn (spot, margin, transfer, electricity_tax, vat, total_net, total_gross; snt/kWh) ja profiilin tunnisteen/version. Halvimpien jaksojen vertailu käyttää valittua hintatilaa ja aikavaihtelun huomioivaa siirtomaksua; laskenta painotetaan jakson kestolla ja tariffirajan ylittävät jaksot jaetaan tarvittaessa, ennusteen tuntiresoluutiota muuttamatta. Puutteellisella profiililla kokonaishinta on unavailable, mutta spot-hinta näytetään normaalisti.

Kaikki vastaukset sisältävät aikaleimat, yksiköt, lähteet, malliversion ja tilan (confirmed/forecast/stale/degraded/unavailable). Puuttuvat ennustearvot ja vielä toteuttamattomat todennäköisyydet palautetaan null-arvoina; ei teeskennellä tarkempaa resoluutiota. API:n käyttö Home Assistantissa: https://www.home-assistant.io/integrations/rest/. Dokumentaatio FastAPI OpenAPI.

MVP: Home Assistant REST-sensorit ja valmis esimerkkikonfiguraatio (esim. ApexCharts-kortti) README:ssä, sekä yksi staattinen ECharts-sivu (vahvistettu yhtenäinen, ennuste katkoviiva, haarukka varjostettuna). MVP:n asetussivulla käyttäjä syöttää ja muokkaa marginaalin, siirtohinnan (kiinteä tai ajastettu), sähköveron ja ALV:n, valitsee verollisen/verottoman syötteen ja vaihtaa spot- sekä kokonaishintanäkymän välillä. Kuvaajan työkaluvihje ja taulukko erittelevät komponentit; Home Assistant voi valita kumman tahansa hintatilan. Myöhemmin Vue-käyttöliittymä: 7 päivän näkymä, tuuli/kulutus, ennustevirheiden raportti, mallin ja lähteiden tila.

## 11. Projektirakenne
    spotforecast/
      collectors/
      features/
      models/
      evaluation/
      api/
      web/
      migrations/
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

API-avaimet `.env`-tiedostossa (ei Git-repoon, `.env.example` mallina). Tietokanta vain compose-sisäverkossa. API kuuntelee oletuksena vain paikallisesti; jos se avataan verkkoon, ohjeistetaan HTTPS-proxy ja rate limit sekä valinnainen Bearer-token-autentikointi (pakollinen julkiselle API:lle). Home Assistantin lähiverkkokäyttö dokumentoidaan erikseen. Riippuvuusversiot lukitaan ja konttien perusimaget pinataan hallittuihin versioihin. Kontit ajetaan ei-root-käyttäjänä. Lokien kierto Dockerin lokiasetuksilla. README ohjeistaa volumejen varmuuskopioinnin ja palautuksen. Salaisuuksia ei lokiin. Uudelleenyritykset eksponentiaalisella viiveellä. Viimeisin kelvollinen ennuste voidaan näyttää vanhentuneeksi merkittynä.

## 12. Vaiheistus ja työmäärä (suuntaa antava)
| Vaihe | Työ | Valmis kun |
|---|---|---|
| 0, heti | Kevyt arkistoija (245, 246, 247, 248, 165, 166) raakana levylle | Ennustearkisto kertyy |
| 1, 1–2 pv | Repo, lisenssi, Docker Compose, DB-skeema, CI | `docker compose up` toimii puhtaalla koneella |
| 2, 2–4 pv | Kerääjät, ENTSO-E-hintahistoria (FI + naapurit), käyttökatkot, Open-Meteo Single Runs, toteutunut kulutus | Tuore ja auditoitava data, rajapintatestit |
| 3, 3–5 pv | Perusmallit, WeatherModel, sääpohjainen backtest, LightGBM P50 ja regret | Aikajaksotettu backtest ja ensisijaiset mittarit |
| 4, 2–3 pv | FastAPI, HA-sensori, staattinen kuvaajasivu, hintaprofiili ja erittely | HA näyttää ennusteen, käyttäjän kokonaiskustannukset ja parametrit toimivat, API dokumentoitu |
| 5, 2–3 pv | Allekirjoitettu mallijulkaisu, turvallinen mallin lataus, valinnainen trainer, arm64-testit | Uusi asennus ennustaa ilman omaa historiaa |
| 6, 4–8 pv | GridModel arkiston riittäessä, kvantiilit, luokittelijat, 7 vrk, Vue-UI, HA-lisäosa | Parannus todistettu, epävarmuus kalibroitu |

MVP (vaiheet 0–5) arviolta 10–17 työpäivää. Ennustearkiston kertyminen rajaa, milloin Fingridin ennusteita voi käyttää piirteinä; siihen asti sääpohjainen malli on päämalli. Tuntiennuste ensin, varttiennuste myöhemmin. Ohjelmistot ovat maksuttomia; kaupallinen sää- tai hintadata on käyttäjän oma valinta.

## 13. Vertailupalvelut
- https://openwindcast.com/fi/wind-power-forecast/finland/ – ennusteiden jälkiseuranta.
- https://sahkotk.fi/ennuste/miten/ – usean päivän ennuste.
- https://porssisahkot.fi/ennuste/ – vertailumallit.
Näitä käytetään vertailutasona, ei koulutusdatan lähteenä ilman käyttöoikeutta.

## 14. Ensimmäinen toteutettava kokonaisuus
1. Käynnistä ennustearkistoija heti (vaihe 0) ja rekisteröi Fingridin ja ENTSO-E:n API-tunnukset; ENTSO-E-tokenin saaminen voi kestää päiviä.
2. Luo repon runko: lisenssi, Docker Compose, CI ja tietokantaskeema.
3. Toteuta kerääjät ja hintahistorian tuonti ENTSO-E:stä.
4. Tee perusmallit ja WeatherModelin sääpohjainen Single Runs -backtest ennen käyttöliittymää; mittaa myös regret.
5. Julkaise ensimmäinen valmis malli vasta, kun se voittaa perusmallin ensisijaisissa mittareissa.

Lähteiden kuvaukset tarkistettu 10.12.2026; API-kutsuja ja lisenssien soveltuvuutta ei testattu käytännössä. Ohjelmistovalinnat ja aikataulut ovat suunnitteluehdotuksia, eivät sitovia vaatimuksia.
