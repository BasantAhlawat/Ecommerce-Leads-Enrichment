# Lead Enrichment Engine — e-commerce website audit

Self-hosted Python app that takes an Excel/CSV with a **Website** column and fills the output columns you
enable in `config/fields.yaml`, using **only free tools and public information**. The headline column is
**Reasons of Outreach**: a priority-ranked audit of each store (conversion friction, trust, performance,
transparency, product pages, engagement/chatbot, UI, SEO, retention). Optional columns: Country/State,
Category/Business Type, Visitors, Avg. Ticket Cost, Revenue, Est Revenue, decision makers, support mails,
social handles.

> This tool only discovers and scores public data. It never sends email.

## Quick start (audit only, the default)

```powershell
cd "D:\temp\projects\Personal Projects\LeadEnrichmentEngine"
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
python -m playwright install chromium          # browser tier (performance / UI / click checks)
copy .env.example .env
python -m app.cli run Sample_Leads.xlsx        # -> Sample_Leads_output.xlsx next to the input
```

Input: any `.xlsx`/`.csv` with a `Website` (or `URL`/`Domain`/`Store`) column; other columns are copied
through. Output: the same rows, in input order, with the enabled columns filled. Columns whose header
already exists in the input (e.g. `Reasons of Outreach`) are filled in place; missing ones are appended.
The workbook is **re-saved after every finished website**, so you can watch it fill (if it is open in
Excel the save is retried later; nothing is lost because every stage is checkpointed in SQLite).
A second sheet, *Audit Details*, lists every finding with the page it was observed on.

```powershell
python -m app.cli run leads.xlsx --limit 10 --concurrency 2   # corporate-proxy test run
python -m app.cli run leads.xlsx --concurrency 4              # laptop batch run
python -m app.cli resume 3                                    # continue after a crash / Ctrl+C
python -m app.cli export 3 --out leads_output.xlsx            # re-create the filled sheet from the DB
python -m app.cli jobs
```

### Configuration

| File | Purpose |
|---|---|
| `config/fields.yaml` | one block per output column: `enabled`, header `label`, options. Only the stages needed by enabled fields run (audit-only = no web search, no people/email discovery). |
| `config/audit.yaml` | every audit check on/off, thresholds (LCP, CLS, return window, image size...), vendor fingerprints (review apps, chat vendors, subscriptions, payment methods...), browser tier settings, output budget. |
| `config/categories.yaml` | Industry Category keyword taxonomy. Business Type rules are in `config/fields.yaml`. |
| `config/domains/` | Domain knowledge base: `points.yaml` (every important point and the audit checks that prove it) and one `<category>.yaml` per domain listing the required / recommended points for each Business Type. |
| `.env` | concurrency, proxy for the test run, optional PageSpeed key. See `.env.example`. |

### How a website is audited

```
Website -> platform detect (Shopify/Woo/BigCommerce/...) -> catalog JSON (/products.json, Woo Store API, /meta.json)
  -> static sample: home, 1 collection, 1-3 products, cart, contact, about, FAQ, shipping, returns, privacy, terms, robots, sitemap
  -> image analysis (resolution, sharpness, stock/AI hints) + broken-link sample
  -> Playwright (Chromium): mobile @4G + desktop web vitals (TTFB/FCP/LCP/CLS/TBT), image & font loading,
     click timings (nav -> product -> add to cart -> cart), tap targets, text size, overflow, button consistency,
     contrast (axe-core), console errors, screenshots
  -> 9 audit categories + business essentials (appointment booking, emergency contact, team profiles, insurance,
     patient portal, prescription upload, privacy, location/hours, services, quote request, certifications, documentation, wholesale terms)
  -> Business Type profile (config/domains) decides which points matter -> "Important Points of Business" (each point:
     present / missing / not checked) and "Reasons of Outreach" (only the MISSING points, required first)
```

Per website: ~20–30 s static + ~40–70 s browser ≈ **1–2 min**, run in parallel (`--concurrency`).
Static-only (`browser.enabled: false` in `config/audit.yaml`) ≈ 30 s.

