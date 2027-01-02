# Live data release V2.8

[The 40-factor matrix](CORE_SOURCE_AUDIT.md) identifies the policy, inflation, labour, PMI and GDP series used by `CORE_V2_8_2026_09`. The current release status comes from the last completed collector batch and the read-time eligibility checks. Both currencies must qualify on all five factors. A currency can appear in descriptive research at 50% coverage. Coverage measures available model weight and conveys no probability of a successful trade.

## Source and release checks

The reference period, release time, source verification time and collector completion serve separate purposes. A failed request never refreshes verification. An unknown calendar requires hourly rechecking. A known release deadline can expire before the maximum age for a series. A date without a verified hour is handled conservatively from the start of the corresponding local day.

Official preliminary estimates carry their release status. The CPI tables distinguish HICP for Switzerland and the euro area from national CPI. Swiss HICP comes from the Federal Statistical Office. Eurostat uses the fixed EA21 series. The New Zealand CPI is quarterly and retains its separate 180-day maximum. The UK labour rate covers a rolling three-month period. Swiss and New Zealand unemployment rates are quarterly.

The [UK GDP source check](ONS_GDP_FALLBACK_2026_09.md) compares publication families. Conflicting results for a single release block that observation. Growth calculations compare the same reference period one year apart. A provider-supplied annual rate enters the model directly. Missing and invalid observations remain unavailable. A published numeric zero can be valid.

## Excluded bond feed