What is **not** automatable for free and therefore reported only as hints: a definitive "AI-generated image"
verdict (only embedded metadata is checked), whether review/video *content* is genuine (only the platform,
verified-buyer marks and rating distribution are checked), chatbot answer quality (opt-in probe with
adapters for a few vendors), and subjective visual taste (opt-in local vision model via Ollama).

### Opt-in extras (all free)

* **Chatbot probe** – `browser.chatbot_probe: true` opens the widget and asks a returns question (Tidio,
  Gorgias, Intercom, Zendesk, Shopify Inbox, Crisp, Tawk adapters).
* **Visual rating** – `browser.vision_llm.enabled: true` with a local [Ollama](https://ollama.com) vision
  model (`ollama pull qwen2.5vl:7b`) rates the screenshots 1–10.
* **Firmographics** – enable `visitors` / `revenue` / `est_revenue` in `fields.yaml`; they use the free
  search engines (DuckDuckGo/Bing or self-hosted SearXNG). Multiple configurable searches look for
  reported financial results and estimated revenue separately. Reported figures take priority, then
  searched estimates, then `visitors × conversion_rate × avg ticket`. Figures retain source labels,
  years and periods where stated; an unspecified period is not assumed to be annual. Search snippets
  are public evidence, not independently verified accounts. Expect partial coverage for small stores.
* **Decision makers / support mails** – enable the fields; this turns on the original crawler + people/email
  discovery pipeline described below.

### Business Type, important points and the domain knowledge base

Three independent output fields are configured in `config/fields.yaml`, all disabled by default:
**Category** (`category`) is the industry/domain, **Subcategory** (`sub_category`) is its product niche,
and **Business Type** (`business_type`) is the operating model. For example, a row could contain
Health & Wellness / Sports Nutrition / Manufacturer. Enable each field separately when it should be filled.
Disabling these output fields does not turn off classification needed by niche/type filters or outreach audits.
Business models include Hospital, Clinic, Pharmacy, Diagnostic Lab, Manufacturer, Distributor, Wholesaler,
Marketplace, Service Provider, or Product E-commerce. It uses sampled home/about/contact text, structured data,
and catalog plus shopping controls. Multiple clear types can appear together; unclear types remain
blank. These are heuristic classifications, not business-registration verification. Keyword rules
are configurable under `fields.business_type.types` in `config/fields.yaml` for the legacy keyword mode.

Ollama classification is configured separately under `classification` in `config/audit.yaml`:

```yaml
classification:
  enabled: true
  url: "http://localhost:11434"
  model: "gemma4:31b-cloud"
  allow_cloud: true
  timeout_s: 120
  concurrency: 1
  max_text_chars: 9000
  min_confidence: 0.75
```

Verify the exact configured tag with `ollama list` and `ollama show gemma4:31b-cloud`; a listed tag alone
does not guarantee the model can be used. Cloud inference requires Ollama sign-in and is subject to
the provider's usage limits. With `allow_cloud: true`, Ollama forwards the supplied website excerpts
and classification prompt to its cloud service; a localhost URL does not make cloud inference local.
Use only data you are permitted to send externally. To keep inference local, select an installed local
model such as `gemma4:26b` and set `allow_cloud: false` (the default when omitted). No models are
automatically downloaded. The classifier sends bounded home/About/contact text to loopback Ollama,
removes marked testimonials, and distinguishes the company
from its customers and course topics. It returns structured industry/business-type results with
supporting page quotes, model name, and self-reported confidence, saved in the snapshot checkpoint.
Confidence is not an accuracy guarantee; quotes are checked against supplied text, not independently
validated business registrations. Low-confidence, invalid, timed-out or unavailable results remain
unknown and outreach is marked not assessed; there is no silent keyword fallback. Set `enabled: false`
to explicitly restore keyword classification. This AI integration is for classification only, not
full email generation or visual rating. It does not reclassify previously completed jobs.

The enabled **personalized line** column generates a short, website-specific opening line, not a pitch or full email.
It shares one cached AI result with the existing **Personalized Opener** column, without an extra generation request.
Generation runs after contact discovery and can use a decision-maker's name/role when supported by bounded public
evidence from that website. If no supported recipient is available, the line is personalized to the company only.
The drafting system prompt is editable in `config/personalized_line.txt` and uses the supplied Basant/BrivoDigital
instructions. Drafting returns only the sentence; a separate AI validation request checks quotes and writing rules
without rewriting it. Successful results are cached for both columns. Model abstention is saved as exactly
`NO_VALID_PERSONALIZATION`; model access/network errors remain blank and are logged separately.
It uses the same Ollama model/connection settings as classification by default (including cloud opt-in),
with separate controls under `opener` in `config/audit.yaml`:

```yaml
opener:
  enabled: true
  max_chars: 320
  min_confidence: 0.75
  sender_disclosure: ""
```

The AI chooses a specific observation/simple compliment, gentle curiosity gap, pattern interrupt or
tentative cold reading grounded in sampled home/About/contact content. It does not fetch social posts
for this field or claim to have read material that was not supplied. Ingroup identity and voluntary
disclosure require an actual sender detail in `sender_disclosure`; do not put invented experiences or
confidential information there. Approved disclosure must appear verbatim in the generated line.
Openers are limited to one or two sentences and the configured character budget, checked against source
quotes, and saved in the snapshot checkpoint. Supporting quotes and URLs appear in **Audit Details**.
Review the wording before sending: matching quotes validate the evidence, not every inference or compliment.
Unavailable, low-confidence or ungrounded results leave the opener blank; the failure appears in logs
and Audit Details. Disable `fields.personalized_line.enabled` in `config/fields.yaml` to remove the new column;
disable both it and `fields.personalized_opener.enabled` to skip opener generation entirely.
Completed workbooks are not automatically regenerated.

Every Business Type has a list of **important points** it should have, stored in `config/domains/`:

```
config/domains/points.yaml            # point -> label + audit checks that prove it (e.g. appointment_booking -> business.no_appointment_booking)
config/domains/health_wellness.yaml   # Category "Health & Wellness": Hospital / Clinic / Pharmacy / ... -> required + recommended points
config/domains/default.yaml           # used for any Category without its own file (generic e-commerce / B2B types)
```

For each website the engine picks the domain file from its Category (file name = category slug), merges the
points of every matched Business Type (required wins over recommended) and evaluates each point from the audit
findings. A hospital is therefore checked for appointment booking, emergency contact, doctor profiles, insurance
information and a chatbot - not for add-to-cart buttons or return policies.

* **Important Points of Business** column: every point with `present` / `missing` / `not checked` (check disabled,
  or browser tier off for speed/UI points) and `(required)` markers.
* **Reasons of Outreach** column: *only* the missing points, required first, each with the concrete finding
  ("no online appointment booking / scheduling (patients must call)") - the personalised pain points for the mail.
  The *Audit Details* sheet still lists every raw finding.
* **New Business Types** found on a website but not yet in the domain file are appended to the end of that file
  (created from `default.yaml` when the Category has no file yet) with `needs_review: true` and the domain's
  `default_points`; the job log says so. Review and edit the list - the file is plain YAML with the hand-written
  part untouched. Keep `business_types:` as the last top-level key so the append stays valid.

**Social Media Handles** now contains actual profile URLs, not just platform names. Website links and
structured data are preferred. With `search_missing: true`, missing configured platforms are searched
using the company name and website domain; candidates must reference both in their result text.
Social profile pages are not fetched. The fallback can miss profiles whose snippets omit the domain,
and each missing platform adds a throttled search. Set `search_missing: false` for website-only discovery.

New input workbooks using the old Sub Category header have that output column renamed Business Type.
Previously completed job checkpoints and output files are not automatically recomputed; start a new
job to apply the updated discovery behavior.

---

## Legacy pipeline (people & email discovery)

The original Google-Maps-lead pipeline is still available when `decision_makers` / `support_mails` are
enabled: official website, decision-maker, title, public emails, candidate emails, MX/SMTP checks, social
profiles, evidence URLs, confidence scores and a lead-quality score.

```
Excel/CSV -> Input Processor -> Normalizer/De-dup -> Website Discovery -> Website Crawler
  -> Person Discovery -> Email Discovery -> Candidate Generation -> DNS/MX -> (optional) SMTP
  -> Confidence Scoring -> Lead Scoring -> Excel/CSV Export
```

Each business moves through `pending -> discovering_website -> sampling -> auditing -> crawling ->
finding_person -> finding_email -> firmographics -> verifying -> completed | failed`. Every stage result is
saved to the database, so a crash at business #732 resumes at #732 and completed stages are not repeated.

## Windows setup notes

Requires Python 3.12+.

If PowerShell blocks `Activate.ps1`, either run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`
or call `.\.venv\Scripts\python` directly.

**Corporate networks:** `LEE_USE_SYSTEM_CA=true` (default) makes HTTPS trust the Windows certificate store,
which is required behind SSL-inspecting proxies. Chromium picks up the system proxy automatically; set
`LEE_BROWSER_PROXY` / `LEE_BROWSER_IGNORE_HTTPS_ERRORS=true` only if the browser tier fails there. If MX
lookups return `error`, set `LEE_DNS_NAMESERVERS=1.1.1.1,8.8.8.8` (or your router) in `.env`.

### Legacy command line

```powershell
python -m app.cli export 3 --out enriched_leads.csv --legacy             # multi-sheet legacy workbook / flat CSV
python -m app.cli rescore 3 --out enriched_leads.xlsx                   # re-apply latest cleaning/scoring rules, no web requests
python -m app.cli serve                                                  # web dashboard on http://127.0.0.1:8000
```

### Docker

```powershell
docker compose up --build                    # app on http://127.0.0.1:8000
docker compose --profile search up --build   # + self-hosted SearXNG (set LEE_SEARXNG_URL=http://searxng:8080)
```

## Dashboard

1. **Upload & Progress**: upload a file ("Businesses imported: N"), start or pause the job, retry failed rows,
   view live counters and the log.
2. **Leads**: table with filters (email status, lead score >, website score <, decision maker found, status,
   name), plus an **Evidence** button that shows the full evidence JSON for each row.
3. **Download**: Excel or CSV.

## Input

Column names are matched automatically (e.g. `business_name`/`name`/`title`, `website`/`site`,
`phone`/`phone_number`, `review_count`/`reviews`, `maps_url`/`url`). **All original columns are kept** in the
output. Duplicates (same normalized name + same phone, domain or address) are skipped.

## Excel download

| Sheet | Contents |
|---|---|
| **Leads** | One row per business, best prospects first: business info, lead score + reasons, website + score, decision maker, best email (green = published, yellow = guessed, red = invalid), other emails, social links. Start here. |
| **Emails** | Every email found or guessed, whose it is, how it was found, status, confidence, and the page it came from. |
| **People** | Every person found, title, confidence, evidence and source page. |
| **All Data** | Your original columns (blue headers; empty `Unnamed:` columns removed) + all enrichment columns (green headers). Very long cells are shortened, but the CSV keeps the full text. |
| **Evidence** | Source of every website, person, title and email. |
| **Read Me** | Summary counts and an explanation of colors, statuses and scores. |

The CSV download is one flat table with every column (for importing into other tools).

## Output columns (appended)

| Column | Meaning |
|---|---|
| `official_website`, `domain`, `website_discovery_method`, `website_confidence` | `input` = from your file, `search` = discovered |
| `decision_maker_name`, `decision_maker_title`, `decision_maker_source`, `person_confidence` | best-ranked person, plus the URL where they were found |
| `email`, `email_person`, `email_source`, `email_status`, `email_confidence`, `email_pattern` | the single best address and whose it is |
| `email_candidates` | generated addresses for the decision maker with pattern + status (never auto-verified) |
| `all_public_emails` | every address literally published on the site / public search snippets |
| `decision_maker_linkedin`, `linkedin_url`, `facebook_url`, `instagram_url`, `x_url`, `youtube_url` | public profiles (website links preferred) |
| `website_quality_score`, `website_issues` | 0-100, higher = better website |
| `lead_quality_score`, `lead_quality_reasons` | 0-100, higher = better prospect for website outreach |
| `source_urls`, `evidence_json` | evidence for every field |
| `enrichment_status`, `enrichment_error`, `enriched_at` | |

### Email status values

| Status | Meaning |
|---|---|
| `domain_can_receive_email` | domain has MX records. Says **nothing** about the specific mailbox |
| `invalid_domain` | no MX record / domain does not exist |
| `valid` | SMTP server accepted the address **and** rejected a random address. Still not 100% certain |
| `accept_all` | server accepts any address; mailbox can't be confirmed |
| `invalid` | server explicitly said the mailbox does not exist |
| `unknown` / `temporary_failure` / `blocked` | server didn't allow a conclusion |

A published email is never labelled `valid` just because it was found on a page. Generated addresses always
keep `email_source = generated_from_pattern` (pattern observed on the domain) or `generated_guess`.

### Scores

Three independent values, all configurable in [config/scoring.yaml](config/scoring.yaml):
`person_confidence`, `email_confidence` (0.00-1.00 ranking signals, not probabilities) and
`lead_quality_score` (0-100). Decision-maker priorities per category (dental, hotel, real estate, restaurant,
store, salon, legal, medical) are in [config/roles.yaml](config/roles.yaml).

## SMTP verification (optional, off by default)

`LEE_SMTP_VERIFY_ENABLED=true` turns it on. It opens one SMTP session per domain, sends `EHLO`,
`MAIL FROM`, `RCPT TO` for a random address (accept-all detection) and a few candidates, then `RSET`/`QUIT`.
It never sends `DATA`. Results are cached in the database so servers are not probed again. Limits: 1
concurrent session, 10 s between connections to the same host, ≤ 6 probes per domain, retries with
exponential backoff.

Outbound port 25 is blocked by most ISPs, corporate networks and cloud providers. The app detects this
(after three connection failures) and stops probing; statuses stay `unknown`. Set `LEE_SMTP_HELO_HOST` and
`LEE_SMTP_MAIL_FROM` to a real domain you control, or servers will reject the session.

## Email verification (tab 4)

Runs the same checks commercial verifiers (ZeroBounce, NeverBounce, Reacher) use, on every published email and
(optionally) the top 3 guessed addresses for each decision maker:

1. **Syntax** and **typo** check (gmial.com, hotmial.com ...)
2. **Disposable** domains ([config/disposable_domains.txt](config/disposable_domains.txt), extendable)
3. **Role mailbox** (info@, sales@) and **free provider** flags, plus a penalty when the address is on another
   domain than the business website (e.g. the web developer's gmail in a site footer)
4. **MX** records (the domain must accept mail) and **SPF/DMARC** presence
5. **SMTP mailbox check**: `RCPT TO` the address, plus a random address to detect **catch-all** servers.
   No email is sent; one session per domain, at most 10 recipients per session, 10 s spacing per mail server
6. Optional: a self-hosted **Reacher** backend (`LEE_REACHER_URL`) or **ZeroBounce** (`LEE_ZEROBOUNCE_API_KEY`)
   for addresses SMTP couldn't settle

Each address gets a 0-100 score and a recommendation: **Send** (75+), **Send with caution** (50-74), or
**Do not send**. The *Verified list* download contains **Ready to Send** (one best address per business),
**All Checked Emails**, **Removed** (bad addresses and why), and **Read Me**.
CLI: `python -m app.cli verify <job_id> --out verified.xlsx [--level send] [--no-guesses] [--no-smtp]`.

**Mailbox checks need outbound port 25 and an IP that isn't on a spam blocklist.** Corporate networks, home
ISPs and most clouds fail one of these. The app detects both and continues with the other checks. For real
mailbox checks, run the app (or Reacher) on a VPS that allows port 25, and set `LEE_SMTP_HELO_HOST` /
`LEE_SMTP_MAIL_FROM` to a domain you own.

## Search providers

Website/person discovery uses public search results. These are tried in order, falling back to the next
engine when one is blocked or rate-limited. CAPTCHAs are never bypassed; a blocked engine cools down for
15 minutes.

- `duckduckgo` (HTML endpoint) and `bing` (HTML): need no setup. These endpoints are meant for people,
  so their terms may not allow automated use. Keep `LEE_SEARCH_MIN_INTERVAL` conservative (≥ 5 s), or
- `searxng`: your own SearXNG instance (`docker compose --profile search up`); set `LEE_SEARXNG_URL`.

LinkedIn is only read from search-result titles/snippets (`site:linkedin.com/in "Business"`). LinkedIn,
Facebook and Instagram pages are never fetched.

## Adding providers (including paid ones later)

All sources implement `EnrichmentProvider` ([app/providers/base.py](app/providers/base.py)):

```python
class EnrichmentProvider:
    async def find_person(self, business): ...
    async def find_email(self, person, business): ...
    async def verify_emails(self, emails, business): ...
```

Built in: `WebsiteProvider`, `SearchProvider`, `LinkedInDiscoveryProvider`, `EmailPatternProvider`,
`DNSProvider`, `SMTPProvider` ([app/providers/public.py](app/providers/public.py)). An example paid plugin,
`HunterProvider`, is in [app/providers/optional.py](app/providers/optional.py). It only loads when
`LEE_OPTIONAL_PROVIDERS=hunter` **and** `LEE_HUNTER_API_KEY` are set. Add Apollo/Prospeo the same way.

## Politeness and limits

- robots.txt is respected (`LEE_RESPECT_ROBOTS=true`); sites returning 401/403/429 are not crawled and get
  `website_issues = not assessed`.
- The crawler fetches ≤ 20 pages per domain, depth ≤ 2, with a 12 s timeout. About/team/contact/staff pages
  are crawled first, and PDFs are read when they look like team or contact documents.
- Concurrency: 5 businesses, 5 crawled domains, 1 search at a time, 1 SMTP session. There are at least
  1 s between requests to the same host.
- `LEE_USE_PLAYWRIGHT=true` renders JavaScript-only homepages (`pip install playwright` and
  `playwright install chromium`).

## Legal / ethical use

Only publicly available business information is collected. Nothing logs in, bypasses CAPTCHAs, paywalls or
private profiles, or touches hidden Google Business Profile owner data. You're responsible for following
website terms and the privacy and anti-spam laws that apply to you (e.g. CASL in Canada, CAN-SPAM, GDPR)
when you use the results.

## Project layout

```
app/
  api.py               FastAPI backend + job manager
  cli.py               command line
  config.py            settings (env vars, prefix LEE_)
  db.py                SQLAlchemy models + repository (SQLite; PostgreSQL via LEE_DATABASE_URL)
  net.py               polite async HTTP client (per-host throttle, robots.txt, size limits)
  search.py            DuckDuckGo / Bing / SearXNG with fallback + cooldown
  verification.py      DNS/MX and conservative SMTP verification
  pipeline/            input_processor, normalizer, website_discovery, crawler, extractors,
                       roles, person_discovery, email_patterns, email_discovery, scoring,
                       exporter, orchestrator
  providers/           base interface, free providers, optional paid plugins
  static/              dashboard (HTML/JS/CSS)
config/                roles.yaml, scoring.yaml, fields.yaml, audit.yaml, categories.yaml, domains/ (knowledge base)
tests/                 unit + end-to-end tests (no network needed)
```