The [GBOND product documentation](https://eodhd.com/financial-apis/macroeconomic-data-api) lists Fundamentals Data Feed and All-in-One. Both are [paid plans](https://eodhd.com/pricing). A free account quota does not establish access to a specific series or public redistribution rights. The dashboard leaves the EODHD key unset and the scheduled job does not receive it. The job excludes the historical provider ledger and both caches from staging. Historical local readers and tests retain the previous attempt limits. EODHD observations do not qualify for live monetary policy. Historical calculations also exclude cached GBOND observations from two-year and five-year yields and from two-year trend calculations. The separate archive reader remains available for offline inspection. The Canadian rights hold applies before a historical lookup or direct Valet request. Historical changes use the observation date, compare the same source and retain missing differences as unavailable. A verified zero remains numeric.

## Public context and comparison

The pair view reads both currencies from one completed batch and rechecks eligibility. Only like periods and measurement bases qualify for a difference. Labour force definitions vary by country, so the view displays those levels separately. Figures marked provisional remain provisional when compared. No comparison changes CORE, score weights or the 100% pair gate.

The calendar separates release evidence in the current batch, Eurostat calendar days and the central banks’ dated announcements. The policy entries in `release_calendar.py` expire individually. Verify the decision date and time zone with the linked institutions before adding further entries. A date alone never establishes a data release time.

The [BEA schedule](https://www.bea.gov/news/schedule/full) and [ESRI announcement](https://www.esri.cao.go.jp/en/sna/data/sokuhou/files/2026/qe263_2/pdf/gaiyou2632_e.pdf) establish upcoming GDP publications independently of collector availability. The calendar shows the next such notice per country only when the batch lacks a GDP calendar entry. Notices never refresh a measurement, extend a deadline or release a score.

The optional [ECB daily XML reference rates](https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml) cover seven currencies per euro. The regular collector checks the bulletin after provider reservation. An unset or empty `FX_ECB_DAILY` repository variable enables this step by default. Set it to `disabled` to pause it. Only `enabled` is accepted as an explicit opt-in. The collector skips the HTTP request if the cached reference day is current. Only the central job reads the bulletin. The dashboard can read the validated local file or a copy from its pinned public revision. The reference rates are descriptive context. They are unsuitable for trade entries, exits and historical fills. [ECB usage policy](https://www.ecb.europa.eu/stats/ecb_statistics/governance_and_quality_framework/html/usage_policy.en.html).

## Central collection and public state

`run_data_collection.py --live-only` collects normalized CORE observations. Scheduled preflight checks run at minutes 07, 17, 27, 37, 47 and 57. The preflight limits regular collection to roughly 30-minute intervals. A future start or completion timestamp cannot override a valid recent timestamp in the other file. The durable reservation check runs first for regular attempts. The separate daily job runs at 22:00 UTC. Requests are deduplicated within each run. The transport blocks direct provider access from the dashboard. The live views read `live_core_data.json`. Old raw/history/context panels can be incomplete and are labelled as such. Backtesting algorithms and historic snapshots have not been rewritten.

If policy proofs disagree, the old rate remains blocked through timeouts and partial responses until two matching official proofs pass verification. Conflicting rates for one observation date cannot confirm a hold. Legacy caches with an unresolved candidate remain blocked even if the status reverted to last verified.

The public cache includes only an explicit projection of market observations and provenance. Raw provider responses, headers, tokens and request URLs are not persisted. Observations are validated again on read. The site checks freshness even when the scheduler stops. Scheduled jobs can be delayed; this is not a one-hour service guarantee.

Provider telemetry counts requests in the last run and UTC day. Actual account limits, reset times and remaining balances are UNKNOWN unless independently established. Local counts measure usage observed here. The operator view is password protected. No outbound alert service is configured.

HTTP 429/503 Retry-After deadlines are normalized to UTC and carried in collector status across restarts. Later runs send no request before a confirmed deadline. The cooldown gives no information about the remaining budget or a quota reset. Only normalized deadlines are persisted, never raw headers. An abrupt process termination before the existing status write can still lose a newly received deadline.

## Active restrictions

- The PMI hold covers all eight original survey pairs. Automated access and public redistribution must be established for both components. The hold blocks every pair signal. The score and detail readers require both component values for the same reference month. They reject missing, stale or inconsistent inputs. Held PMI and Canadian monetary records can only display the configured explanation, even when a cache contains unverified free text.
- GBP, CHF, AUD and NZD lack a qualified daily two-year government yield route. The RBNZ automation restriction remains in force.
- The [Canadian benchmark methodology](https://www.bankofcanada.ca/rates/interest-rates/lookup-bond-yields/notes-on-canadian-bond-yields/) identifies a joint source. The [publication hold](source_contracts.py) applies to both the collector and the display until reuse rights for this series are established.
- The VIX, COT, options and reference-rate panels provide context only. A failed CFTC weekly-file check prevents the use of unconfirmed positions. Foreign-market identifiers such as [CBOE VIX 1170E1](https://www.cftc.gov/MarketReports/CommitmentsofTraders/HistoricalSpecialAnnouncements/index.htm) can occur in an all-markets file. The weekly reader only accepts the seven specified currency codes with their corresponding market names. The [CFTC Legacy field definitions](https://www.cftc.gov/MarketReports/CommitmentsofTraders/HistoricalViewable/cotvariableslegacy.html) identify fields 1–4 and 9–10 for the headerless weekly reader. If an FX market name is present in named weekly or annual input, its code must match. The panel checks both supplied names and both versions of each gross position column for conflicts. The last 156 unique observations are ranked only after checking duplicate dates.

## Snapshot updates

A failed public refresh retains the original generation and all its deadlines. During the cooldown, an atomic local status file carries only the attempt time and a fixed outcome code across workers. It cannot change the polling schedule. A missing or corrupt payload is never displayed. A separate, strictly newer verified generation can supersede it only if the previous commit pointer and manifest still agree on the time and identity. Damaged metadata, unsafe paths and rollbacks remain blocked.

The public reader distinguishes TLS, timeout and connection failures using fixed warning labels. No transport details enter the public messages. All failures retain the normal poll interval and the prior expiry times.

The public snapshot reader consumes partial blocks up to 16 KiB on compatible HTTP transports. It checks the decoded size, response deadline and overall time limit through end of stream. An incomplete unencoded body with a declared length is rejected. Retries, polling intervals and certificate verification stay unchanged.

The snapshot reader uses the fixed numeric GitHub project ID. It derives the raw file path from the canonical main-branch response in memory. Only the expected repository name, a single valid owner segment, fixed HTTPS hosts and a full commit ID are allowed. Before the first successful reference lookup after restart, optional COT and ECB files can use the same project's contents endpoint at the pinned revision. The BLS client identifies the application and version without sending an account or repository link.

The selected live view checks each macro series against its source, identifier, link, measure and reference period before using a stored score. It verifies the unchanged CORE formula and clipping for inflation, unemployment and real GDP. A failed consistency check withholds that factor. Network access, a new observation and a successful pair comparison are never prerequisites for this read-only check.

The live monetary view also matches the daily two-year instrument, source and link for each country. The eligible inputs are the Treasury BC_2YEAR field (XML or TextView), the Bundesbank BBSSY.D.REN.EUR.A610.000000WT0202.A benchmark and Japan MOF's 2Y field. A mismatched period or maturity blocks the individual factor. The view independently checks the stored clipped 50/50 policy and yield score and leaves the original record unchanged. These checks establish internal consistency only. They cannot detect a coordinated alteration of all fields.

The pinned CORE view verifies two distinct official HTTPS records for the same currency, instrument and rate. The collector and reader share instrument definitions, allowed hosts and evidence age limits. The decision and effective dates must have been reached at completion, using Tokyo time for JPY. The earliest applicable deadline governs. A missing, conflicting or overdue proof blocks the monetary factor independently of other factors. The raw indicator view also flags retained and preliminary readings.

A failed policy recheck can leave a previously verified rate inside its original one-hour window. The overview, source table and yield tab flag this separately from a successful bond fetch. The direct pair comparison omits the affected factor until a clean recheck. The policy clock, source deadlines and score are unchanged. Unverified changes cannot supply a policy rate.

The display pins one validated revision per render. An in-progress public snapshot read can complete in the background. A full rerun adopts any newer completed batch. Failed updates preserve the existing verification deadlines. The polling interval and server-provided retry deadlines apply across restarts. Optional COT and ECB files use the selected revision. A missing file leaves the corresponding context unavailable unless the dedicated reader can validate a bundled file.

## Credential security

The browser needs no provider credential. Store secrets separately for the data collector and any operator interface. The collection workflow references FRED, e-Stat and FCS only. The optional local template is [.env.example](.env.example). Keep `.env` next to `app.py` and outside version control. Use literal values. The loader skips symbolic links, variable expansions and unknown settings. Existing environment values take precedence. The collector skips the operator password in this local file.

Any previously exposed key requires provider-side revocation or rotation. The [provider guard](provider_transport.py) blocks affected hosts until the operator explicitly confirms replacement using `FX_ROTATED_PROVIDER_HOSTS`. Changing a setting cannot rotate a credential. Never include a key, operator password, private filesystem path or a raw error response in a published artifact.

## Verification evidence

### Live display consistency audit

The labour and two-year yield views use the same validated snapshot as CORE. They preserve the source, reference period and adjustment labels. The 40-factor view shows the yield and policy rate separately. Missing historical comparisons stay unavailable.

Live VIX remains unavailable without a qualified original observation. The dashboard excludes hardcoded levels and ETF prices. New snapshots omit unsupported confidence percentages. The [FRED terms](https://fred.stlouisfed.org/docs/api/terms_of_use.html) distinguish API access from reuse rights for data owned by others. Eurostat attribution appears in the source table. CORE scores are dashboard calculations.

- https://ec.europa.eu/eurostat/help/copyright-notice
- https://ec.europa.eu/eurostat/cache/metadata/en/une_rt_m_esms.htm
- https://ec.europa.eu/eurostat/cache/metadata/en/namq_10_gdp_esms.htm
- https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/qa.htm
- https://www.mof.go.jp/english/about_mof/notice/index.html
- https://fred.stlouisfed.org/docs/api/fred/series.html

---

## Historical notes from September 2026

Version `CORE_V2_7_2026_09` required all five factors in both currencies for a pair signal. It retained the 50% research threshold for individual currencies. The factor weights were 35%, 20%, 20%, 20% and 5%. These thresholds and weights continue in V2.8.

### Adapter checks on 7 September 2026

- The euro-area calculation used the German two-year benchmark `BBSSY.D.REN.EUR.A610.000000WT0202.A`. The reader checks series identity, units, dates and status flags.
- The Bank of Canada Valet identifier was `BD.CDN.2YR.DQ.YLD`. The Canadian publication hold now applies.
- The quarterly Stats NZ CPI reader checked the title, reference quarter, annual series and publication time.
- The FCS reader checked daily quotes against the requested pair, time interval, price bounds and observation date.
- The previous design included an EODHD cache fallback. The current model excludes that route. See [Excluded bond feed](#excluded-bond-feed).

## Scheduled releases and eligibility

The [Stats NZ calendar](https://www.stats.govt.nz/release-calendar/) links to an [iCalendar schedule](https://www.stats.govt.nz/release-calendar/calendar-export). The quarterly GDP, CPI and labour market events listed on 12 December 2026 start at 10:45 in Auckland. The monthly April 2027 CPI event is outside the quarterly contract.

Statistics Canada [announced the Q4 2026 GDP release](https://www150.statcan.gc.ca/n1/daily-quotidien/261130/dq261130a-eng.htm) for 1 March 2027. The displayed time follows [The Daily’s regular schedule](https://www150.statcan.gc.ca/n1/dai-quo/cal2-eng.htm) at 08:30 Eastern. The calendar converts announced times to Berlin time. It keeps the existing midnight eligibility deadlines in the source time zones. Neither the schedule nor a past release time confirms a new observation.

## Protected operator functions

Editing manual COT entries, clearing the data cache and enabling emergency overrides require operator authorization. The refresh button redisplays the shared snapshot. The central collector owns official policy updates. Manual rate fields start empty. Only explicitly entered rates affect the operator’s chart, where the affected currencies are identified. The official sidebar table, its CSV and live CORE keep the centrally verified data. Manual COT entries require an explicit choice of currency, direction, position, percentile, report date and source. Zero is a valid numeric entry.

Use public HTTPS citations without credentials, contact details, private hosts, query strings or fragments for manual COT reports and the private economic surprise journal. The app checks encoded links and common credential patterns when saving or reading these records. It makes no request to a citation. A rejected COT reference cannot populate the table. An invalid journal entry blocks the whole journal, including downloads, and leaves the stored file unchanged. These checks cannot identify arbitrary names or unmarked secrets. Keep personal information and keys out of all form fields.

To enable operator access, configure `DASHBOARD_OPERATOR_PASSWORD` as a long random secret (minimum 16 characters) in Streamlit Settings → Secrets. Never commit its value. Use the sidebar login form over HTTPS. The form clears after submission. A server-side session proof is checked against the configured secret for each protected action. Signing out, restarting the server or rotating the loaded secret revokes access. Sign out before leaving a shared device. Leave it unset to keep all public editing locked. Local manual COT files are not a durable multi-instance database.

The PMI hold covers historical queries, including the last two days. The dashboard never reconstructs an earlier release from a current country list, generic series aliases or cached event labels. No original survey pair is qualified yet. Historical records on disk are unchanged. Business confidence remains separate.

Stored PMI observations must preserve both source labels, component values,
the reference month, the equal-weight mean and the matching score. These
checks do not establish licensing or first availability. A changed component
prevents reuse during a source outage. Historical regime evaluation requires
the same qualified pair. A manufacturing change alone, employment proxies
and generic growth events cannot supply a PMI adjustment.

Historical US and euro area inflation queries without a dated vintage remain
unavailable. The US reference month does not establish a release date. The
older EA19 series cannot replace EA21. Index-level comparisons elsewhere
require a unique matching reference month or quarter a year earlier.

Research corrections for Australia, Canada and New Zealand leave unverified
commodity and survey levels unavailable. A centered PMI or a clipped oil
return cannot feed a level threshold. A broad raw materials index cannot
establish a milk price. These contextual corrections are outside live CORE.


## Historical outcomes

A displayed factor needs an observation date no later than its recorded batch. Where present, publication, embargo and verification timestamps must fit that batch. Expiry is checked at the recorded eligibility check. New currency snapshots preserve the last successful collector check for each available factor separately from publication times and the latest attempt. This clock can mark the start of the collection run. It is not necessarily the instant the source responded. Older records do not always include individual verification times. The archive flags hourly checks without a recorded factor time. Calendar dates without a time zone are not treated as UTC publication timestamps.

The [legacy inflation check times](research_data/legacy_inflation_checks.json) come from the original completed collections for 59 GBP and 61 CAD snapshots. Each key is the SHA-256 of the entire corresponding currency record serialized with Python JSON, sorted keys, ASCII escaping and compact separators. The value is the collector record's successful UTC check time. The comparison matched the exact batch, model, series, source, reference date, value, score and eligibility interval. A pinned file digest and exact record match are required. The supplement only labels already accepted rows. It cannot change a score, admit an entry or refresh a live value.

The pair reader checks that enough weekdays passed between successive exits. This is a lower bound, since missing bars and holidays can lengthen the interval. The writer counts observed weekday bars and stops extending a record if an existing dated exit has shifted or its close changed in the new series. Existing exits remain intact.

Invalid historical entries remain excluded. New outcomes require eligible observations with dated entry prices. Missing history cannot support claims about trading performance.

An official provisional release can form part of a dated currency snapshot.
The archive checks the source, series, period, units, release evidence,
original check time and recomputed score. A display label alone cannot
qualify a value. Earlier writers used a generic checked label, so the
reader also identifies estimates from the original source flags. Public
tables and downloads name the affected factors. A change in provisional
status interrupts the historical score comparison. A failed recheck
remains excluded. Reading the archive never rewrites saved observations.

## Source documentation

- https://www.bundesbank.de/en/statistics/overview-of-the-statistical-series/-/3-yields-of-current-federal-securities-914558
- https://www.bankofcanada.ca/valet/docs/
- https://www.bankofcanada.ca/valet/lists/series/json
- https://www.stats.govt.nz/information-releases/consumers-price-index-june-2026-quarter/
- https://fcsapi.com/document/forex-api
- https://eodhd.com/financial-apis/macroeconomic-data-api
- https://eodhd.com/financial-apis/economic-events-data-api

### Publication checks

The live, niche and Japanese Ministry of Finance workflows check the same
data files that they stage. The MoF publisher checks both the reservation
and completion. A rejected completion keeps the published attempt open
and blocks an automatic retry. The Japanese CSV uses CP932. The
offline check rejects malformed JSON, duplicate keys, symlink outputs, common
credential fields, contact details, private paths and recognizable tokens.
Optional missing products stay absent. The public BIS series key D.NZ and two
fixed missing-key diagnostics are expected. The checker reads no credentials
and logs a fixed error on refusal. An unexpected pre-staged change stops the
commit. Collector status files also have dedicated field projections. Pattern
checks cannot recognize every personal name or unlabeled opaque string.

### Changes in two-year yields

The bond table and currency detail view use the current eligible rate and
the same nominal two-year series from the project's daily history. The
difference is in basis points. The comparison dates are exactly seven days
and one calendar month before the observation, capped at the end of the
shorter month. An absent, conflicting or later-captured comparison remains
unavailable. No interpolation or nearest-day substitution is used.

The history reader checks the archived currency record, the instrument and
the monetary score. It uses the original successful factor check time.
For legacy records captured before this field existed, the pinned file
`research_data/legacy_yield_checks.json` contains only SHA-256 fingerprints
of the exact currency records and check timestamps from their matching
completed collector runs. The supplement covers 93 records with observation
dates from 9 November 2026 onward. It cannot admit a rejected history row.
Future captures carry their own check times. These descriptive comparisons
require no provider request and never affect CORE or signal eligibility.

The 15-day age limit is evaluated at the time of the historical capture.
A provisional GDP or inflation figure does not by itself invalidate a
separately verified two-year observation. A provisional yield is excluded.
Missing two-year yields do not remove independently verified official policy
rates from the sources table. Those rates expire on their own deadlines
and cannot qualify the combined monetary score by themselves.

### Calendar downloads

The calendar tab offers a single import into a calendar app for the next
14 days or all currently listed releases with verified times. Both files
respect the selected currency filter. The export shares the displayed
schedule and omits dates without confirmed times, internal deadlines,
expired events and index-only notices. It contains UTC point events,
stable public identifiers and publisher names. No subscriptions, reminders,
attendees or account details are embedded. The export makes no network
requests and has no effect on the model.

### Pair observation sheet

The pair tab uses the calendar's already validated local batch and UTC cutoff.
The next 14 calendar days include only approved timed events for the two
selected currencies. Missing dates do not imply an empty economic calendar.
Values and differences follow the same eligibility, period and series checks
as the existing pair comparison. The 15-minute advisory evaluates existing
expiry rules assuming no refresh. It changes no validity window or polling
interval. The text file is a point-in-time worksheet for offline observations
after five and ten trading days. It does not collect notes, forecast prices,
derive FX rates or modify CORE, research holds or the signal history.

For an eligible automatic CFTC row the sheet shows the changes in reported
noncommercial long and short contracts separately. It checks adjacent report
weeks and reconciles the weekly net change. The two sides describe position
stocks, not the underlying trades. Manual inputs and stale or missing reports
do not qualify. No synthetic USD position or FX price is created.

### Same-day US and Japanese government yields

The official Treasury and Japanese Ministry of Finance 2Y readers also
extract 5Y and 10Y when available on the selected row. This adds no request.
The [Treasury nominal par curve](https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView?type=daily_treasury_yield_curve)
uses BC_5YEAR and BC_10YEAR (or the matching 5 Yr and 10 Yr table columns).
The [MOF coupon curve](https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv)
uses 5Y and 10Y. These percentages share the source and observation day of
the corresponding two-year instrument. A missing or unconfirmed tenor stays
blank. The slope in basis points is 100 × (10Y − 2Y). These columns have no
effect on monetary policy weights, scores or pair eligibility.

The two-year eligibility check uses the earlier of the stored deadline and
15 days from the reference date. The observation cannot postdate its check.
A Treasury table with a merged cell through the 2 Yr column is ambiguous.
A span after 2 Yr suppresses the optional tenors. If XML and TextView
disagree for the same day, the collector records the day and disputed
maturities. It withholds those maturities through retries and restarts until
a newer verified trading day arrives. A 2Y conflict also blocks the monetary
score. If a failed update interrupts the comparison, the collector retains
only same-day equality hashes for the previous official quotes. They cannot
supply yields or refresh the score. The shared reader rejects a generation
that drops a known dispute without a newer confirmed day. The data collector
makes no additional requests for this check.

The collector selects the Treasury month using the New York observation
date. If weekends or holidays precede the first possible observation, it
requests the month containing the last possible close and requires that
exact day. On 2 January 2027 the [December Treasury XML](https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?data=daily_treasury_yield_curve&field_tdr_date_value_month=202612)
gave 31 December 2026 for all three maturities. Each matched its existing
same-day comparison record. An HTTP 404 never grants permission to use an
older record. The original observation date and expiry still apply.

The Bank of Japan decision lookup can check the preceding annual index
only when the current index is explicitly empty or the exact expected
HTTPS request returns an unambiguous 404. The collector retains just the
year for this check, with no error body or URL. Other failures, redirects,
partial responses and retry instructions do not qualify. The decision,
effective date and the two rate proofs still have to agree.

### US publication deadlines

On 2 January 2027 the [employment schedule](https://www.bls.gov/schedule/news_release/empsit.htm)
and the [consumer price schedule](https://www.bls.gov/schedule/news_release/cpi.htm)
matched the [2027 BLS calendar](https://www.bls.gov/schedule/2027/home.htm)
for all twelve scheduled releases of each series. Each row is keyed by
reference month. The 2027 calendar starts with the December 2026 reports.
Times are converted from New York local time, including the US daylight
saving transitions. The next deadline expires the previous report. It
does not establish that a new report was released. The alternative API
still requires verified transport failures, the 24-hour wait, the exact
month, a known successor, the existing daily limit and a matching observation.
No dates are extrapolated past the verified rows.

### US producer prices

The research panel follows the [BLS PPI schedule](https://www.bls.gov/schedule/news_release/ppi.htm)
checked on 15 December 2026, at 08:30 New York time. The calendar indicates
when to check for a new observation. It cannot establish actual publication.
The [official series catalogue](https://download.bls.gov/pub/time.series/wp/wp.series)
identifies WPSFD4 and WPUFD4 as final demand, WPSFD49104 and WPUFD49104 as
final demand less foods and energy. The latter includes trade services.
Monthly changes use seasonally adjusted indexes. Annual changes use
unadjusted indexes. Both use exact calendar comparisons, with rounding to
one decimal place. Revisions and small differences from published changes
are possible.

The existing collector requests the four series in one [BLS v1 call](https://www.bls.gov/developers/api_signature.htm)
when a new month is due. It checks all four derived changes against FD 4 and
FD 49104 in [Table 1](https://www.bls.gov/news.release/ppi.htm) for the same
month before publication. The app reads only the resulting changes, series
identifiers, preliminary status, retrieval time and public source.
The rates disappear at the next scheduled release
and outside the verified calendar. Missing series, missing comparison months
and mismatched periods cannot contribute values to the panel. No PPI data
enter CORE. [BLS API terms](https://www.bls.gov/developers/termsOfService.htm)
apply. BLS.gov cannot vouch for the data or analyses derived from these data
after the data have been retrieved from BLS.gov.


### National producer price measures

The Inflation tab includes separate UK and Swiss panels. These series are for
context only. Each panel requires two complete observations from the same
release. The checked calendars end at the last confirmed boundary. Sources
can revise both the data and the schedule.

- UK. [Office for National Statistics, Producer price inflation statistics](https://www.ons.gov.uk/economy/inflationandpriceindices/datasets/producerpriceinflationstatistics).
  GB7S and GBBV are domestic manufacturing output prices. GBBV excludes
  food, beverages, tobacco and petroleum products. Use the published monthly
  and annual changes because the rounded indices can give different results.
  Contains public sector information licensed under the
  [Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/).
  The collector verifies both release dates in the listing and workbook,
  the licence, file path, series identifiers, provisional status and
  rounding bounds. Two fixed-origin GETs at most per monthly check.
  The [ONS contact policy](https://www.ons.gov.uk/help/fair-use-policy)
  is addressed through a public project page and the existing GitHub
  Issues channel. The request sends a fixed application identifier with
  the page URL. It uses no account name, email, cookies or API credentials.
  Stop collection if that contact route becomes unavailable.
  [Calendar](https://www.ons.gov.uk/releasecalendar?keywords=producer&release-type=type-upcoming&page=1&limit=50).
- Switzerland. Bundesamt für Statistik (BFS), Produzenten- und Importpreisindex,
  Produzentenpreisindex (PPI), Detailergebnisse. [November 2026](https://statistik.admin.ch/de/asset/37092251),
  [OPEN-BY](https://opendata.swiss/de/terms-of-use#terms_by).
  The national core series 9301_2 excludes raw materials and certain volatile
  products. It retains some food and energy. The collector verifies OPEN-BY
  on both the workbook and release, the dated package, 2025 base, weight,
  precise exclusion note and both monthly and annual calculations against
  the German press table. Changed definitions require review.
  [Calendar](https://statistik.admin.ch/de/aktuell/agenda?title=Produzenten-+und+Importpreisindex).

US, UK and Swiss PPI checks use the existing collection workflow. A reservation
must be pushed before the first network call. There is one attempt per new
month, no earlier than 15 minutes after the scheduled publication. If the
attempt fails or is interrupted, investigate the reserved period before
considering another attempt. The previous snapshot remains untouched and
expires on schedule. No provider response bodies enter the repository.
The access dates are recorded in each snapshot and displayed in Berlin time.
For new issues, the collector records when it received the last required
response in full and when it finished checking the issue. Both times must
fall within the same 15-minute reservation and before the next release.
The reader compares the issue, order of responses and reservation with
the collection record before display and export. Earlier issues lack this
evidence. Their first receipt remains blank even if a check time is available.

### Yield curves

The Japanese curve shows the observation date separately from its check
time. Its timing note uses the [Ministry of Finance schedule](https://www.mof.go.jp/faq/jgbs/04hf.htm)
and the [Bank of Japan closures](https://www.boj.or.jp/en/about/outline/holi.htm)
for 2026 and 2027. The usual 09:30 Tokyo update is approximate. It cannot
confirm a publication, advance the observation date or extend eligibility.
The routine collector can report whether the latest validated date in
the current file has a two-year quote. An unvalidated later date suppresses
that diagnostic. No additional requests are made for this comparison.

USD and JPY use three points from the same US Treasury or Japanese Ministry
of Finance observation. EUR represents German Federal securities only.
[Source: Deutsche Bundesbank](https://www.bundesbank.de/en/statistics/overview-of-the-statistical-series/-/3-yields-of-current-federal-securities-914558).
The German 2Y Federal Treasury note, 5Y Federal note and 10Y Federal bond
are the current issues in BBSSY (A610 WT0202, A620 WT0505 and A630 WT1010).
They can roll to new issues. Remaining maturities vary. Instrument changes
are not identified in these files. All spreads are our calculations.

The existing collector checks the 5Y and 10Y series at most once per Berlin
trading date from 14:15 after a verified same-day German 2Y observation.
A persistent reservation precedes both keyless requests. The display requires
the same observation date across all three German series. The seed contains
the 15 December 2026 quotes verified after midnight. Missing supplemental
quotes leave the original monetary score unchanged.

### CFTC schedule transition

The [CFTC release calendar](https://www.cftc.gov/MarketReports/CommitmentsofTraders/ReleaseSchedule/index.htm)
observed on 16 December 2026 lists Wednesday and Friday releases at 15:30
New York time, with Monday and Wednesday positions respectively. The calendar
is tentative. We require the current file to agree with the exact reference day,
a fresh receipt and a subsequent explicit calendar entry. Delayed releases
without a verified reference day remain unavailable. A missing or changed
calendar requires review. The previous calendar is retained for reading older
snapshots only after the schedule changes.

Up to 156 distinct observations are retained per market. After the change
each rank uses only post-transition observations from the same weekday,
with at least five such observations. Weekly changes require exactly seven
days between comparable positions. Positioning remains outside CORE.

The all-market [weekly file](https://www.cftc.gov/dea/newcot/deafut.txt)
also includes non-FX contracts with letter-prefixed identifiers. A check
against the [CFTC Legacy Futures Only dataset](https://publicreporting.cftc.gov/api/views/6dca-aqww.json)
on 2 January 2027 confirmed three such contracts for 21 December 2026
and four for 28 December. The weekly reader excludes only those specific
letter-prefixed codes when their market names, report dates and column
counts agree. An unknown prefix or conflicting label blocks the file.
The seven FX market codes are unchanged. Metadata from the comparison
dataset never supplies positions or replaces a missing weekly report.

On 2 January 2027 the [CFTC 2026 Legacy Futures Only annual archive](https://www.cftc.gov/files/dea/history/deacot2026.zip)
supplied the seven missing noncommercial long and short position pairs for
21 December. The archive was received at 14:27 UTC. All 364 overlapping
observations for the seven markets in 2026 matched the existing history.
An independent file from the CFTC reporting database agreed on all 224
overlapping pairs, including the seven restored rows. The reporting database
was used only to check the archive. The latest weekly report, its timestamps
and its checksum remain unchanged. The rolling limit of 156 observations
per contract still applies. These restored comparisons became available
here on 2 January and must not be used as if observed earlier.

### Expiry and missing observations

The Swiss labour series is the quarterly, seasonally adjusted ILO rate
published by the Swiss Federal Statistical Office. The collector uses the
[official catalogue](https://opendata.swiss/) to identify the release and
checks the series, reporting period and value in the official data file.
One catalogue request has a 20-second connect timeout and a 30-second
read timeout. Each individual read can wait that long. The data file keeps
its 20-second timeout. A catalogue failure never resets the most recent
successful check or the one-hour freshness limit. The dashboard identifies
a catalogue timeout only when the collection record agrees with the
corresponding status report.

A central bank rate can be available even when a two-year bond yield
is missing. In the source table, raw indicators and policy table, CSV
delivery checks the original deadlines of the displayed rates as well
as the identity of the snapshot. An earlier source deadline takes
precedence over the hourly check. A transfer that crosses the deadline
is blocked. Refreshing the view shows which rates remain available.
There is no on-demand provider request during a download.

The historical comparison and forward-status views select the two
requested currencies after validating the archive. They keep the requested
direction for pair outcomes and retain the archive-wide exclusion counts.
An archived shortfall remains attached to its original observation date.
Current readings cannot fill gaps in historical scores.

### Downloads during a refresh

A live CSV request belongs to one control in one rendering of the page.
A repeated redraw of that same control cannot start a second download or
extend the time available. A new rendering invalidates the pending request.
The live view reserves the last 1.5 seconds of its 30-second recheck window
for the refresh. A new request inside that margin needs a fresh click after
the view updates. Existing checks on source deadlines, contents and the
browser clock still apply. The collector schedule is unchanged.

### Canadian industrial prices and official calendars

Statistics Canada publishes the monthly [Industrial product price index by
major product group](https://doi.org/10.25318/1810026501-eng). This research
panel covers the total IPPI and the IPPI excluding energy and petroleum
products. Both series are unadjusted, with January 2020 equal to 100. Their
score weight is zero. The exclusion series is not an official core PPI.
The [Statistics Canada Open Licence](https://www.statcan.gc.ca/en/terms-conditions/open-licence)
covers these data. The file credits the source for reproduced levels.
The panel and CSV credit Statistics Canada for the derived changes.

The [17 December 2026 table](https://www150.statcan.gc.ca/n1/daily-quotidien/261217/t001b-eng.htm)
identifies November as preliminary and October as revised. A manual check
on 2 January 2027 matched the six levels and four published changes. This
initial issue has a fixed digest and no automated reservation. Its receipt
and verification dates are separate from the publication date. They must
not be backdated for historical analysis.

Later editions use the existing producer-price job. A successful current
Statistics Canada check and no active host pause are required. The job
reserves one attempt per issue at least 15 minutes after the scheduled
08:30 Toronto release. It publishes the reservation before any request.
It uses the [Web Data Service](https://www.statcan.gc.ca/en/developers/wds/user-guide)
to check series definitions and 14 monthly points per series. All 28
observations and their revision markers must match the [full table download](https://www150.statcan.gc.ca/n1/tbl/csv/18100265-eng.zip).
The job retains only the current, prior-month and prior-year levels from
the same edition. Percentage changes use exact tenths and round half away
from zero to one decimal place.

The 15-minute attempt limit includes transfer, parsing and file checks.
A failed attempt leaves the previous file intact. The prior edition stops
being displayed and exported at the next release, including when a new
attempt fails. The [official release calendar, page 2](https://www150.statcan.gc.ca/n1/release-diffusion/2027-eng.pdf#page=2)
also sets the deadlines for CPI, the Labour Force Survey and quarterly GDP
by income and expenditure. Monthly GDP by industry is a different series.
The dashboard makes no extrapolation beyond confirmed dates.

### German federal securities

Both additional German yields require a matching local daily reservation.
The check must finish before the 15-minute limit. A new reservation or a
file change during delivery invalidates the dependent maturities and
spreads. The two-year factor retains its own source and expiry checks.

### Swiss labour catalogue

The [Swiss open data handbook](https://handbook.opendata.swiss/de/content/nutzen/api-nutzen.html)
specifies the [direct CKAN API](https://ckan.opendata.swiss/api/3/action/package_search).
The public portal remains the dataset source. Its API and the direct
service share a single provider counter and pause in the collector. No
request to the portal precedes the API request. Redirects are rejected on
both the catalogue and the official CSV. A matched redirect has its own
explanation and cannot authorize a prior or a replacement observation.
A public check on 2 January 2027 matched the latest quarterly ILO
publication, the publisher, the series definition and the OPEN-BY licence.
The asset is rediscovered on each scheduled check.

### Euro area domestic industrial producer prices

The [Eurostat dataset STS_INPPD_M](https://doi.org/10.2908/STS_INPPD_M)
covers domestic industrial producer prices. For EA21 the dashboard shows
total industry (B through D and E36) and industry excluding energy
(B_C_X_MIG_NRG). The figures exclude imports and have no seasonal or calendar
adjustment. The index base is 2021 = 100. Both rates come directly from
Eurostat. The energy exclusion has its own label. Neither row changes CORE.

The [October release](https://ec.europa.eu/eurostat/en/web/products-euro-indicators/w/4-03122026-ap)
and two API responses were checked on 2 January 2027. All 36 cells covering
six months matched the release. Ten of the 30 cells that overlap with the
[September release](https://ec.europa.eu/eurostat/en/web/products-euro-indicators/w/4-05112026-ap)
changed between releases. An empty later month in the API is never a new
observation. The [reuse notice](https://ec.europa.eu/eurostat/help/copyright-notice)
permits these Eurostat data with attribution. Both the table and the CSV
identify the dataset, retrieval date, selection and responsibility for
the presentation. Only six licensed figures and their evidence are stored.

The initial check has its own fixed digest and no automated reservation.
The following issue time comes from the previous release and the
[11 a.m. Luxembourg schedule](https://ec.europa.eu/eurostat/cache/metadata/en/sts_esms.htm).
The existing PPI job waits at least 15 minutes. A successful current host
check and a published reservation permit at most two GETs, first the
release, then a targeted API request. The monthly reservation is separate
from the daily euro yield curve. Neither an unverified calendar nor a failed
transfer extends the old issue. After a failed attempt, the next publication
must be established independently before the sequence can resume.

### Swiss policy rate

The [SNB current rates page](https://www.snb.ch/en/srv/current_interest_exchange_rates)
provides the policy rate and the day from which it applies. The latest
[monetary policy decision](https://www.snb.ch/en/the-snb/mandates-goals/monetary-policy/decisions)
must independently confirm the rate. The former address returned HTTP 301 on
2 January 2027. The collector requests the replacement directly and still
refuses redirects. A verified zero is a value. A missing two-year yield
continues to block the combined Swiss monetary score.
