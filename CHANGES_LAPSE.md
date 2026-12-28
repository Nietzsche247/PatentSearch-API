# Lapse changes to PatentSearch-API (branch `sqlite-backend`)

Goal: serve the PatentSearch v1 API (paused by USPTO on 2026-03-20) from SQLite instead of
Elasticsearch, keeping upstream endpoint configs, serializers, URL routes, query grammar, validation
and error strings unchanged. Upstream base: `e998bf2`.

## Design

The seam is `PVAPIView.get_elastic_response`, which calls `search()` and `count()` on a searcher and
reads `hits.hits[]._source` and `count`. The upstream `QueryParser` is left untouched and still emits
Elasticsearch DSL. The new backend translates that DSL (the small subset the parser can produce:
`match`, `match_phrase`, `terms`, `range`, `prefix`, `wildcard`, `bool`, `nested`) into SQL and
returns ES-shaped responses. Keeping the parser unchanged means the grammar, field validation and
every 400 message are byte-identical by construction. Value errors that ES would raise (bad dates,
bad numbers, sort on text fields, malformed `match` objects) are raised as `elasticsearch.ApiError`
objects with the same `root_cause` types, so the unchanged `API/exceptions.py` maps them to the same
status codes and `X-Status-Reason` headers.

Select the backend with the Django setting `LAPSE_BACKEND` (`sqlite` or `elasticsearch`, default
`elasticsearch`, so upstream settings modules behave exactly as before).

## Files touched

| File | Change | Why |
|---|---|---|
| `API/search.py` | added `get_searcher()` (10 lines) | backend switch; ES class unchanged |
| `API/PVAPIViews.py` | import `get_searcher`; one call site uses it | the only coupling point to ES |
| `API/UsageLogging.py` | `USAGE_LOG_BACKEND` = redis (default) / sqlite / none | run without Redis |
| `API/search_sqlite.py` | new | ES DSL to SQL translator, SQLite executor, `_source` filtering, keyset `search_after` |
| `pvapi/settings/lapse_local.py` | new | SQLite Django DB, SQLite search backend, no MySQL/Redis/ES/OAuth, console logging, the 501 header middleware |
| `API/lapse_errors.py` | new | `LapseNotImplemented` (the documented 501) and the middleware that puts its headers on the response |
| `requirements/lapse.txt` | new | `base.txt` minus `mysqlclient` (needs libmysqlclient-dev to build; unused with SQLite) |
| `lapse_tools/build_sample.py` | new | builds the sample database from PatentsView bulk TSVs |
| `lapse_tools/create_test_key.py` | new | creates a local API key (written outside the repo) |
| `lapse_tools/compat/` | new | contract runner and contract scripts (copies of `C:\LapseAPI\compat`) |
| `.gitignore` | appended | never commit databases, bulk files or keys |
| `CHANGES_LAPSE.md` | new | this file |

No endpoint config, serializer, URL route, parser, exception handler, permission or throttle file was changed.

## Database layout (read by `API/search_sqlite.py`)

* `<index>`: one row per ES document (`patents`, `inventors`, `assignees`, `locations`, `us_patent_citations`), columns named exactly like the API/ES fields.
* `<index>__<nested path>`: one row per nested object, `_pid` = parent key, `_ord` = source order (for example `patents__inventors`, `patents__cpc_current`, `inventors__inventor_years`).
* `fts_<table>`: FTS5 (`unicode61 remove_diacritics 0 tokenchars '_'`) over every ES `text` field of that table, including nested text fields.
* `_lapse_fields`: ES type and `.keyword` availability per field, copied from es-data-load schemas.
* `_lapse_indices`: index name, table and key field.

Adding an endpoint is a data task: create its tables with the same naming and add rows to
`_lapse_indices` / `_lapse_fields`; no code change is needed.

## Semantics

* `match` on `.keyword` or `keyword` fields: exact, case-sensitive equality. `.keyword` sub-fields honor `ignore_above: 256`.
* `match` on `text` fields (implicit `_eq`, `_text_any`, `_text_all`): FTS5 token match, OR or AND.
* `match_phrase` (`_text_phrase`): FTS5 phrase.
* `terms` (list values): any-of; on `text` fields only a single lowercase token can match (ES does not analyze `terms`).
* `range`, `prefix` and `wildcard` (with `case_insensitive`), `bool` filter/must/should/must_not. On analyzed `text` fields (no `.keyword` in play) these work on the tokens like ES: `prefix` is an FTS5 prefix query, `wildcard` matches any token against the pattern, `range` is a term range over the tokens (bounds compared raw, tokens lowercase). On numeric, date and boolean fields `prefix` and `wildcard` raise the ES `query_shard_exception` ("Can only use prefix queries on keyword, text and wildcard fields - not on [f] which is of type [t]"), which the upstream handler reports as 500 ERR_ES.
* Value parsing follows the ES field types: a partial date spans its unit (`2010` is the whole year, `2010-06` the month; range bounds round down for `gte`/`lt` and up for `gt`/`lte` like ES date math); a fractional value on a `long`/`integer` field is a match-none term, is skipped by `terms`, and rounds a range bound inward (ES `NumberType.LONG`), never a 400; bad dates, numbers and booleans raise the same root-cause types ES does (gate 2.2 matrix in the patentref repo, `tests/compat/operator_matrix.md`).
* `nested`: `parent_key IN (SELECT _pid FROM child WHERE ...)` per criterion, so two criteria on one group match independent children, like ES.
* Unmapped fields in a query match nothing (ES behavior); unmapped sort fields and sorts on `text` fields raise the ES errors.
* Sort: missing values last for asc and desc, final tiebreak on rowid. `search_after` is expanded to `(a > x) OR (a = x AND b > y) ...` with per-direction operators and the missing-last rule.
* `total_hits`: exact `COUNT(*)` with the same WHERE clause.
* Nested groups in responses: one query per requested group for the whole page, attached as lists; groups with no children are omitted, as in ES `_source`.

## Deferred endpoints (the documented 501)

A view whose index is not in `_lapse_indices` answers:

```
HTTP 501
X-Status-Reason: Endpoint not implemented: the '<index>' data set is not in this snapshot[; <note>]
X-Status-Reason-Code: ERR_NOT_IMPLEMENTED
{"error":true}
```

The note for `publications` (and the other pre-grant views) is `pre-grant publications are deferred to a later build`;
the four classification lookups the build lacks name where each patent carries the same facts (2026-10-11 below). Views whose
tables arrive with later data loads answer the same 501 without a note until their tables exist (the four
granted text endpoints do so whenever no long-text file is attached, see 2026-10-08 below); the upstream prototype answered a 500 `ERR_ES` here. The body is the upstream
error body so clients that branch on `error: true` keep working; the status and the code header are the only
new values. Nothing in the upstream exception handler changed: `LapseNotImplemented` is a DRF `APIException`
that the handler's final branch passes to DRF, and `LapseErrorHeadersMiddleware` (registered only by
`lapse_local`) adds the two headers to that response.

## Known differences from Elasticsearch

* Tokenization: FTS5 `unicode61` versus the ES `standard` analyzer. Apostrophes, dots inside numbers and
  some scripts split differently; diacritics are kept, as in ES.
* `prefix` / `wildcard` on analyzed `text` fields (for example `_begins` on `patent_title`) run as a
  substring test on the whole value, not per token.
* Ties in the sort order are broken by rowid; ES breaks them by internal doc id. `search_after` skips
  rows that tie on every sort key, exactly like ES.
* Dates are compared as `YYYY-MM-DD` strings after the same parsing ES would accept
  (`strict_date_optional_time||epoch_millis`).
* The null check behind "missing values sort last" is cached per column, so the database is treated
  as read-only while the server runs.
* `_contains`, a range or an empty `_begins` on a long-text field (`claim_text`, `summary_text`,
  `description_text`, `draw_desc_text`) with no `patent_id` in the same `_and` answers 400 ERR_Q (the cost cap) on
  a table above 20,000 rows, where Elasticsearch answered from its term dictionary; a needle holding a space or
  punctuation answers no rows, as Elasticsearch did (2026-10-09 section below).
* Since PatentRef 1.34.0 (release AP): a q with the operator inside the field (`{"patent_title": {"_text_any": "pool"}}`),
  an operator given a plain value (`{"_text_any": "pool"}`), and `_begins` or `_contains` on a numeric, date or boolean
  field answer 400 ERR_Q with X-Status-Reason showing the shape to send, where upstream answered 500 ERR_ES (an HTML 500
  for the plain value). The contract example of the documented doc bug expects that 400 (2026-12-28 section below).

## Sample database (built 2026-09-26, not committed)

Source: PatentsView PVGPATDIS bulk TSVs from the USPTO Open Data Portal. Rule: numeric part of
`patent_id` mod 94 == 0 (100,601 patents) plus the ids named in the contract examples and upstream
tests and up to 40 patents per documented example name (Whitney, Hopper, Whitener, Heath, George
Washington, first names containing "sarvo", assignees starting with "Apple", "CNH Industrial Canada,
Ltd.", withdrawn patents): 100,917 patents. Entity statistics (inventor/assignee counts, first/last
seen, yearly counts, last known location; location patent/inventor/assignee counts) are computed over
the full corpus, not the sample.

| table | rows |
|---|---|
| patents | 100,917 |
| patents__inventors | 256,737 |
| patents__assignees | 93,456 |
| patents__cpc_current | 635,040 |
| patents__application | 100,893 |
| patents__wipo | 138,129 |
| patents__figures | 94,853 |
| patents__us_term_of_grant | 55,275 |
| patents__foreign_priority | 46,564 |
| patents__pct_data | 23,929 |
| patents__gov_interest_organizations | 2,561 |
| patents__gov_interest_contract_award_numbers | 2,483 |
| patents__botanic | 231 |
| inventors / inventors__inventor_years | 218,536 / 1,997,186 |
| assignees / assignees__assignee_years | 30,113 / 326,515 |
| locations | 100,452 |
| us_patent_citations (citing patent in sample) | 1,623,218 |

Not in the sample: attorneys, examiners, applicants, cpc_at_issue, ipcr, uspc_at_issue, us_related_documents,
granted_pregrant_crosswalk nested groups; `patent_num_foreign_documents_cited`,
`patent_num_us_applications_cited`, `patent_num_total_documents_cited`, `patent_detail_desc_length` and the
two average-processing-days fields are NULL. `*_years_active` is the number of distinct grant years.

## Pointing it at the full corpus

The backend needs no change: set `LAPSE_SQLITE_PATH` to a database with the same layout.
`lapse_tools/build_sample.py --mod 1` selects every patent. At full scale expect roughly 9.5M patents,
24M inventor rows and 150M citation rows; plan for 60 to 90 GB and a few hours of build time.

Streaming build (2026-10-01): the script no longer holds any whole table in Python memory, so `--mod 1`
fits on a 64 GB box. Base `patents` rows are inserted straight from the stage join; abstract, gov interest
statement, earliest application date, term extension, citation counts and processing days are applied
afterwards with keyed `UPDATE ... WHERE patent_id=?` batches. Citation rows, the child tables, and the
entity tables stream through chunked `executemany` (a small `Batcher` lets one scan feed two tables).
The per-patent state is one dict of patent_id to position plus two int arrays for citation counts.
`pick_sample` checks existence only for the name and withdrawn extras, since the mod-rule and fixed ids
are read from the stage itself. Output is row-for-row identical to the previous script, rowids and FTS
included; verified on synthetic bulk files for mod 1, 3 and 94 and on the server against the mod-94
sample (see the patentref handoff for 2026-10-01). Before going to production add FTS5 `trigram` indexes (or equivalent) for the
`_contains` / `_begins` keyword fields: on the sample a substring scan of 256k inventor names takes
about 100 ms, which becomes seconds at 24M rows.

## Running locally

```
set DJANGO_SETTINGS_MODULE=pvapi.settings.lapse_local
python manage.py migrate
python manage.py createcachetable
python lapse_tools\create_test_key.py
python manage.py runserver 127.0.0.1:8765
```

Environment: `LAPSE_DATA_DIR` (where the Django DB, key file, usage log and the default search database live;
default `..\data`), `LAPSE_SQLITE_PATH` (search database, default `<LAPSE_DATA_DIR>\sample.db`),
`LAPSE_THROTTLE_RATE` (default upstream `45/m`), `LAPSE_USAGE_LOG` (`sqlite` default, `none`, `redis`).

## Running on Linux (patentref-us1, 2026-10-01)

```
python3 -m venv /data/api/venv
/data/api/venv/bin/pip install -r requirements/lapse.txt
export LAPSE_DATA_DIR=/data/api DJANGO_SETTINGS_MODULE=pvapi.settings.lapse_local
/data/api/venv/bin/python manage.py migrate && /data/api/venv/bin/python manage.py createcachetable
nice -n 10 /data/api/venv/bin/python lapse_tools/build_sample.py --bulk /data/lapse/patentsview \
    --out /data/api/sample.db --stage /data/api/stage.db --es-data-load /srv/api/es-data-load
/data/api/venv/bin/python lapse_tools/create_test_key.py
nohup /data/api/venv/bin/gunicorn pvapi.wsgi:application --bind 127.0.0.1:8765 --workers 4 --threads 2 \
    --timeout 180 > /data/lapse/logs/api_8765.log 2>&1 &
LAPSE_API_KEY_FILE=/data/api/test_api_key.txt LAPSE_SQLITE_PATH=/data/api/sample.db \
    /data/api/venv/bin/python lapse_tools/compat/run_contract.py --out /tmp/contract.md
```

`manage.py check --settings=pvapi.settings.lapse_local` passes with the `lapse.txt` set; the only package
dropped from `base.txt` is `mysqlclient`.

## 2026-10-02 public hostnames
- lapse_local: LAPSE_ALLOWED_HOSTS adds public hostnames to ALLOWED_HOSTS; LAPSE_BEHIND_PROXY=1 trusts X-Forwarded-Proto and X-Forwarded-Host from the reverse proxy (Caddy on patentref-us1).

## 2026-10-02/03 the remaining granted-set tables (gates 1.2 to 1.4), fork 9f0d160

`lapse_tools/build_sample.py` loads 14 more PatentsView zips and no code outside the build script changed: the
views that answered the 501 for `attorneys`, `us_application_citations`, `foreign_citations`, `other_references`,
`rel_app_text`, `cpc_groups`, `uspc_subclasses` and `ipcr` serve as soon as their rows are in `_lapse_indices`.

* New nested groups of `patents`: `cpc_at_issue` (g_cpc_at_issue), `ipcr` (g_ipc_at_issue), `uspc_at_issue`
  (g_uspc_at_issue), `examiners` (g_examiner_not_disambiguated, `examiner_id` null: the bulk file carries none),
  `applicants` (g_applicant_not_disambiguated, `location_id` null: `rawlocation_id` is not a disambiguated id),
  `us_related_documents` (g_us_rel_doc), `attorneys` (g_attorney_disambiguated through the stage).
* New indices: `attorneys` (one row per attorney id with first/last seen, patents, inventors, years active, the
  same shape as `inventors`), `us_application_citations` and `foreign_citations` (uuid `patent_id-sequence`),
  `other_references` (uuid `patent_id-sequence`, `reference_sequence` kept as text because the ES schema types it
  keyword), `rel_app_text` (uuid `patent_id-k`, k = order within the patent), `cpc_groups` (g_cpc_title, one row per
  non-empty cpc_group), `uspc_subclasses` (distinct subclass ids seen in g_uspc_at_issue, first title wins),
  `ipcr` (the lookup the upstream `/api/v1/ipc/` serves: one row per distinct section+class+subclass seen in
  g_ipc_at_issue, `ipc_id` = the three concatenated, e.g. `G01S`; es-data-load reads it from a four-column
  `ipcr` table, so it is small by design: 5,746 rows on the full corpus, with the raw pre-IPC-8 codes the file
  carries, against 25,505,642 nested `patents__ipcr` rows).
* `persistent_inventors` and `persistent_assignees`: g_persistent_inventor and g_persistent_assignee as shipped
  (every column of the header, indexed by patent_id, no endpoint; gate 1.2 names them).
* `patents.patent_num_us_applications_cited`, `patent_num_foreign_documents_cited` and
  `patent_num_total_documents_cited` are filled (total = US patents + US applications + foreign documents, as
  PatentsView-DB computes it); they were NULL before.
* Rows whose `patent_id` is not in g_patent are dropped, as for every other child table: on the 2026-10-01
  release that is 29,648 attorney rows, 84,933 persistent inventor rows and 26,987 persistent assignee rows;
  every other new table equals its zip row for row (patentref `ops/audits/2026-10-03_gates-1.2-1.4_full2_patentref-us1.txt`).
* The 15 original tables are built exactly as before: the mod-94 sample from this script is identical to
  `sample.db` on every reference table (rowids, FTS content included; only `sqlite_stat1` grows with the new
  indexes), and on the full corpus the 15 tables of `full2.db` hash equal to `full.db`.
* Still 501: the publication views (checklist 1.5), the claims and description text views (1.6),
  `cpc_classes`, `cpc_subclasses`, `uspc_mainclasses` (no bulk file; derive from g_cpc_title / g_uspc_at_issue
  when wanted), `nber_*` (dead upstream), `rel_app_text_publications`.
* Full build on patentref-us1 (62 GB RAM): 5,317 s, 141 GB (`/data/api/full2.db`); the stage file grows to
  7.5 GB with the attorney rows.

## 2026-10-05 accounts and Free-tier keys (PatentRef checklist 5.10), app `lapse_accounts/`

Supabase Auth is the identity system (PatentRef decision 2026-09-30); this app mints upstream
`APIUserKey` records from a Supabase account and meters them. Upstream key handling is untouched:
`X-Api-Key`, `HasUserAPIKey`, the 403 on a missing or revoked key, and `APIKeyThrottle` at 45/m.

* `lapse_accounts/models.py`: `AccountKey` (one-to-one with `API.APIUserKey`: `supabase_user_id`,
  `email`, `plan` = `free`, `rotated_from`) and `MonthlyUsage` (`subject`, `month` YYYY-MM UTC, `count`).
  Migration `lapse_accounts/0001_initial.py`. No upstream model or migration changed.
* `lapse_accounts/supabase_jwt.py`: verifies the Supabase access token (ES256 or RS256) against the
  project JWKS at `<SUPABASE_URL>/auth/v1/.well-known/jwks.json`, fetched with urllib and cached in
  process and in the Django cache (re-fetched after 6 h, at most once a minute on an unknown `kid`; a
  failed fetch keeps the cached keys). Checks `exp`, `aud` = `authenticated`, `iss`, `role`, not
  anonymous, `user_metadata.email_verified` not false. Django never stores a password.
* `lapse_accounts/views.py`, `urls.py`, `root_urls.py`: routes under `/api/v1/meta/`, placed before
  upstream's `pvapi.urls` by `ROOT_URLCONF = "lapse_accounts.root_urls"` (lapse_local only).
  `GET signup/` is the account page (plain HTML, supabase-js from jsdelivr with the anon key);
  `GET|POST keys/` (Bearer) lists or mints the caller's key, `{"action": "rotate"}` revokes the old
  one and mints a new one, the key value is returned once; `GET usage/` (X-Api-Key or Bearer) returns
  `{"error": false, "plan", "key_prefix", "month", "count", "monthly_limit", "remaining",
  "per_minute_limit", "resets_at"}`. Errors keep the upstream shape: `{"error": true}` with
  `X-Status-Reason` and `X-Status-Reason-Code` (`ERR_AUTH` 401, `ERR_KEY` 403, `ERR_Q` 400).
* `lapse_accounts/middleware.py`: counts every keyed request to a data endpoint under `/api/v1/`
  (not `/api/v1/meta/`) whose status is below 500 and not 403 or 429, per `user:<id>` for account
  keys (a rotated key keeps the month's count) and per `key:<prefix>` for keys without an account.
* `lapse_accounts/throttling.py`: `PlanKeyThrottle` is upstream's `APIKeyThrottle` (same ident,
  cache key and 429) with the rate chosen per key: account keys get the plan's per-minute allowance
  (45/m for Free), keys without an account keep the `key` rate (`LAPSE_THROTTLE_RATE`, 45/m by
  default; the server runs the compat suites with a high rate on the operator key).
  `MonthlyKeyThrottle`, listed after it, denies when the month's count has reached the plan allowance; DRF answers the upstream 429 shape
  (`{"detail": "Request was throttled. Expected available in N seconds."}`, `Retry-After` = seconds
  to 00:00 UTC on the first of next month). Keys without an account have no monthly cap.
  `MetaThrottle` is a per-IP `meta` scope (30/m) on the account endpoints.
* `pvapi/settings/lapse_local.py`: `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_JWKS_URL`,
  `SUPABASE_JWT_ISSUER` (the last two derived from the URL), `LAPSE_FREE_MONTHLY_LIMIT` (1000),
  `LAPSE_FREE_MINUTE_LIMIT` (45, the per-minute rate of account keys; `LAPSE_THROTTLE_RATE` stays the
  rate of keys without an account), `LAPSE_DATA_VERSION` (header of the account page; defaults to the search database's name),
  `INSTALLED_APPS += lapse_accounts`, the metering middleware, the two throttle classes. The
  service_role key is never read by this app.
* Tests: `lapse_accounts/tests/` (16, pytest, no Supabase or search corpus needed: a temporary Django
  DB, a three-row search database in the Lapse layout and a locally generated P-256 key pair standing
  in for the JWKS). Run `python -m pytest lapse_accounts/tests -q` from the fork root.

## 2026-10-06 X-Data-Version and the per-request file resolution (PatentRef checklist 4.3)

Additive only: no upstream body or header changes; one new response header and one new behavior of
the SQLite backend when the configured path is a symlink.

* `X-Data-Version` on every response (data endpoints, 400, 403, 429, 501, the account endpoints):
  the `data_version` of the search database that produced the body. Source: the row
  `_lapse_build.data_version` the refresh runner stamps into every build (`20260929.1` and so on);
  for a file built before the runner the fallback is `LAPSE_DATA_VERSION` from the environment if
  set, else the served file's name without the extension (`full2.db` serves as `full2`).
  Middleware `API.lapse_errors.DataVersionMiddleware`, outermost in `lapse_local` so throttled and
  refused requests carry it too. The value is read from the thread's cached connection after the view
  ran, so the header can never name a file other than the one the body came from.
* `API/search_sqlite.py`: `LapseSQLiteSearch` resolves the configured path (`os.path.realpath`) once
  per instance, and the view builds one instance per request, so every query of a request hits the
  same file even if the symlink moves while the request runs. A thread's cached connection is closed
  and reopened when the resolved file differs from the one it holds, so after
  `snapshot_current.db` is repointed the next request on each thread serves the new file with no
  worker restart; the schema caches are keyed by the resolved path. The swap tool still sends the
  gunicorn master a SIGHUP after the rename so the old file's handles and caches are released.
* `lapse_accounts/views.py`: the account page shows the served file's `data_version` from the same
  source as the header.
* Tests: `lapse_accounts/tests/test_data_version.py` (4): the header follows the symlink across a
  swap and a rollback with the body from the same file, every response carries exactly one header,
  a request never reopens mid-request, the unstamped-file fallback.

## 2026-10-06 latency on the full corpus (PatentRef checklist 2.10), fork b180248 to 2b89c76

Response bodies unchanged; every change below is an index, a SQL shape, a planner hint or a memo of a
value the same SQL already returned. On the full corpus (patentref `ops/audits/2026-10-06_gate-2.10_latency_patentref-us1.txt`):
contract examples p95 7.5 s to 62 to 67 ms, a 1000-row page 0.4 s cold; the index upgrade of a 141 GB file takes 19 min in place and adds 17 GB. `lapse_tools/tests/test_sql_shapes.py` (34 tests) runs every
query family through the backend with and without the new tables and compares both with a Python
evaluation of the ES semantics, pages and cursors included.

* Index set 2 (`build_sample.py`, `INDEX_SET = "2"`, row `index_set` in `_lapse_build`): child tables
  index `(column, _pid)` instead of `(column)`, so a nested criterion is answered from the index alone;
  `patents` adds `(withdrawn, patent_date)`, `(withdrawn, patent_type)`, `(withdrawn, patent_year)`,
  `(withdrawn, patent_zero_prefix)`, covering the implicit `withdrawn=false` filter of every `/patent/`
  count (a count over 9.4M rows is 120 to 300 ms from the index instead of 2.3 s through the rows), and
  `(patent_id, withdrawn)` so the count of a nested group (`patent_id IN (SELECT _pid ...)`) probes an index
  instead of reading a row per key (a CPC section: 2.9 s to 1.8 s warm).
  `build_sample.py --upgrade-indexes <db>` applies the same DDL to an existing file (drops the superseded
  single-column indexes, creates what is missing, analyzes only the new indexes, writes the row last).
* `fts_trgm_<table>`: FTS5 `trigram` tables over the string columns `_contains` and `_begins` are asked
  on (`TRIGRAM` in `build_sample.py`: titles, inventor and assignee names and cities, attorneys,
  applicants, examiners, `cpc_group_id`, `patent_id` and `patent_zero_prefix` for `_begins` on ids, the entity tables). The translator adds
  `rowid IN (SELECT rowid FROM fts_trgm_t WHERE fts_trgm_t MATCH 'col : "needle"')` in front of the
  existing predicate when the needle is ASCII and at least three characters long; the existing
  predicate (Python folding, token test) still decides, so the result set is the same. Shorter or
  non-ASCII needles run the scan as before (the Greek final sigma folds differently in SQLite and
  Python; a two-character needle has no trigram). `patent_abstract` has no trigram table (about 30 GB).
* `_lapse_value_stats` (`VALUE_STATS`): value frequencies of the low-cardinality columns (patent type,
  withdrawn, year, kind, CPC section/class/subclass/type, inventor and assignee country/state/type,
  application type, series code, WIPO field), a by-year histogram of `patent_date` (col `patent_date/4`)
  and each table's row count. The translator uses them for: `likelihood(col = ?, p)` hints on equality
  terms (SQLite's own estimate is rows / distinct values, so it took `patent_type = 'utility'` for 860k
  rows instead of 8.5M and sorted 8.5M rows for a 100-row page); `likelihood(range, p)` on a date or
  integer range from the histogram or the values (SQLite guesses a quarter of the rows for any one-sided
  range, so `patent_date >= 1900-01-01` sorted by patent_id walked the date index and sorted 9.4M rows,
  2.3 s, instead of the key index, 1 ms); `must_not` of equality on such a column when the complement is 10 percent of rows or rarer,
  written as the union of the index ranges around the excluded values (NULL included, as ES counts a
  missing value as not matching), in a `rowid IN (SELECT rowid FROM t WHERE ...)` subquery on a page so
  the planner does not scan the sort index for it (`_neq` on three patent types: 2.2 s to 10 ms);
  `EXISTS` instead of `IN` for a nested group on a page when the group's matching rows are at least
  2 percent of the parent rows (a CPC section: 1 s to 1 ms; the count keeps the `IN` form, which is
  faster for it).
* `search_after`: when no sort column holds NULLs and no cursor value is missing, the keyset is written
  in the nested form `k1 <= v1 AND (k1 < v1 OR (k2 <= v2 AND ...))`, the same rows as the OR expansion,
  with a leading range term the planner can walk the sort index from (page 2 of a date-descending
  sort: 4.6 s to 6 ms).
* `INDEXED BY` the single-column index of the first sort key when the stats say at least 5 percent of
  rows pass the filter, the sort key is not the key column, has no NULLs and there is no cursor; if
  SQLite answers "no query solution" the statement is rerun without the hint.
* `total_hits` memo (`LAPSE_COUNT_CACHE`, default `<LAPSE_DATA_DIR>/count_cache.sqlite3`, `none` to
  turn it off): a count is a pure function of (data file, query), so a count that took at least
  `LAPSE_COUNT_CACHE_MIN_MS` (20) is stored under the sha256 of (data_version, index, SQL, parameters),
  in the process and in a small shared SQLite file every worker reads, and a repeat answers in a
  millisecond on any worker and after a restart. The analogue of the Elasticsearch shard request
  cache; a swap changes the data_version and so the keys. Nothing here can change a body.
* Pragmas from settings: `LAPSE_SQLITE_CACHE_KB` (400000), `LAPSE_SQLITE_MMAP` (1 GiB; the Python
  build caps mmap at 2 GiB anyway), `temp_store=MEMORY`.
* `LAPSE_SQL_LOG=<file>`: one JSON line per executed statement (SQL, parameters, milliseconds) for
  profiling; off when unset.

## 2026-10-06 exact throttles across workers (PatentRef checklist 5.10, throttle fix)

The fresh audit of 5.10 found the Free key's 45-a-minute limit leaking under concurrent traffic (53
of 60 sequential requests answered 200 while operator-key loops ran). Reproduced and measured before
the fix: a 60-request parallel burst from one Free key got 60 x 200 on the live box and on the test
client, and 49 x 200 in the audit's sequential-under-load shape. Two causes, both in DRF's
`SimpleRateThrottle` on `DatabaseCache` over the SQLite Django DB: the cache `set` (SELECT then UPDATE
inside a deferred transaction) hits SQLITE_BUSY at the lock upgrade when another worker holds the write
lock and Django drops the write silently; and the `get`, append, `set` sequence is not atomic across
the eight workers, so parallel requests read the same history and overwrite each other. The auditor's
suggested settings change (`transaction_mode: IMMEDIATE`) cures the first and not the second: with it
alone the parallel burst still got 60 x 200.

* `lapse_accounts/ratelimit.py` (new): one row per (subject, window) bumped with a single conditional
  `INSERT ... ON CONFLICT DO UPDATE SET count = count + 1 WHERE count < limit RETURNING count`. SQLite
  runs the statement atomically under its one-writer lock and the busy timeout makes a contending
  writer wait, so the count is exact across processes and threads with no explicit transaction.
* `lapse_accounts/throttling.py`: `PlanKeyThrottle` and `MetaThrottle` now count on that table
  (`lapse_accounts_windowcount`, model `WindowCount`, migration 0002) in fixed clock-minute windows
  (`int(now // 60)`): "45 per minute" is 45 in a UTC clock minute and the 46th gets 429 with
  `Retry-After` to the next minute; a burst straddling a minute boundary can get 45 in each. The
  subject is `user:<id>` for account keys (rotating a key keeps the minute), `key:<prefix>` for other
  keys, `ip:<addr>` when no key was sent. The 429 body and `Retry-After` are DRF's, unchanged.
  `MonthlyKeyThrottle` reserves the request against `MonthlyUsage` with the same conditional increment
  (limit = the plan's monthly allowance, none for keys without an account), so the cap holds exactly
  under parallel traffic; it skips the reservation when the per-minute rule already denied (DRF runs
  every throttle before answering).
* `lapse_accounts/middleware.py`: no longer counts; it refunds the reservation when the response does
  not count (403, 429, 5xx). The count is still exactly the keyed data requests answered below 500
  other than 403 and 429. One difference: a keyed request to a path under `/api/v1/` that resolves to no
  view (404 from the resolver, no throttle ran) is no longer counted.
* `pvapi/settings/lapse_local.py`: `DATABASES` OPTIONS `transaction_mode: IMMEDIATE`, `timeout` 20
  (`LAPSE_DJANGO_DB_TIMEOUT`) for the remaining `DatabaseCache` users (the subject cache) and any
  `transaction.atomic()` on this file.
* `lapse_accounts/tests/test_throttle_concurrency.py`: 60 threads, each its own connection, one Free
  key: exactly 45 x 200 and 15 x 429, month count 45, old window dropped on the next minute; a burst
  at the monthly cap stops exactly at the cap; a 5xx after admission is refunded.
* Live after the fix (audit `ops/audits/2026-10-06_gate-5.10_throttle-fix_patentref-us1.txt` in the
  patentref repo): see that file for the parallel and the under-load bursts and the counter check.

## 2026-10-07 abuse limits (PatentRef checklist 5.6)

Every limit is additive: a valid request's status, body and headers are unchanged. The numbers and the
reason for each are recorded in the patentref repo (`decisions.md`, audit
`ops/audits/2026-10-06_gate-5.6_abuse-limits_patentref-us1.txt`); each has an environment override.

* `lapse_accounts/abuse.py` (new). `client_ip()`: behind the proxy (`LAPSE_BEHIND_PROXY=1`, now also a
  settings boolean) the client is the LAST `X-Forwarded-For` entry, believed only when the connecting
  address is in `LAPSE_TRUSTED_PROXIES` (loopback and 172.16.0.0/12, the docker address pool: on the box
  the Caddy container connects from its compose network, 172.18.0.2, as the first deploy showed); the Caddy site file sets the header to the connecting address, overwriting the client's.
  `AbuseLimitMiddleware` (innermost, data paths only, never `/api/v1/meta/`): size caps answered with the
  upstream 400 shape and `X-Status-Reason-Code: ERR_Q` (query string over `LAPSE_MAX_QUERY_STRING` 16 KB,
  body over `LAPSE_MAX_BODY` 64 KB by Content-Length, `q` over `LAPSE_MAX_Q_BYTES` 16 KB); the per-IP
  keyless limit: a request with no `X-Api-Key`, or with a key this worker has seen rejected, counts
  against `nokey` for its address (`LAPSE_NOKEY_PER_MINUTE` 60 a clock minute) and gets DRF's 429 with
  `Retry-After` once the minute is used up, 403 as upstream below it; a 403 from the view (unknown or
  revoked key) is counted afterwards and the prefix remembered for 10 minutes per worker. A used-up
  window is remembered in process so the flood costs no further writes. Keyed requests from the same
  address are not touched by this counter.
* `lapse_accounts/throttling.py`: `IPCeilingThrottle` (`LAPSE_IP_PER_MINUTE` 300 admitted keyed requests
  per address per clock minute across all its account keys; counts only what the per-key and monthly rules
  admitted; a key without an account, the operator's own, is outside it since its own rate is its limit and
  the box's own suites would otherwise trip the ceiling from 127.0.0.1) and `InflightThrottle` (`LAPSE_INFLIGHT_PER_KEY` 4 and `LAPSE_INFLIGHT_PER_IP` 8 requests
  running at once; reserved with the same atomic counter in the current minute's row and released by the
  middleware when the response leaves, so a reservation a crashed worker never released vanishes with the
  minute). Both run after the per-key and monthly throttles and skip when one of those denied
  (`request._lapse_denied`), so a denied burst never uses the address's allowance. `Retry-After` is 1 s
  for an in-flight denial. `WindowThrottle.get_ident` is `client_ip()` (the meta rate too).
  `ratelimit.drop_old_windows` now deletes only windows of the same scope, since one subject
  (`ip:<addr>`, `user:<id>`) carries rows under several scopes.
* `API/lapse_cost.py` (new) and `PVAPIView.check_query_cost` (called after `validate_request_parameters`,
  before the parser, SQLite backend only): a unit estimate from the client's `q`, `o`, `s` (leaf 1,
  `_begins` 2 or 4 under three characters, `_contains` 6 or 20 with a needle under three characters or a
  wildcard character, text operators 4, `_not` and `_neq` +2, each distinct nested group +3, `_or` +1 a
  branch, +1 per 100 rows of the page, +2 per sort field). Over `LAPSE_QUERY_COST_LIMIT` (100), deeper
  than `LAPSE_QUERY_MAX_DEPTH` (8) or more than `LAPSE_QUERY_MAX_CRITERIA` (64) leaves: 400 ERR_Q with the
  cost, the limit and the heaviest parts in `X-Status-Reason`, raised as `InvalidQueryStringError` so the
  unchanged handler answers. The contract examples peak at 16 units and the operator-matrix cells at 35
  (1000-row pages included); the suites rerun unchanged.
* `API/search_sqlite.py`: the per-statement ceiling is 20 s (`LAPSE_SQLITE_TIMEOUT`, was 60) and one
  request's page and count together get `LAPSE_REQUEST_BUDGET` (30 s); an interrupted statement raises
  `API.lapse_errors.LapseTimeout` (new): 500, `{"error": true}`, `X-Status-Reason-Code: ERR_ES` like an
  Elasticsearch timeout, with `X-Status-Reason` naming the two figures. Before this a timeout fell into
  the upstream handler's ES branch, which reads `.info` from the exception and raised AttributeError
  (a bare Django 500). `LapseErrorHeadersMiddleware` now applies pending headers for 500 as well as 501.
* `lapse_accounts/views.py`: on a new account's first key (not on the idempotent create or a rotate), the
  email domain from the verified Supabase token is checked: a built-in list of 92 disposable domains
  (plus `LAPSE_DISPOSABLE_DOMAINS_FILE`, subdomains included) answers 403 ERR_AUTH; any domain is capped
  at `LAPSE_SIGNUP_DOMAIN_DAILY` (20) new accounts per UTC day on the same counter table (scope `signup`,
  86400 s windows), answering DRF's 429 with `Retry-After` to the end of the day and
  `X-Status-Reason-Code: ERR_SIGNUP_LIMIT`.
* `lapse_accounts/abuse.py` `drain()`: an oversized body (Content-Length over the cap, or a chunked body
  with no Content-Length) is read off the wire up to cap + 1 bytes BEFORE the 400 is answered. Reason:
  Caddy's `request_body max_size` at the same figure trips while the proxy is still copying the body
  upstream, and when the app has already answered, Go's net/http sets a response header from the body
  copy goroutine while the proxy goroutine writes the response headers: "fatal error: concurrent map
  writes", the whole Caddy process down (five times in the first public hostile run). Reading first means
  the app cannot answer before Caddy's limit has fired and closed the upstream request. Without the Caddy
  cap at all, every oversized request cost one upstream connection (Go closes a connection whose body
  write is unfinished 50 ms after the response) and the churn stalled every client through Caddy at p95
  2 s; with the cap and the drain the stall is gone (audit, section D).
* `pvapi/settings/lapse_local.py`: the throttle list and rates (`ip`), `DATA_UPLOAD_MAX_MEMORY_SIZE` =
  `LAPSE_MAX_BODY`, the `LAPSE_*` limits above, the `AbuseLimitMiddleware`.
* `lapse_accounts/tests/test_abuse_limits.py` (new, 13 tests): the valid request unchanged and its
  reservation released; `client_ip` trust; keyless and invalid-key floods per address with an honest key
  on the same address still served; the ceiling across keys and that denied requests do not count; the
  in-flight cap under a real overlapping burst; the three size caps and that the meta endpoints are
  exempt; the estimate's weights, the contract and matrix shapes under the limit, the 400 for cost, depth
  and criteria; the request budget's 500; disposable domains and the per-domain day cap. The two burst
  tests of 2026-10-06 raise the in-flight caps, since they are about the minute rule.

## 2026-10-07 health route, per-request log and the public status page (PatentRef checklist 5.4)

Three additions in `lapse_accounts/`, no change to upstream routes, bodies or headers.

- `GET /api/v1/meta/health/` (`lapse_accounts/status.py health`): no key, no throttle, no query a client could make expensive. Opens the served search file through the same per-thread connection the views use, reads one row from the `patents` index table and answers `{"ok": true, "version": "<fork commit>", "data_version": "...", "db": "ok", "time": "...Z"}` with 200, `Cache-Control: no-store` and `X-Data-Version`; 503 with `ok: false` and the exception class in `db` when the file cannot be opened or read. This is what the external probe (GitHub Actions, public repository `patentref/status`) and the on-box watchdog call.
- `lapse_accounts/requestlog.py RequestLogMiddleware`, first in `MIDDLEWARE` under the Lapse settings so its clock covers the abuse middleware, the throttles, the view and the SQLite work: one row per response in `request_log(ts, status, ms, prefix, path, method)` in the usage-log file (`USAGE_LOG_SQLITE_PATH`, beside upstream's `usage_log` table, which has no latency column). Rows are buffered per worker and written by a daemon thread every 2 s or 500 rows in one transaction (WAL, `synchronous=NORMAL`); the request never waits on the file; a failed write keeps the rows for the next flush, the buffer caps at 20,000 rows; rows older than 35 days are pruned hourly. Off with `LAPSE_REQUEST_LOG=0` or `LAPSE_USAGE_LOG=none`. The prefix is the 8 characters the usage endpoint already shows; the path carries no query string.
- `GET /api/v1/meta/status/` (HTML, phone width, dark mode by `prefers-color-scheme`, the sign-up page's tokens) and `/api/v1/meta/status.json` (the same figures; also `?format=json`): computed at most once a minute per worker (`CACHE_SECONDS`), served with `Cache-Control: public, max-age=60`. Figures: the health check on the box; uptime since the 5.8 clock start (`UPTIME_CLOCK_START = 2026-10-06T03:47:00Z`) from the external probe history the watchdog mirrors to `<LAPSE_DATA>/status_mirror/history.json` (rule: the span between two consecutive failed probes counts as down, capped at 15 minutes per span so a missing run is not an outage; a lone failed probe counts as nothing; uptime = 1 minus down minutes over elapsed minutes); request counts, 4xx (other than 403 and 429), 403 plus 429, 5xx, error rates, p50, p95 and max over admitted requests for the last 24 h and 30 days from `request_log` (data paths; the account, health and status paths counted apart); the refresh runner's last check (newest `refresh_check_*.txt` and its exit line), the live and next build sidecars; disk free on `/` and `/data`, `MemAvailable`, load average; the last backup journal line; the watchdog state file and open alerts from `alerts.jsonl`. Paths come from `LAPSE_STATUS_PATHS` in `lapse_local.py` (`LAPSE_DATA`, `LAPSE_DATA_DIR`, `PATENTREF_BACKUP_DIR`). `django.contrib.humanize` added to `INSTALLED_APPS` for the thousands separators.

Tests: `lapse_accounts/tests/test_status.py` (8): health 200 and 503, the log rows and the figures computed from them, the middleware's row, the uptime rule on a scripted history (lone failure ignored, two spans of 5 minutes, the gap cap, an open outage), the page and the JSON twin with an open alert.

## 2026-10-08 agent plumbing at the root, RFC 9457 errors, build facts, footer from the license register (PatentRef checklist 2.11 and 1.11)

New module `lapse_accounts/public.py`, routes in `lapse_accounts/root_urls.py` and `urls.py`, middleware and negotiation in `API/lapse_errors.py`, settings in `lapse_local.py`, tests `lapse_accounts/tests/test_public.py`.

* `GET /llms.txt`, `/llms-full.txt`, `/openapi.json`, `/LICENSES.md`: served by Django from the patentref repo clone on the box (`LAPSE_PUBLIC_DIR`, default `/srv/lapse/public`; `LAPSE_LICENSES_PATH`, default `/srv/lapse/LICENSES.md`), `Cache-Control: public, max-age=300`, CORS `*`, 404 with `no-store` when a file is absent. The files' source of truth is that repo (`public/`, `tools/gen_openapi.py`); nothing is copied into the fork and the shared Caddy is unchanged (every path on patentref.io already proxies to the app).
* `GET /docs/errors/` and `/docs/errors/<CODE>`: one plain-text explanation per `X-Status-Reason-Code`; these are the RFC 9457 `type` targets.
* `GET /api/v1/meta/`: build facts of the file in service: `data_version`, `build_id`, `release`, `as_of` (the release date), `refreshed_at` (the swap time), `built_at`, `snapshot_sha256`, `index_set`, `previous_version`, `superseded_versions` (READY builds in `refresh_versions.json` other than the served one), `delta` (the runner's per-table counts, current against next, with added and removed), `fee` (the value-level fee delta), `deferred`, `attribution`, `licenses_url`, `guide`, `openapi`. Read from `_lapse_build` in the served file and the sidecars (`/data/api/snapshot_current.json`, `/data/lapse/refresh_versions.json`); the sidecar is ignored when its `data_version` is not the served file's. No key, cached 60 s.
* RFC 9457 problem details by content negotiation (`ProblemDetailsMiddleware`, listed before `DataVersionMiddleware` and `LapseErrorHeadersMiddleware`): when the request's `Accept` names `application/problem+json`, every response with status 400 or above is rewritten as `{"type": "https://patentref.io/docs/errors/<code>", "title": <reason phrase>, "status", "detail": <X-Status-Reason or the body's detail>, "instance": <path>, "code", "data_version", "retry_after" (429)}` with `Content-Type: application/problem+json` and `Vary: Accept`; the upstream headers (`X-Status-Reason`, `X-Status-Reason-Code`, `Retry-After`, `X-Data-Version`) stay. Responses without a code header get `ERR_KEY` (403), `THROTTLED` (429) or `NOT_FOUND` (404) as the code. Without that `Accept` value nothing changes: the bodies the contract tests check (`{"error":true}`, DRF's throttle, 403 and 404 bodies) are byte for byte what they were. `ProblemAwareNegotiation` (DRF `DEFAULT_CONTENT_NEGOTIATION_CLASS`) removes `application/problem+json` from the `Accept` DRF sees so a client sending only that media type gets JSON rather than DRF's 406.
* Page footers (sign-up and status pages) are generated from the "Attribution lines" section of `LICENSES.md` (`public.footer_lines()`, re-read when the file changes, fixed fallback line when the file is missing) and link the register, `llms.txt`, the OpenAPI file and the build facts.

## 2026-10-08 the `lapse` group, `/api/v1/lapse/*`, the verdict tool and the record page (PatentRef checklist 2.9 and 2.12)

Additive only: no upstream route, body, header or default `f` changes. Contract 30/30 and 19/19 with the bodies byte-identical after the deploy; pagination 10/10; quirks 9/9. Commits d8cf5ae, 8f2f440, fcf0da8, e42b114.

* Data path (decision 2026-10-08 in the patentref repo): the Lapse catalog (`LAPSE_CATALOG_PATH`, default `/data/lapse/snapshot_current.db`, the loader layout with `fee_status`, `lapse_date`, `reinstated_date`, the citation-timing columns and the scores) is ATTACHed read-only as schema `cat` on the per-thread search connection (`API/lapse_group.py attach`), resolved once per request like the snapshot so a catalog swap is picked up on the next request. The key is `"US" + patent_id`; PTA days and the terminal disclaimer come from the snapshot's own `patents__us_term_of_grant`, `withdrawn` from `patents`. No table was added to the API layout and no snapshot rebuild was needed; the weekly catalog refresh keeps the fields current and the group reports the catalog's own `data_version` so a reader can see when the two files differ. Measured cost on the live box: 3 to 4 ms on a 100-row page. When no catalog is configured or it cannot be opened, the group is absent from every row and the status endpoint answers 404 for every id; when the status engine cannot be imported the status endpoint answers 503 `ERR_ES`; the search paths are unaffected either way.
* Status engine: `lapse.expiry.expiry_record` imported from the patentref clone (`LAPSE_REPO_DIR`, default `/srv/lapse`, already a deploy dependency for `/llms.txt`); the catalog loader, the expiry audit and this API compute status, basis and `reinstatement_possible` with the same function. Nothing in the fork decides a status.
* `lapse` on `/api/v1/patent/` and the detail route (`API/endpoints/patent_endpoint_configuration.py LapseNestedSerializer`): one object in a one-element list like every nested group, returned only when `f` names `lapse` or `lapse.<field>`; fields `expiry_status`, `expiry_date_estimated`, `expiry_basis`, `reinstatement_possible`, `fee_status`, `lapse_date`, `reinstated_date`, `prior`, `prior_pct`, `fwd_early`, `fwd_late`, `sleeper_flag`, `as_of`, `data_version`. The translator (`API/search_sqlite.py`) knows it as a virtual nested group (`meta.virtual`): it is never in the default `f`, and `q` or `s` on it answers 400 `{"error":true}` with `X-Status-Reason` "Invalid field: the 'lapse' group is returned with f only; it cannot be queried or sorted in this version" and `X-Status-Reason-Code: ERR_Q` (`API/lapse_errors.py LapseBadRequest`), not a silent zero-hit page.
* `GET /api/v1/lapse/status/<patent_id>/` and the scaffold's alias `GET /api/v1/status/<patent_id>/` (`API/lapse_views.py StatusView`, keyed and throttled like every data path): `check_patent_status`, the one-call verdict record: `patent_id`, `status`, `basis`, `reinstatement_possible` with `reinstatement_basis` (37 CFR 1.378 for a fee lapse; 35 USC 154 when the term has ended), `expiry_date_estimated`, `lapse_date`, `reinstated_date`, `as_of`, `data_version`, `catalog_data_version`, `permalink` (`https://patentref.io/p/<id>?v=<data_version>`), `plain` (one sentence from the templates), `next_steps` (the record page for a human, the patent and fee-event paths for an agent). `?v=<version>`: a version the build history knows (previous or superseded) gets a `superseded` object and 200, never a 404; a version that never existed is 404. Unknown patent 404 `{"detail":"Not found."}`. Schema `lapse_tools/schemas/check_patent_status.schema.json` (draft 2020-12; `confidence`, `free_to_use`, `too_good_kinds` and `crackpot` are forbidden keys).
* `GET /api/v1/lapse/similar?text=&n=` (`SimilarView`): the nearest US patents by title and abstract, FTS5 bm25 on the snapshot's text index. The query uses the rarest input tokens (document frequency from a temp `fts5vocab` table created after `PRAGMA temp_store`, since changing `temp_store` drops temp tables; tokens in more than 2 percent of patents dropped, the 16 rarest kept, at least 3), which brought a whole-abstract query from 7 to 27 s to 0.6 to 2 s on the full corpus; the chosen `terms` are returned and the same input on the same snapshot gives the same neighbors. Body: `error`, `data_version`, `as_of`, `method`, `n`, `terms`, `neighbors[rank, patent_id, patent_title, patent_date, score]`.
* `GET /p/<patent_id>` (`RecordPage`, template `lapse_accounts/templates/lapse_accounts/record.html`): the permalink's target, no key, the per-IP meta rate; the same record as the status endpoint on one page, a superseded banner for a known older `v`, 404 for one that never existed. Served by Django so the permalink resolves today; a front end can take the URL over later.
* `API/lapse_wording.py`: the five `plain` templates (one per status; subject always "the USPTO record", every sentence carries `as_of` and the data version, no legal conclusion) and `check_banned()`, run on every verdict and record page before it leaves the process (the never-regress item 8 strings, the em dash and emoji ranges).
* Settings (`pvapi/settings/lapse_local.py`): `LAPSE_REPO_DIR`, `LAPSE_CATALOG_PATH`.
* Tests: `lapse_accounts/tests/test_lapse_group.py` (the group absent from the default `f` and present when named, every field, `lapse.<field>` selection, q and s refused with the exact reason, the status record against the schema, the superseded and unknown `v` cases, the 404, the wording templates and the banned-strings check, the record page, `similar` determinism and the term selection, the fts5vocab-after-temp_store pin). Run per file on the box (the whole `lapse_accounts` suite in one process trips the per-IP meta throttle); `jsonschema` is optional (the schema test skips without it).

## 2026-10-08 the long text: claims, brief summaries, detail and drawing descriptions (PatentRef checklist 1.6)

Additive only: no upstream route, serializer, default `f` or error string changes. The four granted text endpoints (`/api/v1/g_claim/`, `/api/v1/g_brf_sum_text/`, `/api/v1/g_detail_desc_text/`, `/api/v1/g_draw_desc_text/`) answered the documented 501 until now; they serve as soon as a text file is attached. Commits 5765d92, c4f629b.

* Where the text lives (decision 2026-10-08 in the patentref repo): its own SQLite file, `text_<data_version>.db` in `/data/api`, ATTACHed read-only as schema `txt` beside the search snapshot through `LAPSE_TEXT_PATH` (default `/data/api/text_current.db`, a symlink the refresh swap moves; resolved once per request like the snapshot and the catalog, and a thread's connection is reopened when any of the three resolves to a new file). Not in the snapshot because the text is about 320 GB loaded and changes with the quarterly PVGPATTXT release, while the snapshot is rebuilt every week with the fee file.
* `lapse_tools/build_text.py`: builds the file from the PVGPATTXT zips: claims, brief summaries and drawing descriptions for every year, detail descriptions from `--desc-from` (default 2005) on. Tables `g_claims`, `g_brf_sum_texts`, `g_detail_desc_texts`, `g_draw_desc_texts` with the ES schema's fields (from es-data-load `granted/claim.json`, `brf_sum_text.json`, `detail_desc_text.json`, `draw_desc_text.json` into `_lapse_fields`), key `uuid` = `patent_id-<sequence>` for claims and drawings and `patent_id` for the one-per-patent tables (upstream's uuids are database ids no bulk file carries). Parser processes (`--workers`, default 8) read the zips, drop rows whose `patent_id` is not in `g_patent` and rows whose field count differs from the header (the rule of every table in the API layout), and zlib-compress the text column (level 6); one writer inserts the rows and feeds a contentless FTS5 table per text column (`content=''`, the same unicode61 tokenizer as the snapshot, `detail=full`; `--desc-fts-detail none` keeps no positions for the descriptions). Indexes lead with every sortable field; `_lapse_nulls` records which columns hold NULL so the searcher never scans 136M rows to find out; `_lapse_build` carries `kind text`, `row_counts`, per-file `sources` (rows and orphans) and, once the refresh runner stamps it, `data_version` and `text_inputs`. `ANALYZE` runs with `analysis_limit=1000`.
* Duplicates and the two defects of the first full build (fork 167596e, refined after it): a row whose uuid is already in the table is dropped when its text is identical (a verbatim repeat in the source: 1,327,958 of the 1,328,037 collisions on the 2026-04-10 release, nearly all design-patent drawing rows repeated in 2023 to 2025) and kept under the uuid plus `~2`, `~3` when its text differs (claims without a sequence such as reissue RE31177, and three 1987 patents whose rows mix two documents); both counted per table in `_lapse_build` (`duplicates` for the dropped, `renamed` for the kept) and the dropped per file (`sources[].duplicates`). The build 20261006.3 ran with the first form of the rule, which dropped every collision (79 rows with a text of their own among them); the next text build carries them; the writer logs and compares each file's inserted rows with the parser's count and counts every table before indexing, so a silent insert failure stops the build. Before the fix a duplicate made the row-by-row fallback restart at the batch's first rowid and drop every later row of the table, and a parser slot was freed only once its process was seen dead, which could stall the load.
* `API/search_sqlite.py`: `IndexMeta` looks an index up in `main`, then in `txt`, and reads that schema's tables, FTS tables (with their `detail` option) and `_lapse_nulls`; `plain()` decompresses a zlib BLOB, used by `_convert` (responses carry plain text) and by every Python matcher (`lapse_fts_match`, `lapse_tok_wild`, `lapse_tok_range`, `lapse_lower`, `lapse_like_cs`), so `_contains`, `_begins` and the exact phrase test work on the compressed column; on an FTS table built with `detail=none` a multi-token phrase is answered by the AND of its tokens on the index plus the exact phrase test on the candidates (no column filter, which `detail=none` refuses). The total_hits memo key of a text index includes the text file's data_version.
* `search_after` over a later sort key that holds NULLs (fork 1af03aa): when the first sort key holds none, the cursor condition leads with that key's range (`k1 >= v1`, or `<=` for desc) and the OR expansion's column references carry SQLite's unary plus, so the planner walks the first key's index from the cursor and sorts only within equal first keys. Same rows, same order. Before it, the `ref_after_cursor` example on 102M claims (`claim_sequence` holds the NULLs of unnumbered claims) planned a MULTI-INDEX OR over every row past the cursor and a full sort: 33 s, a 500 at the 20 s statement limit, the one failed gate of build 20261006.3; after it 0.00 s. Any endpoint with a nullable later sort key benefits.
* `lapse_accounts/status.py`: `/api/v1/meta/health/` adds `text_data_version` (null when no text file is attached).
* `lapse_tools/compat/run_contract.py`: the four text endpoints count as applicable when the text file (`--text-db`, default `LAPSE_TEXT_PATH`) carries their index, and as the documented 501 otherwise; the `ref_after_cursor` example on `/api/v1/g_claim/` is the one this adds.
* No nested `claims` group on `/patent/`: upstream's `patents` index has none (`nested_paths` in the contract); claims are served by `/api/v1/g_claim/`, as upstream.
* Descriptions before 2005 are not loaded (checklist 1.6 names 2005 on): `/api/v1/g_detail_desc_text/` returns no row for an earlier patent, and `patent_detail_desc_length` on `/patent/` stays as it was.
* Settings: `LAPSE_TEXT_PATH`.
* Tests: `lapse_accounts/tests/test_long_text.py` (builds a text file from tiny PVGPATTXT-shaped zips with the real script: orphans and a pre-2005 description dropped, compressed text, contentless FTS rowids, both `detail` variants, nulls and meta; then the endpoints: default `f` and `s`, plain text in the response, the `ref_after_cursor` shape with its after cursor, `_text_all`, `_text_any`, `_text_phrase` on both index variants, `_contains` on the compressed column, filters and sorts, 400 on a sort by the text field, brief summaries and drawing descriptions, `text_data_version` in health, and the documented 501 once the file is gone).

## 2026-10-08 sets of ids: one criterion in the cost cap, one IN set in SQL (PatentRef checklist 2.7)

Found by running the rOpenSci `patentsview` R package's documented vignettes against https://patentref.io (gate 2.7). No upstream route, body, header or error string changes; a query that answered before answers the same rows.

* `API/lapse_cost.py`: the 5.6 weights counted every value of a list and every branch of an `_or` as a criterion, so two documented vignettes were refused with 400 "Query has too many criteria": top-assignees (`qry_funs$eq(assignee_id = <75 ids>)`, which the package sends as an `_or` of 75 `_eq`) and citation-networks (`list(patent_id = <690 ids>)`, a list value). Upstream answered both (Elasticsearch counts a terms query as one clause). Now a set of identifiers is one criterion and costs 1 plus 1 per 100 values: a list value on an id field (`{"patent_id": [...]}`, `{"_eq": {"assignee_id": [...]}}`), or an `_or` whose branches are all scalar equalities on the same id field. An id field is `patent_id`, `document_number` or any field ending in `_id`. Everything else is counted as before (64 criteria, cost 100); the 16 KB `q` cap bounds a set at about 1,500 ids.
* `API/search_sqlite.py`: `terms` on a non-text, non-date field is one `IN (...)` set (`Translator.in_set`, the same per-value rules as `eq`: coerced, deduplicated, an integral field drops a value with a decimal part), and a `bool` of only `should` clauses that are all equalities on one such field (bare or inside the same `nested` path) is merged into one `terms` first (`merge_equalities`). Before it a list of about 1,000 ids was a chain of ORs deeper than SQLite allows: a 500, "Expression tree is too large (maximum depth 1000)". Text fields and dates keep the OR form (a text match is analyzed; a partial date is a span).
* Measured on patentref-us1 against the live snapshot (a scratch instance on 127.0.0.1:8768, warm): the top-assignees request 11 ms, the citation-networks request (690 ids on `/patent/us_patent_citation/`, sorted by its key) 17 ms, 1,000 patent ids 46 ms, an `_or` of 280 nested inventor ids 109 ms, 300 CPC groups (256,990 hits) 415 ms, 400 nested assignee ids (901,963 hits) 945 ms; the first request of a fresh worker that sorts the citation table by `citation_sequence` spends about 5 s once in the NULL check of that column, as before.
* Tests: `lapse_accounts/tests/test_abuse_limits.py` (`test_cost_estimate_id_sets`, `test_id_sets_run_as_one_in_set`, `test_translator_in_set_shapes`; the 65-criteria refusal now uses 65 date ranges, since a 65-id list is a set).
* `lapse_accounts/public.py` (`superseded_versions`, `served_versions`): `superseded_versions` in `/api/v1/meta/` (and the `?v=` banner of the status endpoint and the record page, which read it) listed every READY build but the one in service, so the next build waiting for its swap (20261006.4 while 20261006.2 served) showed as superseded; our MCP server's `build_facts` printed it in the gate 2.7 transcript. Now a newer build counts only once the swap journal shows it served (a swap later rolled back keeps its banner). Test `test_superseded_versions_leave_out_the_next_build` in `lapse_accounts/tests/test_public.py`.

## 2026-10-08 weekly grants: raw names flagged `disambiguated: false` (PatentRef checklist 4.7)

The patentref runner (`lapse/grants.py`, `lapse refresh --grants`) adds every Tuesday's grants from the USPTO weekly
grant XML to copies of the files in service, for the patents the PatentsView release does not cover yet. Their
inventor, assignee and attorney rows carry the names as printed, null ids and `disambiguated = 0`; the runner adds the
column to `patents__inventors`, `patents__assignees` and `patents__attorneys` with `DEFAULT 1` (PatentsView rows read
1) and types it boolean in `_lapse_fields`. Here:

- `API/endpoints/patent_endpoint_configuration.py`: `disambiguated` (BooleanField, not required) on the inventor,
  assignee and attorney nested serializers.
- `API/search_sqlite.py` (`search`, the nested fill): the flag comes with a whole group (`f` names `inventors`) when
  it is false, and whenever `f` names `<group>.disambiguated` (true or false); a request for other subfields gets
  those alone, and a whole-group request on PatentsView rows answers what it did before the column existed. `q`
  filters on it like any boolean (`{"inventors.disambiguated": false}`). Checked on the 2026 overlay (286,939 grants)
  with this serializer: contract 31/31 and extra checks 19/19. Changed 2026-10-11 (section "group key sets" below):
  the flag comes only when `f` names it, then on every row, because a whole group with the flag on some rows only
  had two key sets.
- `lapse_accounts/public.py`: `/api/v1/meta/` has `weekly_grants` (PatentsView through, weekly grants through, weeks,
  patents, the note on names) when the served file carries the overlay; null otherwise.
- `lapse_accounts/tests/test_weekly_grants.py` (4 tests): the whole-group shape on both kinds of rows, the named flag,
  `q` on it, the default `f` unchanged, the `/meta/` block. Contract examples are unchanged (no example names the flag;
  the whole-group example reads PatentsView rows only).

## 2026-10-08 pending approval: the footer, the public status figures, the pin guard (PatentRef 1.11, 2.11, 5.2)

Branch `wave2-pending-approval`, not deployed; it goes live only with the owner's approval through `ops/deploy.sh`.

- `lapse_accounts/public.py` (`footer_lines`, `ATTRIBUTION_HEADING`): the page footer is generated from LICENSES.md
  again. The register numbers its sections ("## 5. Attribution lines") and the first pattern matched only the
  unnumbered heading, so every page showed the fixed fallback and the second attribution line never rendered (gate
  1.11, unticked by the 2026-10-08 re-audit). The heading may now carry a section number. Tests in
  `lapse_accounts/tests/test_public.py`: the real register (a verbatim copy in `lapse_accounts/tests/fixtures/LICENSES.md`,
  plus `/srv/lapse/LICENSES.md` or `PATENTREF_LICENSES` when present) yields exactly its bullets and never the
  fallback; four heading forms.
- `lapse_accounts/status.py` (`public_view`): status.json and the status page show no server paths, desk ids, host
  names, load figures, or disk and memory sizes (the 2.11 re-audit found a server path and desk ids in the keyless
  JSON). Disks and memory keep the free share and the watchdog's ok flag; watchdog checks keep ok, fails, checked,
  breach_since and last_alert without their detail text; alert lines keep time, check and state; `uptime.source` is
  the public probe repository. `collect()` keeps the full figures for tools on the box. Template
  `lapse_accounts/status.html` follows. Test `test_public_status_shows_no_paths_desk_ids_or_sizes`.
- `lapse_accounts/status.py` (`health`, `patentref_version`): `/api/v1/meta/health/` also reports the short commit of
  the patentref clone the server reads (`LAPSE_REPO_DIR`, `/srv/lapse`), re-read once a minute. The patentref CI job
  `pin-drift` (`ops/check_pins.py`) compares it and `version` with `ops/deploy.pins` every hour (gate 5.2).
- `lapse_accounts/public.py` (`ERROR_CODES`): the ERR_KEY page says a data endpoint's 403 carries no code header; the
  ERR_NOT_IMPLEMENTED page names the NBER routes and the long text served since 2026-10-08 (2.11 doc defects 7 and 3).

## 2026-10-09 pending approval: the long-text shapes that timed out (PatentRef 2.3 finding)

Branch `wave2-pending-approval`, not deployed. After the 20261006.4 swap the R package's api-changes vignette hit
three 500s on the long-text endpoints (patentref audit `ops/audits/2026-10-08_gate-2.3_swap-20261006.4-live_patentref-us1.txt`,
section C): `{"_neq": {"patent_id": ""}}` sorted asc and desc on `/api/v1/g_brf_sum_text/` (the vignette's way to find
the first and last patent with a summary), the same on `/api/v1/g_claim/`, and
`{"_contains": {"summary_text": "particular depth"}}`; each ran into the 20 s statement limit (500 ERR_ES). Upstream
answered all three: the first two with the first and last patent, the third with total_hits 0 (the published
vignette). The behavior now follows upstream where an index can serve the query, and the cost cap where none can:

- `_contains` with a needle no token can hold (a space or punctuation): a wildcard is matched against single tokens
  (Elasticsearch: single indexed terms), so such a needle matches nothing. `Translator._pattern` answers `0` without
  reading a row; before, every summary was read and decompressed to reach the same empty answer. This holds for
  every text field and returns the rows the per-row test returned (checked against every text of the test fixture).
- A query made only of negations (`_neq`, `_not`, or an `_and` of them) on a long-text table: total_hits is
  `_lapse_build.row_counts` minus the rows the negated clauses match (`LapseSQLiteSearch._complement_count`; a
  negation keeps a row unless its clause is true, so the kept rows are exactly the others; build_text.py and every
  later writer keep row_counts exact, and without it the count is the plain one). The page walks the sort key's
  index (`INDEXED BY`; on `g_claims` and `g_draw_desc_texts` the index that starts with `patent_id`), steered by a
  density estimated from sqlite_stat1 (`IndexMeta.wide`, `eq_share`, `lead_index`), since these tables carry no
  `_lapse_value_stats`. The main snapshot is untouched: `wide` is false there.
- `_contains` with a needle one token can hold, a range (`_gt`, `_gte`, `_lt`, `_lte`) or an empty `_begins` on
  `claim_text`, `summary_text`, `description_text` or `draw_desc_text` has no index to use (the long text has
  full-text indexes and no substring index; Elasticsearch answered from its term dictionary). On a table above
  `LAPSE_TEXT_SCAN_MAX_ROWS` rows (20,000: about 8 s of decompression on the descriptions, measured at 2,400 rows a
  second there, 15,000 on summaries and 146,000 on claims) it is refused before any SQL runs with the documented
  400 of the cost cap: `{"error": true}`, `X-Status-Reason-Code: ERR_Q`, and `X-Status-Reason: Query too expensive:
  _contains on claim_text reads and decompresses every row of g_claims (136,021,794 rows; the long text has full-text
  indexes, no substring index), past the statement time limit. Use _text_any, _text_all or _text_phrase on
  claim_text, or put patent_id (one value or a list of up to 1,000) in the same _and.` An equality on `patent_id`,
  `patent_zero_prefix` or the table's key in the same `_and` (a value, a list of up to 1,000, or an `_or` of
  values) bounds the scan, and such a query runs as before (`Translator.scan_guard`, `q_bool`, `_key_bound`).
- Measured on patentref-us1 with a scratch instance of this branch on 127.0.0.1:8799 (own Django DB, key and count
  cache under /tmp; read-only on the live files: snapshot 20261006.5, text 20261006.4; logs
  `/data/lapse/logs/w2v/lt_branch_20261009T024435Z/`, `lt_branch2_20261009T024809Z/`, `lt_sql_20261009T024935Z/`):
  the five requests of the finding answer 200 in 0.003 to 0.138 s (`_neq` total_hits 8,582,880 summaries and
  136,021,794 claims, first 10000000, last RE50723; the needle with a space 0 rows); `_neq` 100-row pages on all
  four endpoints in both directions 0.004 to 0.013 s, page 2 after a cursor 0.010 s; `_contains` "laser" with 1,000
  patent_ids 0.28 s on summaries, 0.39 s on claims and 0.78 s on descriptions, with the live instance's totals (47,
  44, 139); the refusals 0.003 to 0.012 s. Contract 31/31 (29 served, 2 deferred 501), extra checks 19/19, p95
  65.6 ms; pagination 10/10; quirks 9/9. The SQL of the 30 contract examples that carry a parser query is identical
  to the base's (9f49e54), 53 statements with their parameters.
- Settings: `LAPSE_TEXT_SCAN_MAX_ROWS`. `lapse_accounts/public.py` (`ERROR_CODES`): the ERR_Q page names the
  long-text refusal. `API/lapse_cost.py`: the docstring points to the translator's part of the cap.
- Tests in `lapse_accounts/tests/test_long_text.py`: `test_contains_with_a_space_or_punctuation_matches_no_token`,
  `test_scan_of_a_large_long_text_table_is_refused_unless_patent_id_narrows_it`,
  `test_neq_over_every_row_counts_from_row_counts_and_walks_the_sort_index`,
  `test_complement_count_needs_an_exact_row_count`: totals against a count over the file, rows against the per-row
  test, and the SQL each statement ran.
## 2026-10-11 pending approval: one key set per group, the flag only when named (PatentRef 2.7 and 4.7)

Found by the rOpenSci R package (`patentsview` 1.0.0) after the 2026 weekly grants went live (2026-10-09): the
vignettes examples and top-assignees stopped in `rbind()` ("numbers of columns of arguments do not match"). The
package asks for a whole group (it sends `inventors` when every field of the group is wanted) and binds the rows of
the group into one table. The 4.7 rule put `disambiguated: false` on the weekly rows of a whole group and no flag on
PatentsView rows, so one group had two key sets: 1,288 of 7,523 Microsoft patents since 2022-07-26 had 11 inventor
columns and the rest 10 (the patentref repo's `ops/audits/2026-10-11_wave2-fixes-deploy_patentref-us1.txt`
section G).

- `API/search_sqlite.py` (`_wanted`, the nested fill): which keys a row of a group carries now depends on the
  request only, never on the row. A whole group (`f` names `inventors`, or `inventors.*`) carries the upstream
  columns, without `disambiguated`, on PatentsView and weekly rows alike, so a request that does not name the flag
  answers upstream's keys byte for byte on PatentsView rows and the same keys (ids null) on weekly rows. When `f`
  names `<group>.disambiguated` (alone, with other subfields or with the whole group) every row of that group carries
  it, true on PatentsView rows and false on weekly rows. `q` on the flag is unchanged
  (`{"inventors.disambiguated": false}` finds the weekly grants).
- `lapse_accounts/tests/test_weekly_grants.py` (6 tests): `test_every_row_of_every_group_has_one_key_set` asks for
  five groups (the three flagged ones, `application`, `cpc_current`) over one PatentsView and one weekly patent in
  five shapes of `f` (whole groups, `group.*`, whole groups with the flag, subfields with the flag in some groups,
  subfields without it) and requires one key set per group; it fails on the 4.7 code (two key sets in
  `assignees`). `test_whole_group_answers_upstream_keys_on_both_kinds_of_rows` and
  `test_named_flag_on_every_row_with_the_whole_group` replace `test_whole_group_shows_the_flag_only_on_raw_rows`.
- Two stale tests fixed (the code was right in both):
  `lapse_accounts/tests/test_lapse_group.py` looked for the patentref checkout (the status engine `lapse.expiry`)
  only at a sibling directory named `lapse`, which no layout in use has (the box has `/srv/api/PatentSearch-API`
  and `/srv/lapse`), so six tests got the 503 the API rightly gives without its status engine. It now takes
  `LAPSE_REPO_DIR`, else a sibling `lapse`, `patentref` or `pr`, else `/srv/lapse`, and fails with that message when
  none holds `lapse/expiry.py`.
  `lapse_tools/tests/test_sql_shapes.py::test_count_memo_is_shared_and_version_keyed` built a stand-in searcher
  with `data_version` only; since 1.6 the memo key asks the index's schema whether the long-text version belongs in
  it, so the stand-in now answers `meta()` too, and the test checks that a long-text index is keyed by the text
  version and a main-file index is not.

## 2026-10-11 pending approval: public text without internal references, the plain sentence, the long-text version header (PatentRef 2.11 G1, G2, H)

The second independent audit of 2026-10-11 (the patentref repo's `ops/audits/2026-10-11_independent-audit-2_patentref-us1.txt`,
findings G1 and G2, and section H of `ops/audits/2026-10-11_openapi-and-caddy-fallback_patentref-us1.txt`) found internal
machinery in public answers and a status sentence that overstated its source.

- `lapse_accounts/public.py`: `/api/v1/meta/` `delta_note` reads "rows per table of the build in service (next) against the
  build it replaced (current), as the build step counted them; empty for a build that recorded no counts" (it named the
  runner's count_deltas gate). `deferred` is computed: each data set of `DEFERRABLE_SETS` (publications, cpc_classes,
  cpc_subclasses, uspc_mainclasses, wipo) that the served search file and long-text file lack (their `_lapse_indices`),
  each with the routes that answer 501 and where each patent carries the same facts; a build that adds one drops it by
  itself (it was the fixed `["publications (pre-grant set, checklist 1.5)"]`, without the four classification sets).
  The error pages: ERR_Q lists the rules as llms-full.txt section 2 does ("a sort on a text field without a keyword
  form", no q on a list endpoint, q or s on the lapse group); ERR_NOT_IMPLEMENTED points at the `deferred` list; the
  index says which codes the X-Status-Reason-Code header carries (NOT_FOUND only for a `v` that never existed on
  /api/v1/lapse/status/), as openapi.json and llms-full.txt section 5 now do.
- `API/lapse_errors.py`: the X-Status-Reason note of a 501 is public text: `pre-grant publications are deferred to a
  later build` for every pre-grant view (it said "(PatentRef checklist 1.5)"), and for the four classification lookups
  where each patent carries the same classes (`cpc_current`, `cpc_at_issue`, `uspc_at_issue`, `wipo` on /api/v1/patent/).
  The status, the body `{"error":true}` and the code header are unchanged; the reason still starts "Endpoint not
  implemented", which the contract runner checks.
- `API/lapse_errors.py` (`DataVersionMiddleware`), `API/search_sqlite.py` (`current_text_data_version`): the four
  long-text endpoints also send `X-Text-Data-Version`, the data_version of the long-text file the rows came from (the
  health route's `text_data_version`); absent when no long-text file is in service. X-Data-Version keeps one meaning
  everywhere (the search file). Additive header; bodies unchanged.
- `API/lapse_wording.py`: the `plain` templates no longer say the USPTO record shows a term ended. The record prints
  dates and events, and the term end is computed from them (35 USC 154), so the active and expired_term sentences say
  "the term end computed from the dates in the USPTO record ... is <date> (<basis>), a date that has passed" (or "still
  ahead"); the fee-lapse sentence names the maintenance-fee record and the date of its expiry event; unknown says no
  term end can be computed. A status that states a term end without a date falls back to the unknown sentence. The
  record page labels the date "Term end, computed from the record's dates".
- `lapse_accounts/templates/lapse_accounts/status.html`: the uptime tile and the watchdog note name no gate or desk.
- Tests: `test_public.py` (meta body without internal words, the computed `deferred`, the 501 reasons, the error index
  against the guide), `test_lapse_group.py` (every template, the G2 rule), `test_long_text.py` (X-Text-Data-Version on
  the four routes, absent elsewhere and without a long-text file), `test_status.py` (the page without gate or desk).

## 2026-10-11 pending approval: the wording review of the plain sentences, the term from the earliest parent, the 35 USC 156 list

The independent review of the sentence templates (the patentref repo's `ops/reviews/2026-10-11_lapse-sentence-templates_review.md`,
on its branch `wave2-pending-approval-3-rec`) asked for its wording verbatim and for the term rule under it to be right.

- `API/lapse_wording.py`: the five `TEMPLATES`, `TERM_TEXT`, `basis_text` and `reinstated_text` as the review's section 2.3
  writes them. A patent on the USPTO list of patent terms extended under 35 USC 156 gets `PTE_TEMPLATES` (the list's term
  end instead of the 156 clause) and the record page's `pte_156` gloss: builder wording added after the review, which
  needs its own review before it ships.
- `API/lapse_group.py`: the engine gets the earliest continuation, division or continuation-in-part parent date (rows of
  `patents__us_related_documents` of kind parent-doc or parent-pct-document; never a provisional or a parent grant
  document; years before 1900 dropped as malformed) and the international filing date of a 371 national stage
  (`patents__pct_data` pct_application rows with a 371 date). The 20-year term counts from the earliest of them
  (35 USC 154(a)(2), 363); the 156 list comes from the patentref checkout (`data/pte156/`). A patentref checkout that
  predates `parent_filing_date` still works (no parent date passed). `verdict_with_engine` gives the record page the
  engine record for its Basis row; `verdict` keeps its answer.
- Record page: the 37 CFR 1.378 reinstatement line only for `expired_fee_nonpayment`.
- `lapse_tools/schemas/check_patent_status.schema.json`: `basis` allows `pte_156:<days>`.
- Needs the patentref branch of the same name deployed with it (expiry.expiry_record takes `parent_filing_date`; the
  list file and lapse/pte156.py).
- On data version 20261006.5: 1,758,476 term ends move by a parent and 86,278 patents change from active to
  expired_term; 72,743 move by a 371 date; 1,112 by the 156 list (19 active to expired_term, 8 active to unknown after review 2,
  61 expired_term to active, 53 reissues from unknown); 19,415 withdrawn patents lose their term end; 143 whose term end is the as_of date itself
  read active (the patentref repo's `ops/audits/2026-10-11_lapse-wording-review-fix_patentref-us1.txt`).
- Tests (`lapse_accounts/tests/test_lapse_group.py`): every sentence of the review's section 3 byte for byte, a
  continuation fixture (parent-doc counted, parent grant document and provisional not), the 156 wording.

## 2026-10-11 pending approval: review 2 of the plain sentences, the 35 USC 156 wording

The second fresh-agent review (the patentref repo's `ops/reviews/2026-10-11_lapse-sentence-templates_review-2.md`, strings
in deploy step 0 of `handoffs/2026-10-11_0200_api-compat_public-text-kinds-and-versions_DONE.md`, branch
`wave2-pending-approval-3-rec`) read the builder's 156 wording and asked for changes, applied word for word.

- `API/lapse_wording.py`: everything from TEMPLATES to plain is the review's reference block. active says "a date not yet
  passed" (it was "still ahead", false on the term-end day itself). expired_term names the USPTO list of patent terms
  extended under 35 USC 156 and its update date ("does not name this patent"); EXPIRED_TERM_NO_LIST keeps the first
  review's clause for a server with no list file. A listed patent's sentence gives the list's original expiration date
  and its own period text ("1509 days", "5 years") and the date they add up to, plus the record's later term end when
  there is one; the list never prints that date, so no sentence says the list gives it. PTE_CONFLICT when the list and
  the record disagree on whether the term has passed (status unknown, both dates). EXPIRED_TERM_REISSUED names the listed
  reissue of a patent (7208489, reissued as RE47739). The Basis gloss of pte_156 gives the list's original date and
  period and drops the undated-disclaimer clause.
- `API/lapse_group.py`: `listed_reissues()`, a map from each listed reissue to the patent it reissued, built once per list
  file and search file from the reissues' own parent-grant-document rows (indexed lookups by _pid; 54 listed reissues);
  `record_for` adds `pte_reissue` to the engine record. The engine's new wording-only keys `record_term_end` and
  `pte_list_through` (patentref `lapse/expiry.py`) and `pte_reissue` are never in an answer.
- Needs the patentref branch of the same name (the engine change and `pte156.listed_ids()`).
- On data version 20261006.5 the 8 listed patents where the list's date has passed and the record's own term has not
  (US 7854943, 7862817, 7971333, 8008449, 8158616, 8178563, 8288539, 9572856) read unknown instead of expired_term.
- Tests: the review-2 sentences byte for byte, the reissue map and the record page of 7208489.

## 2026-10-12 pending approval: bundle 4, the fixes of independent audit 3 (B2, B4; B1 and B9 in the engine)

Independent audit 3 (the patentref repo's `ops/audits/2026-10-12_independent-audit-3_patentref-us1.txt`, section K) listed
builder fixes B1 to B9. The fork carries two; the engine fixes come with the patentref branch of the same name.

- `API/lapse_group.py` fetch_rows (B2, finding F2): a related-document row of type related-publication and kind
  parent-pct-document (grants of about 2002 to 2004 file a parent's international application this way) counts as a
  parent for the 20-year term, as continuation, division and continuation-in-part rows do. patentref
  `lapse.expiry.counts_as_term_parent` holds the same rule for the catalog. US 6459001: 2017-03-20 from PCT/FR97/00487
  filed 1997-03-20, before 2021-01-25.
- `lapse_accounts/status.py`, `status.html` (B4): the HTML status page lists the checks of the live build in plain words
  ("Checks of the live build": the USPTO files fetched; file formats unchanged; build; database integrity; row counts
  against the previous build; the upstream examples answer as upstream; the score's backtest within tolerance; the expiry
  audit of known patents). status.json keeps its keys.
- Engine (patentref `lapse/expiry.py`, B1 finding F1): a fee lapse whose grace period ran out after the computed term end
  reads expired_term, with fee_lapse kept in the basis and reinstatement_basis "35 USC 154: term ended (the term ended
  before the fee lapse)"; where the 35 USC 156 list and the record give two term ends, the later one decides. B9: the
  list row of US 7511131, printed 12/13/22025, is read as 2025-12-13.
- Recount on data version 20261006.5 (the live engine 4f691af against the branch, every live fee lapse, every patent with
  such a related-publication row and every listed patent; 3,062,612 read): 83,587 patents from expired_fee_nonpayment to
  expired_term (83,320 by the fee rule alone, 267 with the earlier parent); 4,522 term ends move (4,521 by the parent
  rule, all earlier, and US 7511131 to 2027-01-29); reinstatement_basis changes on 83,589 (83,587 to the new form, and
  US 7511131 and US 9580461 to the 37 CFR 1.378 form, reinstatement_possible false to "unknown"). No other status moves.
- The fresh-agent wording review of 2026-10-12 (the patentref repo's `ops/reviews/2026-10-12_bundle-4_wording_review.md`),
  applied word for word: the eight labels are "USPTO files fetched", "file formats unchanged", "database built",
  "database integrity", "row counts against the previous build", "the PatentsView API's example queries",
  "history-match score tested on past patents", "expiry audit of known patents"; `lapse_wording.pte_original_text` shows a
  list date read by hand with its printed cell ("2025-12-13 (printed on the list as 12/13/22025)"); the record page's
  term-end row for a patent whose list and record disagree on whether the term has passed reads "none: the dates on the
  USPTO 35 USC 156 list add up to {list date} and the record's own dates to {record date}"
  (`lapse_wording.term_end_text`). The engine gives no term end then, whatever the status, so US 9580461 serves
  expiry_date_estimated null instead of 2023-08-12: 4,523 term ends move in all, nothing else in the recount changed.
- Tests: the related-publication parent (6459001), the plain labels, 7511131's gloss, the term-end row of 9580461 and
  8158616. Needs patentref wave2-pending-approval-4.

## 2026-10-12 pending approval: bundle 5, the fix of independent audit 4 (B10)

Independent audit 4 (the patentref repo's `ops/audits/2026-10-12_independent-audit-4_patentref-us1.txt`, finding F3): the
term counted from a parent's row date even where the record contradicts it (a PCT number names the year it was filed;
a US serial number names its series, filed in known years). patentref `lapse/parents.py` holds the rule; the catalog's
term_dates step and the weekly grants parser use it too.

- `API/lapse_group.py` fetch_rows reads the parent rows whole and `_resolve_parents` applies the rule once the filing
  dates are known. A date that fits its number counts as before. A contradicted date gives way to the date another
  record gives for the same application: another row of the same patent; for a PCT number, the international filing
  date in `patents__pct_data`; for a US application number, the filing date in `patents__application` (the record of
  the patent granted on it). Both lookups scan once per number and are cached per process.
- With none, and when that parent could be the earliest, `record_for` passes `parent_unsettled` with the span the
  earliest parent lies in, and the engine gives no term end. It serves the status the record's dates give at both ends of
  the span when they agree (active, expired_term or expired_fee_nonpayment), else unknown (the coordinator's decision of
  2026-10-12). The span is the year or series years the number names, or from 1978-06-01 for a PCT number whose serial its
  office never reached in that year (`pct_limits`: lapse.parents.serial_limits of `patents__pct_data`, one streamed scan
  per process, 2 to 3 s the first time a contradicted row needs it), up to the patent's own filing.
- `API/lapse_wording.py`: the unknown sentence `UNKNOWN_PARENT_DATE`, the settled sentences `SETTLED_PARENT` and
  `SETTLED_PARENT_EXPIRED_NO_LIST`, and the record page's term-end row `TERM_END_PARENT`, with the five reasons in
  `PARENT_WHY` and the three spans in `PARENT_SPAN`.
- The bundle 5 wording review (patentref `ops/reviews/2026-10-12_bundle-5_wording_review.md`, items a to g, applied
  word for word):
  - the sentences say "PatentRef holds no other USPTO record that gives that application's filing date";
  - the settled sentences say on which dates the status holds, from `PARENT_SPAN`: the row's date and the dates the
    number allows (number_and_row), the dates the number allows (number), or any day from 1978-06-01 to the patent's
    own filing (open), in place of "whatever that application's true filing date";
  - us_before_1950 names the 1950 floor as PatentRef's, and the new reason pct_no_year covers a number that names no
    possible filing year;
  - the engine (patentref `lapse/parents.py`): a contradicted row's own date joins the span when it is a possible filing
    date, and a PCT number written with a two-digit year after 2003 names no year, so its span opens from 1978-06-01.
    US 9257499, 9092803, 9448172 and 10758485 read unknown.
- The coordinator's decision of 2026-10-12 on that rule (patentref d7bd88d): a two-digit year after 2003 names 20YY when
  the row's date falls in that year (PCT/EP04/001145 dated 2004-02-08 is the short spelling of PCT/EP2004/001145), and no
  year otherwise. The second wording review gave the second case its own reason, pct_short_year: "cannot be checked
  against that application's number, since the number is written with a two-digit year, a form in use only up to 2003"
  (US 9092803, 9257499, 9448172, 10758485); pct_no_year stays for a number that names no possible year (US 6405983). As first applied the rule also set aside 728 such rows whose date fits, and 414 of those patents read
  unknown (recount at b900264: 3,337 rows, 1,778 unsettled, 635 unknown, 880 status changes).
- Recount on data version 20261006.5 (the live engine fac25f5 against the branch, every patent with a contradicted
  parent row; patentref d7bd88d): 2,587 rows of 2,519 patents. 1,392 patents take another record's date and 91 have
  the row behind an earlier parent. 1,036 are unsettled: 813 keep a status that holds on every possible date with no
  term end (315 active, 227 expired_term, 271 expired_fee_nonpayment), 209 read unknown, and 14 withdrawn, design,
  reissued or listed patents keep their status. 2,073 term ends change (1,051 to another date, 1,022 to none). 460
  statuses change: 69 active to expired_term, 68 expired_term to active, 60 expired_fee_nonpayment to expired_term, 54
  expired_term to expired_fee_nonpayment, 82 active to unknown, 56 expired_term to unknown, 71 expired_fee_nonpayment
  to unknown.
- B11, for the record of bundle 4 above: of the 267 patents that move "with the earlier parent", 229 move because of the
  related-publication parent; the fee rule alone moves the other 38 either way (independent audit 4, check 4).
- Tests: 9527819 (PCT dated by its national stage), 9087778 (US parent dated by the granted patent's record), 6419129
  (settled expired_term in the fixture) and the four settled and unknown sentences in
  `lapse_accounts/tests/test_lapse_group.py`. Needs patentref wave2-pending-approval-5.

## 2026-10-13 pending approval: bundle 6, the fixes of independent audit 5 (B13, B14, B17)

Independent audit 5 (the patentref repo's `ops/audits/2026-10-13_independent-audit-5_patentref-us1.txt`, section M).

- B14 (F5; the coordinator's decision of 2026-10-13: nobody uses the Django admin, accounts run on Supabase):
  `lapse_accounts/root_urls.py` serves upstream's `pvapi.urls` without the routes of the admin and social namespaces, and
  `pvapi/settings/lapse_local.py` sets AUTHENTICATION_BACKENDS to Django's ModelBackend alone, without upstream's
  GoogleOAuth2. /admin/, /login/google-oauth2/, /complete/google-oauth2/ and /disconnect/google-oauth2/ answer 404 (a POST
  403 or 404), never 500, and nothing in the app can post to Google. patentref `ops/caddy/patentref.caddy` answers 404 for
  /admin*, /login, /logout, /complete and /disconnect before the app. Test: `lapse_accounts/tests/test_no_admin_or_login.py`.
- B13 (F4, F4b): no change here. `API/lapse_group.py` asks the PCT lookup for lapse.parents.pct_spellings(number), and
  patentref's lapse/parents.py now reads a number written without the slashes (PCTGB9300583, PCTGB93/00583,
  PCTUS2004012345) as the same international application and lists those spellings too, so a contradicted row written
  that way is checked against its year, and a national stage record stored that way (PCTCA02/00255 for US 7377652's
  parent) is found. Needs patentref wave2-pending-approval-6.
- The bundle 6 wording review, R1 (patentref `ops/reviews/2026-10-13_bundle-6_wording_review.md`, applied word for
  word): `API/lapse_wording.py` parent_number_text shows a PCT number a record writes without one or both slashes with
  them, split as lapse.parents reads it, the year digits as written and the serial padded to 5 or 6 digits
  (PCTGB9300583 as PCT/GB93/00583, PCTFR1001003 as PCT/FR10/01003); TERM_END_PARENT adds the record's spelling after it,
  " (written there PCTGB9300583)". A US number and a number written with both slashes read as before, with no note.
  Test: test_bundle6_review_r1_pct_numbers_shown_with_their_slashes.
- Recount on data version 20261013.1 (patentref 6608a2f against the live engine 5641ac9): 13,035 more parent rows read as
  international applications; 2,736 contradicted rows of 2,666 patents (149 more). 141 term ends change (17 to another
  date, 124 to none) and 6 statuses (4 expired_fee_nonpayment to unknown, 2 expired_term to unknown). 1,150 unsettled: 922
  hold on every possible date (314 active, 281 expired_term, 327 expired_fee_nonpayment), 213 unknown, 15 keep their
  status.
- B17, for bundle 5 above: on 20261006.5 the API serves 1,053 term ends to another date and 1,020 to none, 1,034 unsettled
  with 207 unknown, and 70, 55, 81 and 55 for the moves the count above gave as 69, 54, 82 and 56. The count keyed the
  national stage dates by one spelling per row and missed US 8243876 and 8892399, which this lookup finds.

## 2026-10-15 pending approval: the registry API process (PatentRef checklist 10.1, 10.2, 10.10, 10.11), app `lapse_registry/`

Not deployed. A second gunicorn, `patentref-registry-api` (settings `pvapi.settings.registry`, 127.0.0.1:8767 and
172.17.0.1:8767), serves `/registry/disclosures*`, `/registry/search`, `/registry/health`, `/r/<id>.json` and
`/r/<id>/file` behind the same Caddy and domain. The API process does not load the app and its URLconf, throttles and
middleware are unchanged, so no API answer changes and the API is not restarted.

| File | Change | Why |
|---|---|---|
| `lapse_registry/` | new app: views, urls, db (one psycopg 3 connection per thread as `registry_api`), core (imports `patentref_registry` from the patentref clone, `LAPSE_REPO_DIR/registry/py`) | the registry's HTTP layer; the record, bundle, PII scan and database calls live once, in the patentref repo |
| `pvapi/settings/registry.py` | new settings module: lapse_local plus the app as the only URLconf, its own body limits, `REGISTRY_*` variables | a separate process with its own app DB (`/data/registry/django.sqlite3`), so it never writes `/data/api` |
| `requirements/registry.txt` | `-r lapse.txt` plus `psycopg[binary]` | the registry venv (`/data/registry/venv`); the API venv is not touched |

Identity: the signed-in user is the `sub` of a Supabase access token checked by `lapse_accounts.supabase_jwt` (the
JWKS of the project, ES256, email confirmed), the same check the account routes use since gate 5.10. Errors keep the
account routes' shape (`{"error": true, "code", "reason"}` with `X-Status-Reason` and `X-Status-Reason-Code`). The
database refusals of the triggers (daily cap, file size, version chain) map to 429, 413, 409 and 403. A database that
cannot be reached answers 503 with `Retry-After: 30` (gate 5.15). Files are always served as downloads
(`Content-Disposition: attachment`, `application/octet-stream` unless the type is on a short safe list, `nosniff`,
`Content-Security-Policy: sandbox`). The receipt and sealed-copy routes answer 501 until gates 10.3, 10.4 and 5.14.
Tests: `LAPSE_REPO_DIR=<patentref checkout> python -m pytest lapse_registry/tests -q -p no:cacheprovider` against a
throwaway local Postgres 16 and a stand-in JWKS.

## 2026-10-15 pending approval: the registry's keys route and its Supabase outage behavior (PatentRef checklist 5.14, 5.15)

Not deployed; on branch `wave3-keys` on top of `wave3-registry`. Only the registry process (`pvapi.settings.registry`)
changes; the API process loads none of it.

| File | Change | Why |
|---|---|---|
| `lapse_registry/urls.py`, `views.py` | `GET /registry/.well-known/jwks.json`: the receipt signing keys of `registry_crypto` (the patentref repo), retired keys included, with `nbf`, `exp` and `retired_at`; `application/jwk-set+json`, `Cache-Control: public, max-age=300`, `Access-Control-Allow-Origin: *`; 501 "Signing is not available yet." while no keyring is set up | 5.14: a receipt verifies against the published keys for as long as they are published |
| `lapse_registry/readcache.py` (new), `views.py` | a local read cache (SQLite, `REGISTRY_READ_CACHE`, `/data/registry/read_cache.sqlite3`): anonymous reads the database answers are written through; during an outage `/r/<id>.json`, `/registry/disclosures/<id>`, its proof and file, `/registry/search` (every word in the title and abstract) and the sitemap answer from it with `X-Registry-Source: cache` and `Age`; what it does not hold answers 503 with `Retry-After: 30`; a live 404 forgets the copy | 5.15: during a Supabase outage the registry serves reads from cache and writes return 503 |
| `lapse_registry/management/commands/registry_cache_warm.py` (new) | copies every visible record, its proof, its file and the sitemap, and forgets records the database no longer shows (takedowns); run every 10 minutes by `patentref-registry-cache.timer` (patentref `ops/registry/`) | a record nobody read lately is still there in an outage |
| `lapse_registry/db.py` | the first failure (a connect timeout, or an established connection that stops answering: `tcp_user_timeout` 5 s and keepalives) marks the database down for the process; every request then fails at once, and a background thread tries every `REGISTRY_DB_RETRY_SECONDS` (5) until it connects | no request waits on a database that does not answer |
| `lapse_registry/views.py` | `/registry/health`: `keys` is `absent`, `uninitialized` or `present`; `read_cache` gives the records held and the newest copy's age | the watchdog's `registry_db` check and the operator |
| `pvapi/settings/registry.py` | `REGISTRY_READ_CACHE`, `REGISTRY_READ_CACHE_FILE_MAX`, `REGISTRY_DB_RETRY_SECONDS`; documents `REGISTRY_KEYS_DIR` | |

Tests: `lapse_registry/tests/test_registry_outage.py` (reads from the cache, writes 503, fail fast, the warm job,
takedowns, the JWKS route); the namespace test of the drill is in the patentref repo (`tests/ops/test_supabase_drill.sh`).
`test_registry_api.py`'s health test now clears the outage mark after its own outage and accepts `keys: uninitialized`.

## 2026-10-19 pending approval: bundle 9, the status figures without the documented 501s and the service's own checks (independent audit 7, B22); the record page's family block (PatentRef checklist 1.9)

Not deployed; on branch `wave3-bundle9` (sqlite-backend 3f15075, then wave3-ops8-family 5c60759, then this). No migration, no
new setting the box must set.

| File | Change | Why |
|---|---|---|
| `API/lapse_errors.py` | `DEFERRED_ROUTES` (the first path segments under `/api/v1/` whose views read an index of `DEFERRED_INDICES`: publication, the four pg_* text routes, cpc_class, cpc_subclass, uspc_mainclass, wipo, nber_category, nber_subcategory) and `is_deferred_route(path)` | a 501 there is the documented answer, not a fault |
| `lapse_accounts/status.py` | `request_figures`: a 501 on a deferred route counts as `not_served`, not in `server_errors`; the rows sent with the service's own key are left out of every API figure (counts, rates, latency) and counted as `own_requests`. `own_key_prefixes()`: the prefix of the key in the file `LAPSE_API_KEY_FILE` names in the API's environment (`/data/api/test_api_key.txt` on the box, the key of the daily contract run, the deploy's live checks and the operator's suites), read once per 10 minutes per worker, the key itself not kept; `settings.LAPSE_OWN_KEY_FILES` overrides the files | independent audit 7 found the 24-hour 5xx figure at 7.05 percent (38 of 539), every one of the 38 the documented 501s of the deferred endpoints or the contract run's deliberate 500s (prefix and wildcard operators on numeric fields answer 500 ERR_ES as upstream did), all sent with that key |
| `lapse_accounts/templates/lapse_accounts/status.html` | the table gains "Not served (documented 501)" and "The service's own checks (not in the figures above)"; the sentence above it says what each means, in public words | |
| `API/lapse_family.py`, `API/lapse_views.py`, `record.html` (5c60759) | the record page `/p/<id>` shows the patent's family outside the US from the catalog's tables family_us, family_pub and family_meta when the catalog in service has them, with the Global Dossier link and the credit line; none before the first refresh build that carries them | checklist 1.9 |

The request log is unchanged (no new column): the key prefix it already keeps identifies the service's own requests. The
user agent the contract runner sends (`lapse-contract-runner`) is in upstream's usage_log only, so it is not used.
Tests: `lapse_accounts/tests/test_status.py` (the two counts apart, the key file read, the route list against
`API/urls.py`, the page and status.json without a key prefix), `lapse_accounts/tests/test_family.py`.

## 2026-10-20 pending approval: the rules layer on REST (PatentRef checklist 11.3), `rules_version` in the build facts

Not deployed; on branch `wave4-rules` (sqlite-backend d8faf60, then this). No migration, no new setting the box must set: the
rows and the engine come from the patentref clone (LAPSE_REPO_DIR, /srv/lapse on the box), which needs `lapse/rules.py` and
`rules/` (patentref branch `wave4-rules`).

| File | Change | Why |
|---|---|---|
| `API/lapse_rules.py` | `RulesView`, one route per tool: `GET /api/v1/rules/` (rules_index), `rep_required`, `fee_schedule`, `route_windows`, `pph_routes`, `ai_use_statement_required`, `grace_period`, `changelog` under `/api/v1/rules/`; the answer is `lapse.rules.call(tool, query)` from the patentref clone, with `X-Rules-Version` and max-age 300 | the engine checks the parameters (an application number, a patent number or a priority date is refused by name), runs the wording check and serves the MCP tools too, so the two cannot drift |
| `lapse_accounts/root_urls.py` | the eight routes, before upstream's; keyed and throttled like `/api/v1/lapse/*` and counted toward the monthly allowance | a rules call is a data call (gate 11.6 counts metered rules calls) |
| `lapse_accounts/public.py` | `GET /api/v1/meta/` gains `rules_version` (null when the dataset cannot be read) | the scaffold's build facts name the rules version |

Errors keep the upstream shape: 400 `{"error": true}` with `X-Status-Reason` and `X-Status-Reason-Code: ERR_Q` for a refused
parameter; 503 ERR_ES when the engine or the dataset cannot be read; 500 ERR_ES when a row fails the wording check. Tests:
`lapse_accounts/tests/test_rules.py` (every route against the repo's `rules/response.schema.json` and `rules/schema.json`, the
banned strings, the refusals, problem details, 503, the meta field, the monthly count).

## 2026-10-20 pending approval: the legal pages, one page skeleton, one-click unsubscribe and bounce suppression (PatentRef checklist 5.11, 5.12, 5.16, 7.6)

Not deployed; on branch `wave4-trust` (from wave4-rules 5a2789e, which deploys first). It goes live only through `C:\anitw\trust_deploy.ps1`
after the owner approves the legal documents. No migration. New settings, all with defaults that fit the box:
`LAPSE_LEGAL_DIR` (`<LAPSE_REPO_DIR>/docs/legal`), `LAPSE_EMAIL_DB` (`<LAPSE_DATA_DIR>/email.sqlite3`, created on first use),
`LAPSE_PUBLIC_BASE` (`https://patentref.io`), `LAPSE_RESEND_WEBHOOK_SECRET_FILE` (`/data/lapse/secrets/resend_webhook_secret.txt`,
read on every request; absent until the owner installs it, and the webhook answers 503 until then).

| File | Change | Why |
|---|---|---|
| `lapse_accounts/templates/lapse_accounts/base.html`, `_base.css`, `_tokens.css` | new: the one skeleton (header with the data version and as-of, main, the footer from LICENSES.md with the same links on every page, Terms, Privacy, Acceptable use and DMCA among them); `_tokens.css` is a byte copy of the patentref registry's `src/app/tokens.css` | skill page-template and css-tokens; checklist 7.6 asks for every page template to pass axe |
| `signup.html`, `status.html`, `record.html` | extend `base.html`; their own rules stay in their css block. Fixes from the axe check: the scrolling tables are focusable regions with a name, the status table's corner cell is a header, the sign-up tab panels are divs around the forms (a form cannot carry role tabpanel), footer links are at least 24 px high | WCAG 2.2 AA |
| `lapse_accounts/legal.py`, `legal.html`, `legal_index.html` | new: `/docs/legal/`, `/docs/legal/<name>` and `/docs/legal/<name>.md` for terms, privacy, acceptable-use, dmca and processors, read on every request from the patentref clone's `docs/legal/`; a small Markdown converter that changes markup only (a test checks every character of the text survives) | checklist 5.11 and 5.12 |
| `lapse_accounts/mail.py`, `unsubscribe.html` | new: `prepare()` (refuses suppressed and unsubscribed addresses, adds List-Unsubscribe and List-Unsubscribe-Post), `GET /u/<token>` (a page with one button), `POST /u/<token>` (RFC 8058 one-click, no login), `POST /api/v1/meta/email/events/` (Resend's Svix-signed webhook: hard bounces and complaints suppress at once, 3 soft bounces in 7 days suppress, suppression.added mirrors Resend's list) | checklist 5.16 |
| `lapse_accounts/root_urls.py`, `urls.py`, `pvapi/settings/lapse_local.py` | the routes and the four settings | |
| `lapse_tools/a11y/` | `render_pages.py` (every page template rendered to files with the test settings) and `axe_check.js` (axe-core 4.10.3 in headless Chrome, WCAG 2.0 to 2.2 A and AA plus best practices, light and dark, 1280 and 320 px, no sideways scroll) | the 7.6 exit check, repeatable |

Today nothing in the stack calls `prepare()`: the only mail is Supabase Auth's, through Resend's SMTP relay, and Resend's
own suppression list covers it. Tests: `lapse_accounts/tests/test_legal_pages.py`, `lapse_accounts/tests/test_mail.py`.

## 2026-10-20 pending approval: the assignee name as printed on the grant (PatentRef 1.10.0, the finding of gate 1.2)

Not deployed; on branch `wave4-assignee` (from wave4-registry2 af677bb, which deploys first). It goes live only through
`C:\anitw\assignee_deploy.ps1` (reloads only, no migration). The owner's hand check of 50 random patents against Google
Patents found 47 matches; the three others (7437596, 6859933, D665494) carry PatentsView's disambiguated organization, one
label for a whole cluster (SAMSUNG DISPLAY CO., LTD. names 174,536 patents back to 1984), where the grant prints another
name (Siemens Building Technologies, Inc.; Samsung Electronics, Co., Ltd.; ResMed Limited, each read on the USPTO grant
PDF, field 73). The disambiguated fields stay exactly as they are; the names as printed come beside them.

| File | Change | Why |
|---|---|---|
| `lapse_tools/build_sample.py` | stages `g_assignee_not_disambiguated` (table `asr`, key `(patent_id, assignee_sequence)`, a repeated key keeps its first row) and joins it into `patents__assignees` and the `assignees` records as `raw_assignee_individual_name_first`, `raw_assignee_individual_name_last`, `raw_assignee_organization`, after the upstream columns; the record takes the names printed on its most recent patent, the patent its other names come from; `_lapse_fields` types them keyword; no index, trigram table or value stats; row counts unchanged | the release of 2026-04-10: 8,751,310 rows in each assignee file, every key in both, none repeated, the same assignee_id on every joined row; the printed organization differs in text from the disambiguated one on 4,006,974 rows (mostly case and punctuation) |
| `API/search_sqlite.py` | `PRINTED_FIELDS`, `ADDED_FIELDS`: a whole group (`assignees`, `assignees.*`) leaves them out like `disambiguated`; f naming one returns it on every row; on a file built before them the keys come back null (`IndexMeta.absent`, selected as NULL); q or s on one answers 400 ERR_Q "Invalid field: <field> is returned with f only; it cannot be queried or sorted in this version" | the default answers and the contract stay upstream's; nothing indexes the new columns |
| `API/endpoints/patent_endpoint_configuration.py`, `assignee_endpoint_configuration.py` | the three CharFields on the assignee nested serializer and on the assignee record, not in any default f | |
| `lapse_tools/compat/run_contract.py` | four extra checks: the printed name with f only on /patent/ and on /assignee/, a whole group without it, q on it answers 400 | they hold on a file with or without the columns |

The names come from the bulk file the refresh runner fetches from the USPTO Open Data Portal (PVGPATDIS); the patentref
side adds it to the build inputs and its header to the format tripwire, and the weekly grant overlay copies a week's names
as printed into the same columns. The first build after the deploy loads it; until then f naming them answers null.
Tests: `lapse_tools/tests/test_printed_names.py` (a build from five small zips), `lapse_accounts/tests/test_printed_names.py`
(both endpoints, on a file with and without the columns).

## 2026-10-22 pending approval: the key sign-up asks for the terms (PatentRef checklist 5.11, independent audit 9)

Not deployed; on branch `wave4-trust-beta3` (from sqlite-backend e07e465). It goes live only through
`C:\anitw\trust_beta3_deploy.ps1`, with the beta-3 legal text. One migration, `lapse_accounts/0003_accountkey_terms`: two
nullable columns on the key records (SQLite ALTER TABLE ADD COLUMN, no table rewrite, no default), applied by the deploy's
usual migrate step. New setting `LAPSE_TERMS_VERSION` (default `beta-2`, the version of the registry's terms gate and of
`docs/legal/terms.md`).

| File | Change | Why |
|---|---|---|
| `lapse_accounts/models.py`, `migrations/0003_accountkey_terms.py` | `AccountKey.terms_version`, `AccountKey.terms_accepted_at` (null on keys minted before) | the accepted version and the time, with the key's record |
| `lapse_accounts/views.py` | POST /api/v1/meta/keys/ mints or rotates only when the current terms are accepted: `{"terms_version": "<current>"}` in the body (the box), or the account's Supabase user metadata names that version (the registry's sign-up and this page's sign-up set it), or the account's last key record does; otherwise 403 with `X-Status-Reason-Code: ERR_TERMS` and a body naming the version and the three links. A create while a key is active still returns that key's record (nothing is minted). GET lists each key's `terms_version` | audit 9: the key page minted a key with no terms box |
| `signup.html` | a required box with the Terms of Service, Privacy Policy and Acceptable Use Policy links in the sign-up form (sent to Supabase as `terms_version` and `terms_accepted_at` in the user metadata, as the registry does) and above the key buttons (sent with every mint and rotation) | |
| `lapse_accounts/public.py` | `ERR_TERMS` in the error index (`/docs/errors/ERR_TERMS`) and in the header note | |
| `lapse_tools/a11y/render_pages.py` | the sign-up page also as a signed-in account sees it (the key box; a key shown) | the box is checked by axe too |

Keys minted before the gate keep working on every path; only a new mint or a rotation asks. Tests:
`lapse_accounts/tests/test_terms_gate.py` (a direct POST without the box mints nothing, whatever the body; the box mints
and stores the version and time; acceptance at sign-up counts, an older version does not; old keys keep working and a
refused rotation leaves the old key active; the page markup; the version equals the "Version:" line of terms.md). The
other account tests mint with the box.

## 2026-10-24 pending approval: the notebook path patent/otherreference and the size limits on the error page (PatentRef 1.13.0)

Not deployed; on branch `wave4-docs71` (from sqlite-backend 334d724). It goes live only through
`C:\anitw\docs71_deploy.ps1` (reloads only, no migration), after wave 4 O. The outside run of the PatentsView code examples
notebook (`PatentSearch/0-patentsearch-api-demo.ipynb`, last changed 2024-12-11) against PatentRef found its endpoint table's
`api/v1/patent/otherreference` answering 404. Upstream's release notes for 2.2.0 (`docs/blog/2024-11-06-2.2-release.md`)
say the path was `api/v1/patent/otherreference` before that release and became `api/v1/patent/other_reference`; the
notebook was not updated.

| File | Change | Why |
|---|---|---|
| `API/urls.py` | `re_path("patent/otherreference/?$", OtherReferenceList.as_view())` beside the other_reference route: the same view, so the same answer, GET and POST, with or without the trailing slash. The first URL route PatentRef adds to upstream's list; every upstream route is unchanged | the notebook as written runs every cell of its endpoint table |
| `lapse_accounts/public.py` | `/docs/errors/ERR_Q`: "q over 16 KB (16,384 bytes) in a POST body" in place of "q over 16 KB or a body over 64 KB", and the two limits that answer before the API, with no X-Status-Reason-Code: a body over 64,000 bytes answers 413 with an empty body (Caddy's `request_body max_size 64KB`, which counts 64KB as 64,000 bytes), and a GET request line over 4,094 bytes answers 400 with gunicorn's HTML page | measured 2026-10-24 on https://patentref.io: 64,000 bytes reach the API, 64,001 and 65,536 answer 413 from Caddy with or without a key, a 4,110-byte GET request line answers gunicorn's 400. The app's own cap (`LAPSE_MAX_BODY`, 65,536) stays as the backstop behind Caddy; no public request reaches it |

Tests: `lapse_accounts/tests/test_docs71.py` (the alias resolves to the same view and answers the same body; raw JSON in a
GET query string and a "+" read as a space; the trailing-slash rule; numeric strings on a number field; exact country
codes; the inventor link beside inventor_id; disambiguated only when named; nested rows in source order; the app's body
cap above the edge's and the error page's wording).

## 2026-10-25 pending approval: the sign-up source count, the waitlist, the legal notice (PatentRef 1.14.0, wave 4 Q1)

Not deployed; on branch `wave4-Q1` (from sqlite-backend 3508fbf). One migration (`lapse_accounts/0004_signupsource`, a new
table only), then a worker reload; no restart, and no setting needs env.sh (every default is what the box runs). What
collects anything new waits for Privacy Policy beta-4 (patentref `docs/legal/privacy.md`) to be the served text and in
force (`legal.in_force`): posted ahead, the code switches itself on at its effective date.

- The sign-up source count (`lapse_accounts/sources.py`, model `SignupSource`): the sign-up page reads utm_source from its
  own address (1 to 32 letters, digits and hyphens, else dropped), carries it through the confirmation link
  (emailRedirectTo) and sends it as "source" with the first key; POST /api/v1/meta/keys/ adds one to the row (ISO week,
  code) when it creates a key, after the key's transaction, so a failing count never fails a sign-up. Nothing on the
  key, the account or Supabase. `manage.py signup_sources [--weeks N] [--json]` prints the weekly table.
- The waitlist (`lapse_accounts/waitlist.py`, pages `waitlist.html` and `waitlist_confirm.html`, routes /waitlist/ and
  /waitlist/confirm/<token>): one form (email and three choices), double opt-in (a GET of the link shows a button, a POST
  confirms), its own SQLite file (`LAPSE_WAITLIST_DB`, default /data/api/waitlist.sqlite3) apart from the account
  database, mail through the Resend relay the registry outbox uses (settings read at send time from
  `LAPSE_MAIL_ENV_FILE`, default /data/registry/mail.env), RFC 8058 headers on every message (kind `waitlist` in
  `mail.KINDS`; the one-click POST also deletes the row), disposable domains refused, 5 posts an hour per client address
  and 200 a day per email domain, a honeypot field. Mail: the confirmation (at most once in 10 minutes and 3 times a UTC
  day per address), one opening notice per topic, at most one other notice (`manage.py waitlist open|notice`, dry runs
  unless --send). Retention (`manage.py waitlist purge`, daily from the patentref timer and at every post): unconfirmed
  after 7 days, a choice 30 days after its topic opened, the caps' counters after their window, the mail state's
  waitlist tokens of addresses no longer listed.
- The legal notice: `legal.upcoming()` lists documents posted ahead of their effective date; the status page shows them
  ("Coming change", with the document's "What is new in <version>:" paragraph), and `manage.py legal_notice <doc>
  [--send]` mails the notice once to every API key account address (no unsubscribe link: a notice the terms require).
- The unsubscribe page's fallback address is hello@patentref.io.

Tests: `lapse_accounts/tests/test_signup_source.py`, `test_waitlist.py`, `test_policy_notice.py`. The a11y renderer
(`lapse_tools/a11y/render_pages.py`) also writes the waitlist pages in each state.

## 2026-10-25 pending approval: /swagger-ui/ pinned with SRI and a CSP; registry publishing not open to outside accounts (PatentRef 1.15.0, lane Q2)

Not deployed; on branch `wave4-Q2` (from sqlite-backend 3508fbf). It goes live with a worker reload of patentref-api and
the registry install (ops/registry/install.sh in the patentref repo, which restarts only the registry's own units). Two
findings of the 2026-10-25 fact check and the gate 7.6 run:

| File | Change | Why |
|---|---|---|
| `lapse_accounts/swagger.py` | new: `/swagger-ui/` answered by PatentRef's page: Swagger UI 5.32.15 from unpkg, each file with Subresource Integrity (SHA-384 of the file in the npm tarball, whose sha512 matches the registry), the spec `/openapi.json`, a Content-Security-Policy (`default-src 'none'`; the two pinned files, the one inline script by its SHA-256, `connect-src 'self'`, `img-src 'self' data:`, no `unsafe-inline`), GET and HEAD, no CSRF token or cookie, a `main` landmark | upstream's template loaded `swagger-ui-dist@3` and the hierarchical-tags plugin with no version, sent no CSP and read `/static/openapi.json`, which this server never served (the page showed an error). Upstream served the path (its docs link https://search.patentsview.org/swagger-ui/), so the path stays. Swagger UI 3 cannot read OpenAPI 3.1 |
| `lapse_accounts/root_urls.py` | the route `swagger-ui/` to the view above; upstream's own `swagger-ui` pattern is left out of the list | one answer for the path; `templates/swagger-ui.html` and `pvapi/urls.py` are unchanged |
| `lapse_registry/views.py` | `may_publish(claims)`: until `REGISTRY_OPEN` is on, only the accounts named in `REGISTRY_PUBLISHERS` (Supabase user ids or confirmed email addresses, without case) may publish or run the preflight; others get 403 `ERR_NOT_OPEN`, "The registry is not open to outside records yet.", after the 401 checks and before anything is read or stored. `GET /registry/disclosures/terms` adds `may_publish` | the registry is not open to outside records (the terms; the first outside record waits for the entity and counsel), and nothing enforced it: any confirmed account outside the disposable domains could publish |
| `pvapi/settings/registry.py` | `REGISTRY_OPEN` (default 0) and `REGISTRY_PUBLISHERS` (default empty) from the environment | closed unless the box's api.env names an account |
| `lapse_registry/tests/conftest.py` | the existing registry tests run with `REGISTRY_OPEN=1` | they publish from throwaway accounts; the new file tests the closed default |

Tests: `lapse_accounts/tests/test_swagger_ui.py` (pinned URLs and SRI, the CSP's hash equals the inline script's, nothing
unpinned or unsafe, the spec URL, no cookie, GET and HEAD, the 301 without the slash; with PATENTREF_NET_TESTS=1 the SRI
values against the files unpkg serves) and `lapse_registry/tests/test_registry_not_open.py` (the closed default, 403
ERR_NOT_OPEN with nothing stored, may_publish on the terms route, a named account by id and by email, REGISTRY_OPEN).

## 2026-10-25 pending approval: release wave4-Q, both lanes in one release, the legal dates from the deploy

Not deployed; branch `wave4-Q` (from sqlite-backend 3508fbf): wave4-Q1 merged as PatentRef 1.14.0, wave4-Q2 on top as
1.15.0 (the two sections above). Conflicts: `lapse_accounts/root_urls.py` keeps both lanes' routes (/waitlist/ and
/waitlist/confirm/<token>, /swagger-ui/ with upstream's pattern left out). No new migration; a worker reload.

- The posted date of a legal text comes from the deploy (`lapse_accounts/legal.py`, `posting`, `stamp`, `unstamp`): a
  version posted ahead writes `{{posted}}` and `{{effective}}` in patentref's docs/legal (Privacy Policy and processor
  register beta-4 do), and `read_doc` fills them in on every request from `LAPSE_LEGAL_POSTED_FILE` (default
  /data/api/legal_posted.json, `{doc: {version: "YYYY-MM-DD"}}`), the effective date `NOTICE_DAYS` (14) after the posted
  one. Until the deploy has recorded a day the text shows today and an effective date 14 days ahead, so `in_force` stays
  false and the waitlist and the sign-up count wait. `manage.py legal_posted [--stamp] [--unstamp DOC VERSION] [--json]`
  shows or records the days (a recorded day never moves; patentref `ops/deploy_release.sh` runs `--stamp` after the
  release passes its checks); its last line is LEGAL POSTED: PASS or WAITING. A document with written dates is served
  as before.
- `manage.py legal_notice` refuses a version whose posted day is not recorded yet, so the mail never names a date that
  could still move. `legal.upcoming()` adds `posted` and `stamped`.

Tests: `lapse_accounts/tests/test_legal_posted.py` (unrecorded: today and 14 days ahead, never in force, nothing
written; recorded once, never moved, in force 14 days later, a new version its own day, unstamp; the pages, the .md twin
and the status page; the command; the notice waits; with LAPSE_REPO_DIR, the repo's beta-4 texts carry the tokens and
open the waitlist 14 days after the recorded day).

## 2026-10-25 pending approval: the app's body cap at the edge's 64,000 bytes (gate 5.6, found by the docs71 deploy)

Not deployed; on branch `wave4-wkfix` (from sqlite-backend 3508fbf). The docs71 deploy's check from outside the box
(2026-10-25 05:41 UTC) sent a keyless 64,001-byte POST to https://patentref.io/api/v1/patent/ and got 403 with no Server
header, the app's answer; the same request from the box got Caddy's 413. Caddy's `max_size 64KB` counts 64,000 bytes, and
the app's `LAPSE_MAX_BODY` was 65,536, so a body of 64,001 to 65,536 bytes passed the app's size check undrained and the
view answered 403 without reading it. From a client far from the box that 403 reached Caddy before byte 64,001 did: the
caller saw 403 where the docs say 413, and Caddy's limit can then trip while that answer is written, the race that
killed Caddy five times in the gate 5.6 run (`drain()` exists to prevent it).

| File | Change | Why |
|---|---|---|
| `pvapi/settings/lapse_local.py` | `LAPSE_MAX_BODY` (and with it `DATA_UPLOAD_MAX_MEMORY_SIZE`) 64,000 in place of 65,536 | the edge's figure: every body Caddy refuses is now one the app drains before it answers, so the edge's 413 is what every caller sees, near or far |
| `lapse_accounts/abuse.py` | the same default where the middleware reads the setting; the docstring names the figure | the setting and its fallback agree |

A body of exactly 64,000 bytes still reaches the API (a keyed one is answered, a keyless one gets the view's 403). An env
override of `LAPSE_MAX_BODY` on the box would undo this: `/data/api/env.sh` has none (checked 2026-10-25).

Tests: `lapse_accounts/tests/test_docs71.py` `test_the_app_body_cap_is_the_edge_cap` (the cap is 64,000; a keyed 64,000-byte
body is answered and 64,001 is 400 ERR_Q; a keyless 64,001-byte body is drained before the answer, 64,000 is not).

## 2026-10-26 pending approval: release wave4-R, the gate 7.6 pages and the body cap (PatentRef 1.16.0)

Not deployed; branch `wave4-R` (from `wave4-Q` 20a7b2a, release Q): `wave4-P3` (64886b8, the live axe run of 2026-10-23)
and `wave4-wkfix` (eeaddd5, the section above) merged. No migration; a worker reload of patentref-api. Conflicts:
`lapse_tools/a11y/render_pages.py` (Q1's waitlist pages and P3's error pages for a browser, both kept) and this file.

| File | Change | Why |
|---|---|---|
| `lapse_accounts/templates/lapse_accounts/record.html` | the record's JSON block wraps (`white-space: pre-wrap`, as on the docs and sign-up pages) | at 320 px it scrolled sideways, a scroll region no keyboard reaches (axe scrollable-region-focusable, serious) on /p/10000000, /p/12751345 and /p/6671888 |
| `API/lapse_views.py`, `lapse_accounts/templates/lapse_accounts/page_error.html` | /p/<id> without a record (a number it cannot read, an unknown number, an unknown v, the status engine down, a page the wording check held back) answers a page in the frame of every page, with the same status codes; the wording check's reason goes to the log, not the page | the plain-text answers had no language and no title in a browser (axe html-has-lang and document-title, serious) |
| `lapse_accounts/public.py`, `lapse_accounts/templates/lapse_accounts/errors.html` | /docs/errors/ and /docs/errors/<CODE>: a client whose Accept prefers text/html gets the same text as a page; every other client (no Accept, */*, text/plain) the plain text byte for byte; `Vary: Accept` on both | the same two findings on the error index, which API clients read as plain text |
| `lapse_tools/a11y/render_pages.py` | renders the record's real JSON form, the error index for a browser and the record's not-found page | the local axe run used a one-line sample and could not see the sideways scroll |

Tests: `lapse_accounts/tests/test_public.py` and `test_lapse_group.py` (the pages, the plain text byte for byte, Vary),
`test_docs71.py` (the body cap); `lapse_tools/a11y/axe_check.js` on the rendered pages, 0 serious and 0 critical.

## 2026-10-27 pending approval: release wave4-S, the home page and the keyless demo (PatentRef 1.17.0)

Not deployed; branch `wave4-S` from `sqlite-backend` 8d8b927 (release R, in service). No migration (the demo's counters are
rows of `lapse_accounts_windowcount`, the throttles' table); a worker reload of patentref-api. The patentref repo's
`wave4-S` drops the site file's `redir / /docs/`, so / reaches this app.

| File | Change | Why |
|---|---|---|
| `lapse_accounts/demo.py`, `lapse_accounts/templates/lapse_accounts/home.html` | GET / is the home page: what PatentRef is in two sentences, the base URL in R and in Python (three lines each), the free key, links to the docs, the demo, the status page, the snapshot and the waitlist; no script; upstream's redirect of / to /docs/ is left out of the routes (`root_urls._not_root`) | the public beta needs a front page a person can read in one screen (the marketing plan's spec 3) |
| `lapse_accounts/demo.py`, `lapse_accounts/templates/lapse_accounts/try.html` | GET /try/ lists four fixed requests (`EXAMPLES`) as curl with the placeholder YOUR_KEY; GET /try/<name>/ runs one through the API's own view, in process, with a request built by the demo (no X-Api-Key, no Authorization, no cookie, Accept: application/json), the view's permission and throttles off, and shows the status, X-Data-Version and the JSON body; a request with a key, an Authorization header or any query string answers 400 and runs nothing; an unknown name 404 | a demo people can try without a sign-up (spec 10), that can never be used as a keyless API or charged to an account |
| `lapse_accounts/demo.py` | the allowance: `LAPSE_DEMO_PER_HOUR` runs a clock hour per client address (20) and `LAPSE_DEMO_PER_DAY` a UTC day for everyone (2,000), on `ratelimit.bump`, the address from `abuse.client_ip`; above either 429 with Retry-After (a run refused by the day's cap takes nothing from its address); every run deletes the demo's ended windows | the Privacy Policy's usage data paragraph (time, path, status and client IP address of every API request, for per-address limits and abuse prevention) covers the count; an address is kept at most until its hour ends |
| `lapse_accounts/templates/lapse_accounts/base.html` | the name in the header links to / (a page may still name its own: the status page links to itself) | before, it linked to the sign-up page, as there was no home page |
| `lapse_tools/a11y/render_pages.py` | renders the home page, the demo's list, a run with a long answer and the four refusals | the local axe run covers the new pages |

Tests: `lapse_accounts/tests/test_home_try.py` (13: the home page, the 302 gone, the list holds only the fixed requests and no
field, a run's body equals a keyed client's byte for byte, no key or Authorization reaches the view and no month is counted,
no parameters, the limit per address, the day's limit for everyone, the ended windows deleted, the headers of the other pages,
the privacy line); `lapse_tools/a11y/axe_check.js` on the 34 rendered pages, 0 findings.

## 2026-10-27 pending approval: release wave4-T, the build facts name the version in service (PatentRef 1.18.0)

Not deployed; branch `wave4-T` from `sqlite-backend` aa4968d (release S, in service). No migration; a worker reload of
patentref-api. On 2026-10-27 a reader saw data_version 20261020.2 in GET /api/v1/meta/ at 14:05 UTC while the API's
X-Data-Version said 20261027.1 (the weekly grants swap of 06:56 UTC). The box's request log holds no request for
/api/v1/meta/ between 11:22 and 15:13 UTC, and all eight workers started at 07:36 UTC, after the swap, so the API did not
give that answer: a cache on the way kept a copy from before the swap, which "public, max-age=60" allowed. Looking for it
found one answer that could name the file before a swap: an answer whose view reads no search file took the version of the
connection its thread still held.

| File | Change | Why |
|---|---|---|
| `lapse_accounts/public.py` | GET /api/v1/meta/ answers `Cache-Control: no-cache` (`META_CACHE`), was `public, max-age=60` | the build facts change at every swap; a cache must ask the API before it reuses them |
| `API/search_sqlite.py`, `API/lapse_errors.py` | `begin_request()` and `request_used_search()`: DataVersionMiddleware marks each request, `connection()` marks a read; a response whose view read no search file (403 without a key, the account endpoints, the pages) names the file the configured path resolves to now | before, it named the connection the thread kept from an earlier request, which after a swap without a worker reload was the file before the swap; a response that read the file still names its own connection (gate 4.3) |

Tests: `lapse_accounts/tests/test_meta_version.py` (5: meta's data_version and header equal a data answer's and a keyless
403's across a swap and a rollback with no reload; a 403 after a swap names the new file (fails before the change); a data
answer keeps its own file when the symlink moves mid-request; meta's no-cache; health agrees); `test_public.py` expects
no-cache.

## 2026-10-28 pending approval: release wave4-W, /swagger-ui/ for gate 7.6 and the mailto beside the one-click unsubscribe

Not deployed; branch `wave4-W` from `sqlite-backend` 7e10851 (release T, in service). No migration, no API version, no
change to /openapi.json; a worker reload of patentref-api. Independent audit 11 found /swagger-ui/ with 1 critical and 3
serious axe-core 4.10.3 rules and 50 px of sideways scroll at 320 px (since release Q put Swagger UI 5.32.15 there), and
no List-Unsubscribe header on PatentRef's mail.

| File | Change | Why |
|---|---|---|
| `lapse_accounts/swagger.py` | one inline style (by its SHA-256 in style-src, no 'unsafe-inline'): colors of at least 4.5 to 1 for the method badges, version badges, info links, Authorize, Execute and Cancel, the parameter location and the schema buttons; 24 px targets for the copy-path and schema buttons and the info links; below 480 px the tag headers, schema names and the parameter and response tables wrap. The inline script: deepLinking off (an operation's path was a link inside its button) and, each time Swagger UI draws, a name for the servers select ("Server"), the parameter fields (their parameter name), the request body ("Request body"), the dialog's close button ("Close"), and tabindex 0 on the scrolling code examples. The container is a div (Swagger UI draws its own main), color-scheme light | axe: select-name (critical), nested-interactive, color-contrast, target-size (serious) and the sideways scroll; in the open operation, Try it out and the Authorize dialog also label, scrollable-region-focusable and button-name. After: 0 critical and 0 serious at 1280, 390 and 320 px in both color schemes, in the first view and in those four states, no sideways scroll, no CSP refusal |
| `lapse_accounts/mail.py` | `list_unsubscribe(token)`: List-Unsubscribe names the https one-click URL and `mailto:hello@patentref.io?subject=unsubscribe%20<token>`; `message()` (prepare() as an EmailMessage), `record_unsubscribe()` (the one-click POST and the mailto path record the same row), kind `outreach` | independent audit 11 F5; the coordinator's line of gate 5.16: mailto plus https and List-Unsubscribe-Post on every mail that is not an account notice the terms require |
| `lapse_accounts/waitlist.py` | every waitlist mail takes its two headers from `mail.list_unsubscribe` | the mailto on the waitlist mail too |
| `lapse_accounts/management/commands/mail_unsubscribe.py` | new: `manage.py mail_unsubscribe <token>` records an unsubscribe that came by mail | the mailto reaches a person; this records it as the one-click POST does |
| `lapse_accounts/templates/lapse_accounts/status.html` | the row "Checks, last 24 h" is now "Response-time points, last 24 h" and says it is not a count of checks; at 60-second checks the page says "every minute" (it said "every 1 minutes") | the coordinator, 2026-10-28: status.json's `checks_24h` read about 323 while UptimeRobot ran about 1,300 checks in 24 hours. It is the `data_points` of UptimeRobot's response-time series (patentref ops/uptime/uptimerobot.py), which groups the checks. The JSON key and its OpenAPI description stay until a release that may change /openapi.json |

Not changed: the legal-change notice (`legal_notice`) and the registry's payment and case notices carry no unsubscribe
link, as Privacy Policy section 1 says of account notices the terms require.

Tests: `test_swagger_ui.py` (the inline style's hash in the CSP, one main, the 7.6 fixes and every override color's
contrast), `test_mail.py` (+4: the mailto beside the https URL with one token, outreach through `message()`, the one-click
POST for outreach, the operator command), `test_waitlist.py` (the mailto on every waitlist mail), `test_status.py` (the
row says what it counts; "every minute" at 60 s).

## 2026-10-29 pending approval: release wave4-X, the claim tree endpoint (structure layer S0.2, PatentRef 1.19.0)

Not deployed; branch `wave4-X` from `wave4-W` 81ded9d (release W, approved and not yet landed; X lands after it). No
migration, no new dependency (claimgraph is standard library only), no change to any PatentsView-compatible endpoint or
field; a worker reload of patentref-api. The patentref repo's `wave4-X` adds the path to /openapi.json (existing paths
byte for byte), llms.txt, llms-full.txt, the docs page and the MCP tool `get_claim_tree`.

| File | Change | Why |
|---|---|---|
| `claimgraph/` | new top-level package, vendored from claimgraph v0.1 (the tarball of 2026-10-28, sha256 fc51f99a...6e8c, 92,443 bytes): the package files and README byte for byte, its tests and fixtures (`claimgraph/tests`, 532 tests), its tools; in `claimgraph/tests/conftest.py` and `claimgraph/tools/bench.py` only the path lines change (the package and its tests now sit one level below the fork root) | gate S0.1's package in the API. Deterministic (regular expressions and small state machines, no model call), standard library only. Run its suite from the fork root: `python -m pytest claimgraph/tests -q -p no:django -o addopts=""` |
| `API/lapse_structure.py` | new: `ClaimTreeView` for `GET /api/v1/structure/claims/<patent_id>/`: the patent's rows of `txt.g_claims` by the (patent_id, claim_sequence) index, `claimgraph.build_patent`, `claimgraph.validate_patent` (an answer whose offsets do not hold is never served), the patent object with `error`, `generator`, `data_version`, `text_data_version` and `as_of`; `X-Text-Data-Version`, `Cache-Control: public, max-age=300`, `Server-Timing: claimtree;desc="hit"|"miss"` | gate S0.2: the claim tree, computed on read. No precomputed store (decisions.md 2026-10-28: 510 GB to 1.5 TB for the corpus) and no LLM in the request path |
| | `AnswerCache`: an in-process LRU of the encoded answers, 256 answers and 32 MB per worker process, whichever comes first (an answer over 4 MB is not kept), keyed by patent, both data versions and the structure version | a repeated tree costs a dictionary read; a swap or a new structure version never serves an older tree |
| | work cap: 1,000 claim rows and 1,000,000 characters a patent, 5 s a read; over it 500 ERR_ES | no request ties up a worker. The corpus's largest claim set (887 claims, 6684189) builds in 60 ms on the box |
| | errors: 400 ERR_Q (not a patent number), 404 NOT_FOUND (a patent the data in service does not have; a patent without claim text in the long-text file), 501 ERR_NOT_IMPLEMENTED (no long-text file in service), all `{"error": true}` with X-Status-Reason, so RFC 9457 applies | the API's existing error shape |
| `lapse_accounts/root_urls.py` | the route, beside `/api/v1/lapse/similar` (keyed, throttled and counted like every data path) | |
| `lapse_accounts/public.py` | `/docs/errors/NOT_FOUND`, `/docs/errors/ERR_ES` and the index note name the new path's answers | the error pages say which paths carry NOT_FOUND as a header |

Tests: `lapse_accounts/tests/test_structure_claims.py` (the shape and the version fields; every span an offset into the
claim text on all 37 claimgraph fixtures and the tree equal to claimgraph on the fixture file; 404 for an unknown patent
and for one without claim text, 400, 501, 403 without a key, each in the RFC 9457 form; the LRU's hit and bounds; the
work cap; the wording of what the endpoint writes; the vendored suite run from the fork root, at least 532 passed).
On patentref-us1's own data: 10,000 random patents (seed 20261028, 144,228 claims) through claimgraph, 0 validator
problems, 19,790 claims a second with 4 workers.

Added to release X before its deploy (2026-10-29): the structure layer's usage counter, for the S1 tripwire of the spec
(within 30 days of Stage 1: 10 or more distinct outside keys call the claim tree, or claim tree calls reach 5 percent of
outside calls).

| File | Change | Why |
|---|---|---|
| `lapse_accounts/requestlog.py` | a second table in the usage-log file, `structure_log(ts, status, prefix, path, client)`, created by `CREATE TABLE IF NOT EXISTS` beside `request_log` (the way `request_log` is created; no Django migration, nothing in `request_log` changes); one row per response under `/api/v1/structure/`, written in the same transaction as its `request_log` row and deleted after the same 35 days; `client` is `mcp` when the User-Agent starts with `patentref-mcp/` (the MCP package's `get_claim_tree`), else empty; the user agent itself is not kept | the MCP package's calls arrive as plain calls to `/api/v1/structure/claims/`; its User-Agent is the only thing that tells them apart, and `request_log` has no column for it |
| `lapse_accounts/usage_counts.py` | new: per UTC day and over any window, claim tree calls and the distinct outside key prefixes behind them (as a number), the same for all of `/api/v1/structure/`, the MCP package's claim tree calls, every outside call to a data path, the share, refusals and the service's own requests apart. A call is the monthly counter's rule (keyed, a data path, answered below 500 other than 403 and 429); outside means not one of `status.own_key_prefixes()`, the keys the status page leaves out of its figures | the tripwire reads from the same rows and the same exclusions as the existing request figures |
| `lapse_accounts/management/commands/structure_usage.py` | new: `show [--days N]`, `day [--date D] [--out DIR]` (written once per day; patentref's `ops/systemd/counts.sh` runs it daily), `tripwire --since D [--days 30]`; counts only, never a key prefix | the operator's read-out, and a daily file that outlives the 35-day request rows |

Tests: `lapse_accounts/tests/test_structure_usage.py` (the rows and the client tag through the middleware, nothing else
stored; retention and a failed write for both tables; the count rule, own keys left out as the status page leaves them
out, the share, the MCP calls apart, a file without the new table; distinct keys over a 30-day window; both tripwire legs;
the command writes a day once and prints counts only).

## 2026-10-29 pending approval: release wave4-Y, the structured mode of /api/v1/lapse/similar (PatentRef 1.20.0)

Not deployed; branch `wave4-Y` from `wave4-X` 1ad3d64 (release X with its usage counter; Y lands after X and its perf
step). No migration, no new dependency, no stored data, no model call; a worker reload of patentref-api. Without `mode`,
or with `mode=text`, `/api/v1/lapse/similar` answers byte for byte as before; any other value of the new parameter is
400 ERR_Q. The patentref repo's `wave4-Y` documents it (openapi.json additions, llms.txt, llms-full.txt, the Lapse docs
page, changes.txt 1.20.0).

| File | Change | Why |
|---|---|---|
| `API/lapse_similar_structured.py` | new: `mode=structured`. The text's term keys from claimgraph's term finder (the heuristic behind a claim tree's term mentions), weighed by the rarest word's document frequency in titles and abstracts (the text mode's 2 percent cap, at least the 3 rarest kept, at most 12); candidates from `fts_patents` only (the text mode's own query, 40 deep, and the keys as FTS5 phrases, 40); each candidate's claims read from `txt.g_claims` by its index and parsed by claimgraph on read (validated, the claim tree's work cap), the keys of the terms its claims introduce kept in a 4,096-patent LRU per worker; score = the weighed share of the text's keys found (1 exact, 0.5 when one key ends with the other as whole words); each neighbour's `shared_terms` with the claim number and the mention's offsets into that claim's text | the structure layer spec's S1.3 on S0 terms (the market scan's free structured Lapse matching), deterministic and computed on read; no precomputed store, no paid matching |
| `API/lapse_views.py` | `SimilarView` reads `mode` first (absent or `text`: the code path as before, untouched; `structured`: the new module after the same `text` and `n` checks; else 400 ERR_Q) | today's answers unchanged |

Tests: `lapse_accounts/tests/test_similar_structured.py` (the text mode's answer the same bytes with and without
mode=text; 400 for another mode and the text rules in structured mode; 403, 501; the answer's shape and versions; the
text's keys and weights; candidates, scores and order on six made-up patents; every shared term's offsets against the
claim tree; the same answer twice and the cache; a text without known words and the work cap; matching; wording).

Added to release Y on 2026-10-29 (the coordinator's calls after the backtest):

| File | Change | Why |
|---|---|---|
| `lapse_accounts/status.py` | `own_key_prefixes()` reads, beside the operator key file that `LAPSE_API_KEY_FILE` names, the entries of `settings.LAPSE_OWN_KEY_EXTRA_FILES`: a key file (its first line) or a (env file, NAME) pair (its `NAME=value` line, `export ` and quotes allowed), each inside the process by the new `_own_key()`; nothing of a file is printed, logged or kept, a missing or unreadable file gives no prefix; `LAPSE_OWN_KEY_FILES`, when set, still replaces the whole list | the GitHub probe's key and the beta test account's key were counted as outside calls in the status page's figures and in the structure layer's usage counter; both now leave them out, the same set in both |
| `pvapi/settings/lapse_local.py` | `LAPSE_OWN_KEY_EXTRA_FILES = [<data dir>/probe_key.txt, (<data dir>/beta_test_account.env, "BETA_TEST_API_KEY")]`; the data dir is `LAPSE_DATA_DIR` (/data/api on the box, a scratch folder in the tests) | the two files the box already holds, mode 600, owned by the user the API runs as |
| `lapse_accounts/usage_counts.py` | the docstring names the wider set | |

`mode=structured` is described as experimental (the patentref repo's documents, 1.20.0): the backtest's weak spots are
common short claim words, ties within near-identical patent families, and texts with fewer than 3 term keys, as in many
chemistry abstracts. No answer changed.

Tests: `test_status.py` (+2: the probe key file and the beta env file join the operator key, the env file's forms, a
missing key line, unreadable bytes, missing files, bad entries, the override, nothing of a key or prefix in the output or
the log; the settings name the two files in the data folder, which in tests is the scratch one); `test_structure_usage.py`
(+1: the probe and beta keys left out of the counter and of the status page's figures alike).

## 2026-10-29 pending approval: release Z, lane Z-A: a link to each claim and element on the record page, and the patent brief (structure layer S0.4 and S0.5)

Not deployed; branch `wave5-ZA` from `wave4-Y` 323f62c (releases X and Y). The integrator merges it with lanes Z-B, Z-C
and Z-D into release Z. No migration, no new dependency, no stored data, no model call; a worker reload of patentref-api.
No existing endpoint or field changed. The patentref repo's `wave5-ZA` documents it (openapi.json additions, llms.txt,
llms-full.txt, the claim trees docs page, the MCP tool `get_patent_brief`).

| File | Change | Why |
|---|---|---|
| `API/lapse_claimgraph.py` | new: the one module through which the two modules below reach claimgraph (`STRUCTURE_VERSION`, `GENERATOR`, `ClaimRow`, `build_patent` and claimgraph's check) | claimgraph moves to a package of its own later; then this import is the one line these two modules need changed |
| `API/lapse_permalinks.py` | new: the anchors (`c<n>`, `c<n>-s<sequence>` for a repeated number, `c<n>-e<k>-<start>-<end>` for element k with its offsets in the claim text; `ANCHOR_PATTERN`); `graph_for()`, the claim tree release X serves, read through release X's cache with release X's reads, work caps and check (the record page, the claim tree and the brief share one bounded cache); `layout()` (the claim text up to the first element, then one line an element, starting at its label; joined, exactly the claim text) and `render_claims()` (every text escaped); `page_claims()` for the template, which never raises | gate S0.4: stable anchors on /p/<patent_id> for each claim and element, the same on every rebuild of the same data, computed on read |
| `API/lapse_brief.py` | new: `BriefView` for `GET /api/v1/structure/brief/<patent_id>/?max_tokens=` (300 to 32,000, default 2,000): identity, status (the status record without its links), each independent claim with its elements, each dependent claim on one line, the claim term keys, in that fixed order, cut at the first item that does not fit; tokens by the stated proxy, the UTF-8 bytes of the body divided by 3 and rounded up, never over max_tokens; truncated and omitted; every quote checked against its claim's text and the wording of everything PatentRef writes checked before the answer leaves; the prepared brief of a patent in a bounded LRU per worker (256 patents, 16 MB) | gate S0.5, computed on read; errors as the claim tree's (400 ERR_Q, 404 NOT_FOUND, 500 ERR_ES, 501 ERR_NOT_IMPLEMENTED; 503 ERR_ES without the status engine) |
| `API/lapse_views.py` | `RecordPage` passes the claims section (`lapse_permalinks.page_claims`) to the template | the page shows the claims with their anchors |
| `lapse_accounts/templates/lapse_accounts/record.html` | the claims section below the record (inside `data-user-content`, the claim text being the patent's), its CSS (tokens only; long words wrap at 320 px; 24 px link targets), links to the claim tree and the brief, and a small script that lands a link to an anchor the page does not have on the claim it names, with a note | the page's existing checks unchanged |
| `lapse_accounts/root_urls.py` | the route `api/v1/structure/brief/<pk>/` beside the claim tree's | keyed, throttled and metered like every /api/v1/ data path |

Tests: `lapse_accounts/tests/test_record_anchors.py` (every claim and element of the 37 claimgraph fixtures and a made-up
patent with markup in its claims has its anchor, holding exactly its text; the anchors' form, a repeated claim number,
the layout's labels; the same anchors after a rebuild; one cache with the claim tree; the script's pattern is the module's;
the page without claim text, without a long-text file, over the work cap and with a claim set it cannot lay out; markup
stays text; the page's existing checks; wording) and `lapse_accounts/tests/test_structure_brief.py` (shape, order and
versions; on every patent at nine budgets never over max_tokens, its own size named, a prefix of the larger budget's
answer, truncated and omitted right; every quote against the fixture file, every anchor on the record page; identity,
status, dependent lines, component keys; the same bytes after a rebuild; 400, 404, 500, 501, 503 and RFC 9457, 403 without
a key; the cache; wording; no network client; one claimgraph import), with their data files in
`lapse_accounts/tests/structure_files.py`. `test_lapse_group.py`'s environment now names no long-text file, so its
record page tests read no file in service.

## 2026-10-29 pending approval: release Z lane Z-B, the claim counts endpoint and the snapshot job (structure layer S0.6, PatentRef 1.21.0)

Not deployed; branch `wave5-ZB` from `wave4-Y` 323f62c (release Y), one of the four lanes the release Z integrator
merges. No migration, no new dependency (standard library only), no stored data, no model call; a worker reload of
patentref-api. No PatentsView-compatible endpoint or field changes. The patentref repo's `wave5-ZB` documents it
(openapi.json additions, llms.txt, llms-full.txt, the docs page claim-counts.html, changes.txt 1.21.0).

| File | Change | Why |
|---|---|---|
| `API/lapse_claimgraph.py` | new: the one module through which this lane's code imports claimgraph (its structure version, claim row type, tree builder and offset check, and `GENERATOR`, "claimgraph <version>") | when claimgraph becomes the private package `patentref/claimgraph`, only this import changes |
| `API/claim_counts.py` | new, pure: the counts of one claim and of one patent from its claim tree: claims, independent and dependent claims, the claims whose text names another claim (the USPTO dataset's rule for a dependent claim), multiple dependent and cancelled claims, words (a run between white space with a letter or digit, after the number prefix), characters (spacing made regular), elements and wherein clauses, dependency depth, and the USPTO dataset's counts of "consisting", "or" and "selected from"; `PATENT_FIELDS` and `CLAIM_FIELDS` give each field's type, definition and the USPTO Patent Claims Research Dataset variable it follows; `COUNTS_VERSION = "1"`; the snapshot's TSV row and data dictionary | gate S0.6: the USPTO dataset's counts (grants of 1976 to 2014) continued for every grant the long-text file holds; one core for the endpoint and the snapshot, so a snapshot row is what the endpoint answers |
| `API/lapse_structure_counts.py` | new: `ClaimCountsView` for `GET /api/v1/structure/counts/<patent_id>/`: the claim tree's own read (`lapse_structure.CLAIMS_SQL` and `PATENT_SQL` by the (patent_id, claim_sequence) index, its work cap of 1,000 claim rows and 1,000,000 characters, its 5 s read), the tree's own offset check (counts from a tree whose offsets do not hold are never served), then the counts; `counts_version`, `structure_version`, `generator`, `data_version`, `text_data_version`, `as_of`; `X-Text-Data-Version`, `Cache-Control: public, max-age=300`, `Server-Timing: claimcounts;desc="hit"|"miss"`; its own `lapse_structure.AnswerCache` (1,024 answers, 8 MB per worker process, an answer over 1 MB not kept) | computed on read, as the claim tree; the same errors: 400 ERR_Q, 404 NOT_FOUND (a patent the data does not have, or one without claim text), 500 ERR_ES (the work cap, a timeout, a tree that fails its check), 501 ERR_NOT_IMPLEMENTED (no long-text file), all `{"error": true}` with X-Status-Reason, so RFC 9457 applies |
| `lapse_accounts/root_urls.py` | the route, beside the claim tree's (keyed, throttled and counted like every data path) | |
| `lapse_tools/claims_counts_snapshot.py` | new: the full-corpus snapshot. `txt.g_claims` read only in (patent_id, claim_sequence) order through its index, one patent at a time; counted in worker processes a batch at a time from the main thread (the cursor stays in its thread); parts of 100,000 patents written as gzip members with no time or name in their headers (the same rows give the same bytes), a `.tmp` name then a rename, and a checkpoint (`progress.json`) after each, so a stopped run resumes after the last part it finished and refuses to resume with other settings; a guard before the first part and between parts (a box timer within 45 minutes or its job running, the Tuesday and Thursday grants run's window, the deploy, heavy or refresh lock held as read from `/proc/locks`, a not-before time: refused at the start, exit 2; paused with the checkpoint kept, exit 3); at the end one gzip TSV `claims_counts_<text data version>.tsv.gz` (a header member and the parts), its data dictionary, a manifest and SHA256SUMS, the TSV read back and its rows counted; `check` reads a finished folder against SHA256SUMS and the manifest | the S0.6 Zenodo snapshot. It runs only after gate 5.8 ticks (2026-11-05 03:47 UTC at the earliest), started by patentref's desk-gated `C:\anitw\s06_snapshot.ps1` as agent under systemd-run with nice 19, idle I/O, CPUQuota 300% and MemoryMax 3G |

Tests: `lapse_accounts/tests/test_structure_counts.py` (19: the shape and the version fields; the known counts of US
10034028 from claimgraph's fixture (three independent claims, claim 17 naming claim 1 only in its body; the depths; one
claim's words and characters); the answer equal to the counting code and to the claim tree on every claimgraph fixture;
the trailing slash and the US prefix; every field a count with a definition and its USPTO note; on made-up claims the
word and character rules, cancelled claims, depths with chains, cycles and missing parents, multiple dependencies and a
reference in the body, the USPTO word counts, the TSV row and its nulls; 404 for an unknown patent and for one without
claim text, 400, 403 without a key, 501, the work cap's 500, in both error forms; the cache; the wording; claimgraph
imported only through `API/lapse_claimgraph.py`) and
`lapse_accounts/tests/test_claims_counts_snapshot.py` (8: a run in parts; a stopped run resumed gives the same bytes as
one pass; the limit and `check`; the guard's refusal and pause; the guard's timer and service readings; a held flock seen
through `/proc/locks`; the stream's query plan uses the index; the work caps equal the endpoint's).

Checked against the USPTO files (BigQuery `patents-public-data.uspto_oce_claims`, the USPTO Patent Claims Research
Dataset): a calibration sample of 1,000 random grants of 1976 to 2014 (seed 20261029, 877 of them in the USPTO files) set
the tolerance, and a fresh sample (seed 20261030, 898 in the files) met all 13 stated statements: the claims of a patent
equal for 99.78 percent of patents, the USPTO rule's independent and dependent counts for 98.89 and 99.11 percent, a
claim's words within 2 words or 2 percent for 92.96 percent of claims (97.66 for grants from 2002), characters for 97.73,
"or", "consisting" and "selected from" for 98.95, 100 and 99.96 (the patentref repo's ops/audits/2026-10-29_ZB/). For
grants from 2002 on the USPTO files count a claim's number as a word and as characters when their text starts with it;
the comparison takes it off their counts first. The USPTO files hold no design or plant patents.

On patentref-us1 (2026-10-29, scratch, 1,000 patents): the snapshot under systemd-run (nice 19, idle I/O, CPUQuota 100%,
MemoryMax 1G, as agent), stopped after 2 of 4 parts and resumed, gave the same bytes as one pass, 3,718 claims a second with
2 workers; the full pass's 136 million claim rows, about 4 to 12 hours under the limits above.
## 2026-10-29 pending approval: lane Z-C of release Z, the triage table (PatentRef 1.21.0)

Not deployed; branch `wave5-ZC` from `wave4-Y` 323f62c, for release Z's integrator to merge with lanes Z-A, Z-B and
Z-D. No migration, no new dependency, no stored data, no model call; a worker reload of patentref-api. Every answer is
computed on read, per patent, from the claim text, the catalog and the status rows, with a bounded cache; there is no
corpus-wide component index. The have and lacks marks are the user's own notes on the patent's own parts: the page keeps
them in the browser and writes them into the user's export, and no request carries them. The patentref repo's
`wave5-ZC` documents the table (openapi.json additions, llms.txt, llms-full.txt, the structure docs page, changes.txt
1.21.0).

| File | Change | Why |
|---|---|---|
| `API/structure_claimgraph.py` | new: the one module through which the triage table imports claimgraph (`build_patent`, `check_patent`, `find_mentions`, `normalize_key`, the versions) | release Z moves claimgraph into a private package: one import to change |
| `API/lapse_triage.py` | new: `GET` and `POST /api/v1/structure/triage/`. Input: `patents` (up to 500 numbers, as pasted text or a list; thousands separators, `US` before the number and kind codes are read) or `search` (an FTS5 query of `txt.fts_g_claims`: quoted phrases kept, at most 12 terms joined by AND, `limit` 1 to 500, default 100, read in reverse load order with an early stop and no sort), and up to 12 `components` (when none are named, the 6 term keys found in the most patents of the table, weighed by the rarest word's document frequency); `output=csv` for CSV (RFC 4180, the export columns). Per patent: the status endpoint's 8 fields (status, its basis, the reinstatement flag, as of); per component its position (`every_independent`, `some_independent`, `only_dependent`, `absent`) with the claims and the first mention's quote, claim, start and end; each independent claim's parts (preamble, transition, elements) with their ids and offsets. Bounds: one table at a time per key (`LAPSE_TRIAGE_PER_KEY`, 1) and at most `LAPSE_TRIAGE_TOTAL` (3) at once on the server, a 429 with Retry-After and `X-Status-Reason` beyond either, the slots on the throttles' window counters and released by the middleware's in-flight path; a 20 s time guard (patents not reached come back with note `time_limit`, the table with `complete: false` and `no-store`); the claim tree's work cap; every quote compared with claimgraph's span text before it is sent (note `offset_check` when one differs); per-patent facts in a 2,048-entry, 16 MB cache and the word counts of the table's own pick in a 65,536-word cache, both per worker and per data version; a wording check of every answer (500 ERR_ES, never the words) | gate S1.8L of the plan of record; computed on read |
| `lapse_accounts/triage_page.py` | new: `/triage/` and `/triage/example/` (a keyless table of six patents, built once per data version and kept only when complete; 503 while it cannot be built), each with a Content-Security-Policy that hashes its own inline style and script; `LAPSE_TRIAGE_EXAMPLE` may name other patents and components | the page on the site's template; the example is also the filled state the axe gate checks |
| `lapse_accounts/templates/lapse_accounts/triage.html`, `_triage.js` | new: the form (patents or a search, components; the key field has no name and the key goes only in the `X-Api-Key` header), the table with its legend and order menu, the parts panel with have, lacks or no mark per part, CSV and JSON export with the marks, a file control that opens an earlier JSON export with its marks; the marks in `localStorage` (`patentref.triage.marks.v1`) only; all text set by `textContent` | the marks stay with the user |
| `lapse_accounts/root_urls.py` | the three routes (the API route after the claim tree's) | |

Tests: `lapse_accounts/tests/test_structure_triage.py` (pasted lists, components and search terms read; 403, every 400
reason as problem details, 501 without the long-text file or its index; the answer's shape, versions and headers;
positions, matches and quotes on six made-up patents and a number in no file, a reference back counted for its term; the status the status
endpoint's; every quote the claim text at its offsets; the parts the claim tree's; components picked when none are
named; the search's order and its query plan (index order, no sort); GET the same table as POST; the CSV; the per-key
and server slots; the time guard and the cache; the work cap and the offset check; the caches' bounds and the word
counts kept per data version; the wording rule; the page, its policy and its text; the example page; the page's CSV,
built by node from the page's script, the API's CSV with the marks).

Measured on patentref-us1 on 2026-10-29 (08:56 to 09:19 UTC, the view called in process against the files in service,
niced, outside the timer windows; a scratch clone and data folder): 500 random granted patents in one request, complete
every time, 3.8 to 6.3 s cold when none of their pages had been read before (in the slowest, 3.0 s went to the status
rows read from disk), 3.0 s cold in a new process with the pages read once, 0.18 s from the worker's cache; a claims
search capped at 500, 3.5 to 3.9 s cold and 0.21 s warm. Every quote and part of four draws of 500 random patents
(36,852) is the claim tree endpoint's text at its offsets, and every independent claim's parts (4,716) are the claim
tree's, in order.

## 2026-10-29 pending approval: release Z, the integration (the four lanes, claimgraph out of the fork, the barred words)

Not deployed; branch `wave5-Z` from `wave4-Y` 323f62c with lanes Z-A, Z-B, Z-C and Z-D merged (their sections above). No
migration, no stored data, no model call in a request; a worker reload of patentref-api, after the release deploy installs
claimgraph's wheel into the API's virtual environment. The patentref repo's `wave5-Z` documents it (PatentRef 1.21.0).

| File | Change | Why |
|---|---|---|
| `claimgraph/` | removed; its fixtures (the real claims of 37 patents) moved to `lapse_accounts/tests/claim_fixtures/` | claimgraph, PatentRef's claim parser, is a private package and stays out of this repository: the fork imports it, and the deploy installs its wheel (claimgraph 0.2.0) into the API's environment |
| `API/lapse_claimgraph.py` | the one module that imports claimgraph; every other module takes claimgraph's names from it. At import it raises `ClaimgraphMissing` (an ImportError that says what to install) when the package is missing, when the claimgraph found is not the installed package, or when it builds another structure version than 2 | the API stops at startup with that message, never on a request |
| `API/lapse_structure.py`, `API/lapse_similar_structured.py`, `API/lapse_triage.py` | claimgraph's names from `API/lapse_claimgraph.py`; `API/structure_claimgraph.py` removed | one adapter |
| the claim tree (and every answer read from it) | the term mention's field that says where the antecedent was found is now `found_in`, with the same values (`same_claim`, `dependency_chain`, `cited_claim`); `structure_version` is "2"; `generator` "claimgraph 0.2.0". Nothing else in the trees changed: the same rows give the same claims, spans and offsets | independent audit 13, finding F: the field name used one of the structure layer's barred words |
| `API/lapse_structure.py`, `API/lapse_brief.py`, `API/lapse_structure_counts.py` | a string that is not a patent number answers 400 ERR_Q with the reason "Not a patent number: '<value>'", as the extraction trial already did | audit 13, finding F: the earlier reason used one of the barred words |
| `lapse_accounts/public.py` | the error index's NOT_FOUND and ERR_ES texts and its note on the X-Status-Reason-Code header name the brief and the claim counts beside the claim tree | the new paths answer those codes the same way |
| `API/lapse_wording.py` | `STRUCTURE_BANNED` and `structure_words()`: the structure layer's barred words | one list for the guard |

Tests: `lapse_accounts/tests/test_claimgraph_package.py` (no claimgraph folder in the fork, one module that imports it, the
installed package in use, and the three startup refusals) and `lapse_accounts/tests/test_structure_wording.py` (every
structure route's answers, field names and error texts in both forms, the structured mode of lapse/similar, the record
page with its claims, the extraction page while dark and the triage pages, with the patent's own words left out; a new
structure route without a guard fails it). claimgraph's own suite (536 tests) runs against the installed wheel in the box
suite. The fork's earlier structure tests read the fixtures in their new place and expect structure version 2.

## 2026-11-03 pending approval: release AB, the status page answers from the figures it holds

At each minute's end every thread of a worker computed the status figures again, about 3.5 s on the box with the 30-day
request figures (nine scans of the request log, 1.76 million rows, most of them from 2026-10-08), so a status request could
wait that long once a minute in each of the 8 workers. Not deployed; branch `wave6-AB` from `sqlite-backend` 8a9e971. No
migration, no new route, field or package; a worker reload of patentref-api.

| File | Change | Why |
|---|---|---|
| `lapse_accounts/status.py` | `figures_30d()`: the 30-day request figures kept `FIGURES_30D_SECONDS` (600 s) in the worker (`_figures_30d`; an answer with an error is not kept); the 24-hour figures are read on every computation | a computation costs a few milliseconds instead of 3.5 s |
| `lapse_accounts/status.py` | `cached()`: past `CACHE_SECONDS` the request that finds the answer old starts one thread to compute the next, and every request gets the answer the worker holds until it is ready; only a worker's first answer is computed in a request, once, while its other threads wait for it | no request waits on a computation while an answer exists |
| `lapse_accounts/templates/lapse_accounts/status.html` | the page's first paragraph reads "Figures refresh once a minute, the 30-day figures every 10 minutes; this page was generated at ..." | it said once a minute for every figure |

The answer's fields, their order and `Cache-Control: public, max-age=60` are unchanged; `requests_30d` can be up to 10
minutes older than `generated_at`. Tests: `lapse_accounts/tests/test_status.py` (the 30-day figures kept 600 s and read again
after, another file read at once, an error not kept; at the minute's end one computation for 16 requests, which all get
the answer held at once; status.json serving the answer held while the next is computed; a worker's first answer
computed once while its other threads wait; with the clock held, the same bytes of status.json and the page from the kept
figures as from a fresh read, a minute later only the time fields changed, and the fields in their order as before).

## 2026-11-04 pending approval: release AC, the status page computes its next answer in the request

Since release AB's deploy (2026-11-03 08:06 UTC) the status page computed its next answer in a thread of its own
(`status-refresh`) and served the answer held meanwhile: a visit got the figures stored at the previous visit to that
server process, so with few visits most answers showed figures hours old (the first visit to each worker after the reload
showed its warm-up figures of 08:07 to 08:08 UTC), their relative fields ("0 min ago") as old. Not deployed; branch
`wave6-AC` from `sqlite-backend` 8123c41. No migration, no new route, field or package; a worker reload of patentref-api.

| File | Change | Why |
|---|---|---|
| `lapse_accounts/status.py` | `cached()`: past `CACHE_SECONDS` the request that finds the answer old takes the busy flag and computes the next answer itself (`collect()`), while the worker's other requests get the answer held; no thread is started (`_refresh()` and the `_first` lock are gone; a `threading.Condition` on the same lock lets a request with nothing to serve wait up to `WAIT_SECONDS`, 30 s, for the computation another request runs, as a worker's first answer after a reload did) | a visit got the figures stored at the previous visit to that server process, so with few visits most answers showed figures hours old |
| `lapse_accounts/status.py` | a flag held over `BUSY_SECONDS` (120 s) is taken over by the next request, and a computation taken over that ends late keeps the newer answer and the newer flag | a stuck computation cannot hold the answer back |
| `lapse_accounts/status.py` | a failed `collect()` leaves the answer held, logs its error class once (no message, no path) until a computation succeeds again, and an answer `STALE_SECONDS` (600 s) old is never served: the page and status.json answer 503 "status temporarily unavailable" with `Cache-Control: no-store` (`unavailable()`) until one is computed; a worker whose first computation fails answers the same | release AB served a failing worker's last answer for ever (audit 17); release Z answered 500 |

The 200 answers are unchanged: the same fields in the same order, the same bytes for the same figures, `Cache-Control:
public, max-age=60`; `figures_30d()` keeps the 30-day figures 600 s as in release AB. Tests:
`lapse_accounts/tests/test_status.py` (no path of `cached()` starts a thread and the module has no `Thread(`; a stale
answer computed by the next request; 15 requests get the answer held at once while one computes; the flag taken over at
120 s and not before, a late computation keeping the newer answer; a failure serving the answer held under 10 minutes,
logged once with the class name only, then 503 from 10 minutes for status.json, the page and `?format=json`, and 200
again once a computation works; a worker's first answer failing answers 503; an answer hours old never served while the
next is computed, at every age from 0 to 2 hours; status.json serving the answer held while one request computes; a
worker's first answer computed once; the same bytes, fields, order and headers as before).

## 2026-11-06 pending approval: release AD, the page for agents and four site fixes (PatentRef 1.22.0)

The page for agents at /agents/, from the Agents artboard of the re-skin canvas (2026-11-05) with the coordinator's changes,
and the four small fixes marketing listed in its STATUS sheet on 2026-11-05 (the llms.txt version line, the as-of dates, the
server-drawn triage example, the status page's labels), the key note beside the record page's API links, and /p/ without a
number. Not deployed; branch `wave7-AD` from `sqlite-backend` 1955e1c (release AC, in service). No migration, no new package,
no site file change; a worker reload of patentref-api. The patentref side (`wave7-AD`) carries 1.22.0: changes.txt,
openapi.json's version, llms.txt, llms-full.txt and the docs pages.

| File | Change | Why |
|---|---|---|
| `lapse_accounts/site_pages.py` (new), `templates/lapse_accounts/agents.html` (new), `lapse_accounts/root_urls.py` | `GET /agents/` (and `/agents`): what an agent can get; patentref-mcp, a local stdio package from PyPI listed in the MCP Registry as io.github.patentref/patentref-mcp (no hosted MCP endpoint); its install lines for Claude Desktop, Claude Code, Cursor and a generic stdio client; its tools with their endpoints; the coordinator's Next block; the key rule and the Free plan's limits (`metering.plan_limits`); the machine-readable files; the data version, as-of date, text data version and structure version read when the page is made. The tool names, endpoints, descriptions, install lines and smoke test are word for word from the patentref-mcp 0.4.0 README on PyPI (`lapse_accounts/tests/fixtures/patentref_mcp_0.4.0_README.md`, which the tests read back). One inline style and one inline script (the client tabs, a menu below 720 px, and a copy button), allowed by their SHA-256 in the page's Content-Security-Policy (`triage_page.csp_for`); without the script every block shows under its client's name. Each named section and region has a name of its own (the tools table's scroll box is named Tools table). Tokens only: no colour, font or image of its own | release AD's new page |
| `lapse_accounts/site_pages.py`, `lapse_accounts/root_urls.py` | `GET /p/` and `/p` without a number: a temporary redirect (302) to `/docs/` | it answered 404 |
| `lapse_accounts/public.py`, `lapse_accounts/views.py`, `lapse_accounts/status.py` | `release_and_as_of()` holds the build facts' rule for the as-of date, `build_as_of()` reads it for the build in service; `_data_version()` and the status page's `_as_of()` give that date to every page header | the headers gave the served file's modification day (2026-10-28 for build 20261027.2), the docs and `/api/v1/meta/` its as-of date (2026-10-27) |
| `lapse_accounts/triage_page.py`, `templates/lapse_accounts/triage.html`, `templates/lapse_accounts/_triage.js` | `/triage/example/` draws its table in the HTML on the server (`example_rows()`, `example_summary()`, the words of the page script); the order menu and the export buttons show once the script runs, and the script draws the same table again | the table was drawn in the browser only, so a crawler or an agent fetching the page saw none |
| `lapse_accounts/status.py`, `templates/lapse_accounts/status.html` | the page's state line names each open alert in plain words (`ALERT_LABELS`, after the watchdog's table in ops/monitoring.md) with its check and since when, and reads "API up, N alert(s) open on the box" when open alerts are the only reason for "degraded"; the alerts table has a "What it means" column; "Rejected (403, 429)" reads "Refused: no key or an unknown key (403), over a limit (429)" with a sentence on what a refused request is. status.json is unchanged (`ALERTS_SENTENCE` keeps its state sentence) | the page showed "Degraded, 1 alert(s) open on the box" beside 100 percent uptime without naming the alert, and the 1.6 million refused requests read as failures |
| `templates/lapse_accounts/record.html`, `API/lapse_views.py`, `API/lapse_record.py` (new), `API/lapse_permalinks.py` | The record page re-skinned from the Record artboard of the canvas (2026-11-05), by the owner's six points of 2026-11-09 (the coordinator, 2026-11-10: the record page joins release AD): (1) the number, the title and an identity line at the top (granted, filed, application number, type, kind, a prior publication the record lists), then the assignees as printed with the PatentsView label beside them, the inventors, the current CPC groups and the abstract, read from the snapshot by the searcher's own read of `GET /api/v1/patent/<id>/` (`lapse_record.identity`, each item only when the record has it); (2) the claims above the status, as a tree: each independent claim in a box of its own (its opening words, then one row for each element with its link, its offsets and a copy button), its dependent claims under it in a collapsed list whose summary names them and the claims they refer to, each indented by its depth (`lapse_permalinks.tree_of`, `deps_summary`, `render_claims`), and an As printed view of the claim text (`render_printed`); every claim and element keeps its anchor; (3) the four API links in a Get this as data box with the key note right under them: a free key is needed (the Free plan's monthly requests from `metering.plan_limits`), a browser that sends no key gets 403, where to get one; (4) the status card under the claims, its term-end row as the canvas words it (the date, then "Computed from the dates in the USPTO record", with one note where the date alone would read against the page: an undated terminal disclaimer it leaves out, a disclaimer that set it, a fee lapse whose grace period ran out on or before it), the reinstatement and the fee lapse in one row each; (5) the record as JSON in a collapsed block at the bottom, nothing raw above the claims; (6) the main column up to 860 px with a 280 px rail from 1100 px (the claim tree reads at 1200 px), one column below that, with On this page as a row of links after the rail below 720 px (the phone note's sticky bar is left out: it covered the links under it, axe target-size at 320 px). Also: citations (the grant's count of US references, the cited-by count, the citations endpoint), Elsewhere links, Cite this record (Copy and BibTeX), the trust line in the footer. One inline style and one inline script, the same on every record page, allowed by their SHA-256 in the page's new Content-Security-Policy (`triage_page.csp_for`); without the script the tree shows whole and the toggle and copy buttons stay hidden. The wording check before the page answers now reads all the page's own words (`lapse_record.own_text`: everything but the elements marked as the patent's text), not only the part above the title. The shared header and tokens are unchanged | the canvas is the spec |
| `API/lapse_wording.py`, `API/lapse_group.py` | The term-end sentence of a patent whose record shows a terminal disclaimer without a date called the computed date the term end and said in the same parenthesis that the disclaimer could end the term earlier; it now reads "the term end computed from the dates in that record, leaving out a terminal disclaimer it shows without a date, is X (...), a date not yet passed; that disclaimer can only make the term end earlier" (`ACTIVE_UNDATED_DISCLAIMER`). A dated disclaimer that set the date reads "(the date a terminal disclaimer on record sets, no later than 20 years from filing, plus N days of patent term adjustment)" (`DISCLAIMER_SET`), and a dated one whose date is later than the computed end changes nothing in the sentence (`disclaimer_dated`, a wording-only key of `record_for`). The record page's term-end row, fee-lapse row and Basis gloss come from the same module (`term_end_row`, `fee_lapse_row`, `TERM_END_NOTES`). These strings reopen the fresh-agent wording review (verdict-wording rule 5) | the sentence contradicted itself on the record pages of patents with an undated terminal disclaimer (US 12630350 and US 12744489, for example) |
| `API/lapse_wording.py`, `API/lapse_group.py` | After the independent audit of 2026-11-11 (its fresh reviewer's words, used word for word): a dated terminal disclaimer the computed date does not use reads "later than the date computed from the other dates" only when its date is after the date shown; otherwise the Basis row reads "a terminal disclaimer on record dated {date}, which this computation does not use" and the Term end row notes "This date does not use a terminal disclaimer on record dated {date}." (`disclaimer_later()`); a date from the USPTO 35 USC 156 list carries the label "From the dates on the USPTO list of patent terms extended under 35 USC 156"; the fee-lapse note reads "...; the date in this row is computed without the maintenance-fee record." | the audit found the later-than gloss false on 119 records in service whose disclaimer is dated on or before the grant (US D366608) and 17 with no computed date; the record's label named the wrong origin for a listed patent; this date could mean either date |
| `API/lapse_views.py`, `templates/lapse_accounts/record.html` | The record page's header and its footer's build line give the build facts' as-of (`public.build_as_of`), as every other page does since this release; the record's own as-of stays in the status block, the sentence, the cite card and the page description | the view passed the record's as-of to the header: with data 20261110.1 (the record as of 2026-11-03, the build facts as of 2026-11-10) the header and the build facts disagreed, which this release's header fix is there to end |
| `API/lapse_similar_structured.py` | the structured answer of `GET /api/v1/lapse/similar` (`mode=structured`) has a field `experimental`, always true, right after `mode`; the text mode's answer is unchanged | the coordinator (2026-11-07): the answer itself says the mode is experimental, not only the documents |

Tests: `lapse_accounts/tests/test_site_pages.py` (new: the page, its policy, the README's lines and tools word for word, the
Next block, the live values, the words, colours and fonts, the redirect, the as-of date on every page header against the
build facts, the triage example drawn on the server and the same words as the page script, the status page's state line and
refused row, the record page's key note), `lapse_accounts/tests/test_status.py` (the state line of an open alert) and
`lapse_accounts/tests/test_similar_structured.py` (the structured answer's field list with experimental, and its value);
for the record page: `lapse_accounts/tests/test_record_anchors.py` (the tree: every claim and element with its anchor and its
own text, in the tree's order; the nesting, depths and summaries; the six points on the fixture pages; the page's words
against the release's list), `lapse_accounts/tests/test_record_term_end.py` (new: two pages in service with an undated
disclaimer, term adjustment alone, a dated disclaimer that set the date and one with a later date, after the audit one
dated on or before the grant, one with no grant date and one with no computed date, a date from the 35 USC 156 list, a
fee lapse with the term ahead, before a term that has passed and after the term end, a reinstatement, and a sweep of 240
combinations that no sentence contradicts itself and that the Basis row says later than only when it is), `lapse_accounts/tests/test_lapse_group.py` (the reviewed sentences X1 and X2 in the new
words, the Basis gloss, the canvas's Term end label, the header's as-of on a record page) and `lapse_accounts/tests/test_site_pages.py` (the key note in the
Get this as data box).

## 2026-11-12 pending approval: release AE, link previews and the home page's structured data

| File | Change | Why |
|---|---|---|
| `lapse_accounts/previews.py` (new), `templates/lapse_accounts/_preview.html` (new), `templates/lapse_accounts/base.html` | Open Graph and Twitter card tags (og:type, og:site_name PatentRef, og:title, og:description, og:url, og:image with its type, width, height and alt, twitter:card summary_large_image, twitter:title, twitter:description, twitter:image and its alt) on the pages a link is shared from: the home page, `/agents/`, the record pages and the pages this app serves under `/docs/` (the legal documents and the error index; not the noindex page of an unknown code). The view puts a `preview` dict in its context and the skeleton writes the tags right after the page's own head. The text is ours: a page's own title and description; for a record page "US <number>: <its title>" (cut at a word after 120 characters) and one fixed line, "Its claims as a tree, its status and its record, from USPTO data.", never the abstract and never a status; og:url is the page's address (for a record page without the data version, the address a link names). The images are static PNGs of 1200 by 630 pixels from the patentref repo's `public/site/og/`, served by Caddy at `https://patentref.io/og/`: the site card, the record card, and a claim tree card of its own for a record page when `<patentref clone>/public/site/og/p/<id>.png` exists (`card_ids()`, read once per server process); nothing is drawn when a page is asked for | link previews from 2026-11-17 |
| `templates/lapse_accounts/home.html`, `lapse_accounts/demo.py` | the home page carries a schema.org WebAPI block (`previews.webapi()`): the name, the home page's description, its address, the docs as its documentation, the Terms of Service, the logo and its operator as the terms name him (provider: Aaron Baker, PatentRef); a data block (type application/ld+json), which no browser runs, with `<`, `>` and `&` written as escapes | structured data for search |
| `API/lapse_views.py`, `lapse_accounts/site_pages.py`, `lapse_accounts/legal.py`, `lapse_accounts/public.py` | each of those views passes its preview | |

Nothing else on a page changes: with its preview (and on the home page its data block) taken out, each page is byte for byte the page it was, and the record page's and the Agents page's Content-Security-Policy are the same (the tags are no script or style). No script, image, pixel or address outside `https://patentref.io` is added.

Tests: `lapse_accounts/tests/test_link_previews.py` (new: the tags on each page, their equality with the page's own description, the record card and a claim tree card, the escaped title, no status and no abstract in a preview, the cards read from the clone's folder, the pages without a preview, nothing else added, the WebAPI block checked against the schema.org vocabulary in `lapse_accounts/tests/fixtures/schemaorg_30.1_subset.json`, made from schema.org's `schemaorg-all-https.jsonld` of version 30.1); `lapse_accounts/tests/test_home_try.py` (the home page's one script element is the data block).

## 2026-11-17 pending approval: release AF, claimgraph 0.3.0 (PatentRef 1.23.0)

claimgraph, PatentRef's private claim parser that the release deploy installs into the API's virtual environment from
its wheel, goes from 0.2.0 to 0.3.0, which changes where a claim's terms end. This repository changes two strings and
the tests that pin the version, nothing else; no claimgraph code is in it.

| File | Change | Why |
|---|---|---|
| `API/lapse_claimgraph.py` | `PACKAGE` and `WHEEL` name claimgraph 0.3.0 | the message that says what to install names the wheel the deploy installs |
| `lapse_accounts/tests/test_claimgraph_package.py`, `lapse_accounts/tests/test_structure_wording.py` | the version and the generator they expect are claimgraph 0.3.0 | they pin the installed version |

What the API answers differently, said for callers in the patentref side's public/changes.txt (1.23.0): a term mention
in the claim tree can end elsewhere, with its text, key, aliases and links; term ids, starts, claims, elements, offsets
and structure_version 2 stay the same, and generator reads claimgraph 0.3.0. The brief, the triage table and the
structured similar mode read these terms, so their components and matched keys can change with them. The record pages
do not change: 28 sample record pages render byte for byte the same with either version. No migration and no site file
change; the deploy installs the wheel and reloads the API's workers, and puts the 0.2.0 wheel back if a check fails.

## 2026-11-21 pending approval: release AG, the S1-D structure layer and a stable canonical address (PatentRef 1.24.0)

S1-D, experimental: for each patent, the problem it states and the parts it names, each quoted with its place in the text,
and links to other patents whose claims name the same part. The rules are s1d 0.3.2 (s1d-11), PatentRef's private package that
the release deploy installs into the API's virtual environment from its wheel, as it installs claimgraph; no s1d code is in
this repository. The links read the structure file s1d built once from the long-text file 20261110.1, opened read only where
it lies (`/data/s1d_corpus/structure_20261110.1_s1d-11.db`).

| File | Change | Why |
|---|---|---|
| `API/lapse_s1d.py` (new) | the one module that imports s1d: the installed package only, version 0.3.2 with s1d-11, the unit types Component and StatedProblem, written for the installed claimgraph; else `S1DMissing` at startup with what to install | the fork stays public and the API never runs a wrong package |
| `API/lapse_structure_s1d.py` (new) | `GET /api/v1/structure/units/<patent_id>/` (one patent's units and their recites and states relations, on read), `GET /api/v1/structure/relations/<patent_id>/` (`rel=names_same_part`, ranked and paged with `o.size` and `o.after`, from the structure file; `rel=recites` and `rel=states` on read), `GET /api/v1/structure/locate/` (the text at one locator, at most 2,000 characters), `GET` or `POST /api/v1/structure/units/` (the units query: `patent_id`, a value or up to 100, or `part`, from the index; `type`, `cue` and `section` filter it; plain values, `_eq`, `_and` and `_or` on one field). Every answer says `"experimental": true` and names `s1d_version`, never `structure_version`. The claim tree's work caps and read times apply; a lookup in the structure file stops at 20 s and reads at most 60,000 index rows; a part named by more than 0.2 percent of the patents in the file takes no part in links (`LAPSE_S1D_DF_SHARE`, 0.02 percent as the fallback) | gate S1D.4 |
| `lapse_accounts/root_urls.py` | the four routes, the query route before the patent route | |
| `pvapi/settings/lapse_local.py` | `LAPSE_STRUCTURE_PATH` (the file above), `LAPSE_S1D_DF_SHARE` (0.002), `LAPSE_OWN_ACCOUNT_DOMAINS` | the defaults are what the box runs |
| `lapse_accounts/public.py` | the error index names `ERR_NO_STRUCTURE_FILE` (501 while no structure file is attached, for names_same_part and the units query) and the S1-D answers under `ERR_ES` and `NOT_FOUND` | the problem type of every code the API sends has its page |
| `templates/lapse_accounts/record.html`, `API/lapse_views.py`, `lapse_accounts/previews.py` | a record page's canonical link is `https://patentref.io/p/<patent_id>/` (`previews.record_url`), the address the sitemap lists, and og:url names the same address; it was the versioned permalink `/p/<patent_id>?v=<data version>`, which changed every data week, without the trailing slash. The record's own permalink field keeps its version | search engines see one address per record page |
| `lapse_accounts/status.py` | `own_key_prefixes()` also leaves out the keys of accounts on the operator's own email domains (`own_account_prefixes`: omnipoolbuilders.com, omnipools.com, dmtcode.com, patentref.io; the key's email or its account's, the whole domain after the @) | his test keys are not outside use |

Two patents the corpus build could not read answer cleanly: a patent with a claim row that has no claim_sequence (RE31177)
gives its stated units, no part, and says why in `unread`; a patent with neither claim text nor a brief summary (8419894,
9815822) answers 404 NOT_FOUND, as the claim tree answers a patent without claim text.

Nothing else on a record page changes: the 28 sample record pages differ from release AF's only in the canonical link and
og:url. No migration and no site file change; the deploy installs the wheel and reloads the API's workers, and takes the
wheel out again if a check fails.

Tests: `lapse_accounts/tests/test_structure_s1d.py` (new: shapes and versions, every quote the text at its locator and read
back through locate, the parameters, 400, 404, both 501s, the two kinds of unreadable patent, names_same_part with its ranks,
cursor and lookup facts, the units query's grammar, the key rule, the wording); `lapse_accounts/tests/test_s1d_package.py`
(new: the adapter's refusals, no s1d code in the fork); `lapse_accounts/tests/test_own_account_keys.py` (new);
`lapse_accounts/tests/test_link_previews.py` (the canonical link and og:url); `lapse_accounts/tests/test_structure_wording.py`
(the S1-D routes and answers); `test_structure_claims.py`, `test_structure_counts.py` and `test_similar_structured.py` ask the
searcher for the as_of they expect instead of pinning 2026-10-27, and `test_legal_posted.py` records today's date, so they pass
on any day.

## 2026-11-23 pending approval: release AH, the structure file's text in the health answer, a units query cursor that keeps every row, the operator's own keys by name, the IndexNow key file, the Agents page with S1-D live (PatentRef 1.25.0)

| File | Change | Why |
|---|---|---|
| `API/lapse_structure_s1d.py` | the units query ends every order with `unit_id` (ascending) when `s` does not name it, so rows that tie on what `s` names keep one order and `next_after` holds the values `s` names and then the row's `unit_id`; a cursor of the values `s` names alone (as made before 1.25.0) is still taken and gives the rows of its last patent again. `structure_gap()`: the text data version the structure file was built from (its meta) and how many grants of the long-text file in service it has no rows for (the text file's weekly grants list after the newest week of that text: the release part of its data version, or the meta's `text_grants_through` when a later file has one), kept per worker for each pair of versions | `s=[{"patent_id": "asc"}]` paged with a cursor of the patent alone and the next page left out the rest of that patent's rows; after a text swap S1-D has no rows for the newer grants, and nothing said so |
| `lapse_accounts/status.py` | the health route adds `structure_text_data_version` and `structure_grants_lacking` after the fields it had (both null without a structure file); the operator's own keys also by name (`own_named_prefixes`: every key named `lapse-local-test` or `uptime-probe`, revoked ones included, so a key minted anew under such a name is left out at once) and by his own list (`own_listed_prefixes`: `/data/api/own_keys.txt`, one email address or key prefix a line, no key; absent: nothing), with `own_key_rules()` for the counts | the probe's and the operator's keys stay out of the outside figures after a rotation, and his keys on another address can be named without a release |
| `lapse_accounts/clients.py` (new), `lapse_accounts/requestlog.py` | the daily counts of client kinds (`client_counts(day, area, kind, n)` in the usage-log file: a browser, an AI agent, an AI crawler or another crawler, a known tool, the PatentRef MCP server or an agent skill by name and version, the service's own keys and tools as `own`); counts only, read from the User-Agent and never kept; OFF unless `LAPSE_CLIENT_COUNTS` is on, and while it is off the table is not made and nothing is counted. Nothing of it is shown on any page | to learn which kinds of client use the API, once the privacy policy names these counts |
| `lapse_accounts/management/commands/client_counts.py` (new) | `day [--date] [--out DIR]` (written once to `DIR/clients_<day>.json`, as the daily counts job does) and `show`; while the counter is off they say so and write nothing | |
| `lapse_accounts/management/commands/own_keys.py` (new) | how many key prefixes each own-key rule names, and the own and outside keys that sent counted data requests over the last 30 days, as counts | the operator and the deploy can check the rule without seeing a key, prefix or address |
| `lapse_accounts/public.py`, `lapse_accounts/root_urls.py` | `GET /<key>.txt`: the IndexNow key file at the site root, for the one key the patentref clone's `public/indexnow.txt` names (32 lower-case hex characters; any other such name answers 404) | IndexNow's search engines read it to check that a notice of changed pages comes from this site |
| `lapse_accounts/site_pages.py`, `templates/lapse_accounts/agents.html` | the Agents page says S1-D is live (experimental) where it said "Not live yet", names it in the lead, and its tools table gives the 19 tools of patentref-mcp 0.5.0 with the four S1-D tools after the brief; the registry line links PyPI's project page with no release of its own, so the page reads true whether 0.5.0 is on PyPI yet or not | S1-D has been live since release AG2 (2026-11-23) |
| `pvapi/settings/lapse_local.py` | `LAPSE_OWN_KEY_NAMES`, `LAPSE_OWN_KEYS_LIST`, `LAPSE_CLIENT_COUNTS` (off: a constant `False`, no environment variable; a release turns it on) | the defaults are what the box runs |

What the API answers differently, said for callers in the patentref side's public/changes.txt (1.25.0): the health route's two
new fields; the units query's `next_after` holds one more value when `s` does not name `unit_id`, and a page sorted by
`patent_id` alone no longer leaves out rows; `/<key>.txt`. No migration, no record page change and no site file change; the
deploy reloads the API's workers.

Tests: `lapse_accounts/tests/test_structure_s1d.py` (the cursor pages through every row at sizes 1 to 3 and keeps an old
cursor; the gap rule; the health route's fields with and without a structure file); `lapse_accounts/tests/test_client_counts.py`
(new: each User-Agent's kind, each path's area, off by default, the counts on, no User-Agent text kept, the cap, retention, the
command); `lapse_accounts/tests/test_indexnow_key.py` (new); `lapse_accounts/tests/test_site_pages.py` (the 0.5.0 README fixture
`fixtures/patentref_mcp_0.5.0_README.md`, sha256 42ac156d..., the tools table, the S1-D block, the registry line).

## 2026-11-23 pending approval: release AI, the filing pages, the filing timeline and the cost estimate (PatentRef 1.26.0)

| File | Change | Why |
|---|---|---|
| `API/lapse_filing.py` (new), `lapse_accounts/root_urls.py` | `GET /api/v1/filing/timeline/` (every deadline the dates can date, for the picked offices, in date order; `as=ics` a calendar file) and `GET /api/v1/filing/estimate/` (required and suggested costs per office and in total; `as=csv`), from the patentref clone's `lapse.filing` (LAPSE_REPO_DIR, as the rules layer); keyed and throttled like the other data paths. A refused parameter answers 400 as an RFC 9457 problem details object that names it in `param`, with X-Status-Reason and X-Status-Reason-Code ERR_Q; 503 ERR_ES when the engine or its files cannot be read. Answers carry X-Filing-Data-Version, the newest `page.last_checked` of the offices picked; X-Data-Version stays the search file's version, as on every path | the filing build note's two GET forms; the answers come from the same engine as the pages, so the numbers agree |
| `lapse_accounts/filing_pages.py` (new), `templates/lapse_accounts/filing.html` (new), `lapse_accounts/root_urls.py` | `GET /filing/` (the hub), `GET /filing/<code>/` (ten office pages), `GET /filing/<code>.json` (each office's public data file, also us and pct; CORS open, CC BY 4.0) and `GET /filing/rates.json`, no key; the pages come whole from the clone's `lapse.filing_pages` (words from its strings file, facts from its data files) inside base.html; the Content-Security-Policy allows the page's one inline style and one inline script by hash and fetches from this site only | the forms compute in the browser from the public files, so the pages work without a key; Caddy passes these paths to the app already |

| `templates/lapse_accounts/base.html`, `home.html`, `agents.html` | the footer's site links start with Foreign filing (/filing/) on every page; the home page's More list and the Agents page name the filing pages in one line each | the filing pages are found from every page (the coordinator's call of 2026-11-23) |

Tests: `lapse_accounts/tests/test_filing.py` (new): the pages without a key with their own policy, the twins equal to the engine's public view with no held value, 404 for a code without a page, the key rule, the answer shapes, the calendar file and the CSV, problem details for each refused parameter, a repeated parameter, a newline kept out of the headers, 503 when the engine is missing.

## 2026-11-27 pending approval: release AJ, HEAD on the IndexNow key file and the root files (PatentRef 1.27.0)

| File | Change | Why |
|---|---|---|
| `lapse_accounts/public.py` | `indexnow_file` and `public_file` take HEAD as well as GET (`require_safe` in place of `require_GET`): the same status and headers, no body; every other method still answers 405 | HEAD on the IndexNow key file and on /llms.txt, /llms-full.txt, /openapi.json, /changes.txt and /LICENSES.md answered 405, while a crawler or a link checker may ask HEAD |

Tests: `lapse_accounts/tests/test_indexnow_key.py`: HEAD on the key file (200 with GET's content type and cache header, no body; 404 for another name), on /llms.txt (200, no body) and a missing root file (404), and 405 for POST, PUT, DELETE and PATCH. `lapse_accounts/tests/test_site_links.py` (new): every record page the home page, /agents/, /try/, /triage/ and the triage example link to is in the patentref clone's sitemap-pages.xml, and every record page its ops/sitemap_extra.json lists by hand is in that sitemap and answers 200 here (a fixture row each). The rest of release AJ (the daily exchange rates, the sitemap, the cost heading, the docs) is in the patentref repository; the fork serves its files and pages as they are.

## 2026-12-01 pending approval: release AK, the home page re-skinned, the header's number box, the token sheet, the question pages (PatentRef 1.28.0)

| File | Change | Why |
|---|---|---|
| `lapse_accounts/home_page.py` (new), `templates/lapse_accounts/home.html`, `demo.py` | the home page to the re-skin canvas of 2026-11-05: claim 1 of US 12514139 from the claim tree (its lead and each element with its offsets and its anchor on the record page), the code samples as tabs, five tiles, the trust strip from status.json, the triage table of US 12514139 and US 9265192 from the triage engine itself (`lapse_triage.build_table`), the five newest headings of changes.txt, the trust block; each block built once per data and text version, left out when it cannot be read; one script (the tabs, the copy button, the marks kept in the browser) allowed by its hash | the canvas's Home artboard, every number read when the page is made, never typed in |
| `templates/lapse_accounts/base.html`, `_base.css`, `_lockup.svg` (new), `_lookup.html` (new), `templatetags/lapse_site.py` (new) | the shared header: the lockup (Inter 700 outlined to paths, no font file), the provenance line in its short form with the API version (openapi.json's info.version), the patent number box (a GET form to /p/), the nav and, below 720 px, a menu button; the footer adds llms-full.txt, changes.txt and the contact address | the canvas's header on every page; the phone collapse order |
| `site_pages.py`, `templates/lapse_accounts/lookup.html` (new), `API/lapse_views.py`, `triage_page.py` | GET /p/?n=<number as written> answers 302 to the record page (US prefixes, commas, spaces and a kind code taken) or 400 with a plain message; the record page's box holds its number; every page's policy has form-action 'self' | a reader goes from a number to its record from any page, with no script and no key |
| `templates/lapse_accounts/_tokens.css`, `record.html`, `triage.html`, `signup.html`, `status.html`, `try.html`, `waitlist.html` | the token sheet: surface, muted and rule kept, the action's hover, the element rule, the chip fill and the system serif as tokens, the lapsed pair #845000 on #FFF4D6, neutral status chips and triage cells (no red, no green), tabular figures, the dense table variant, the dark mapping; the pages' own colours mapped to the tokens | the canvas's token sheet, site wide; the record page's claim hooks unchanged |
| `site_pages.py`, `templates/lapse_accounts/agents.html` | patentref-mcp 0.6.0: the default mode (19 tools) and plan mode (PATENTREF_MCP_MODE=plan: search_api and run_plan), the tokens of tools/list plus the instructions per mode (tiktoken cl100k_base) | the published 0.6.0 and its README |
| `question_pages.py` (new), `templates/lapse_accounts/question.html` (new), `root_urls.py` | GET /questions/ and /questions/<slug>/, rendered by the patentref clone's lapse.question_pages | the question pages, served as the filing pages are |

Tests: `lapse_accounts/tests/test_home_reskin.py` (new; the claims of US 12514139 and US 9265192 as the API gave them on 2026-12-01, `tests/fixtures/home_claims_2026-12-01.json`): the claim excerpt as the record page splits it, the triage table equal to the engine's, the trust strip, the changes, the versions, the policy, the cache of the blocks. `test_lookup_questions.py` (new): the number box on every page with the canvas's markup, its redirects and refusals, its tokens and phone order, the question pages and the Agents page's plan mode. The tests that read the old header and home page follow the new ones.

## 2026-12-01 pending approval: release AL, Link headers on the JSON and text answers (PatentRef 1.29.0)

| File | Change | Why |
|---|---|---|
| `lapse_accounts/link_headers.py` | new: `LinkHeadersMiddleware` puts one Link header (RFC 8288) on every answer whose type is JSON (`application/json`, `application/problem+json`) or text (`text/plain`, `text/markdown`) and that sets no Link of its own: `</openapi.json>` service-desc, `</docs/>` service-doc, `</llms.txt>` describedby and `</api/v1/meta/status/>` status (RFC 8631), never naming the answer itself; relative references, so it is right on any host | the docs re-skin (PatentRef release AL): the docs pages name these places in their head, and an agent that reads only a JSON or text answer finds the API's description, its docs and its guide from the headers |
| `pvapi/settings/lapse_local.py` | the middleware joins the Lapse list as its outermost (inside the request log only) | it sees the answer as sent, problem details included |

HTML pages get no header from it (their head carries the relations); the filing twins and the legal pages keep their own Link. Bodies and every other header are unchanged.

Tests: `lapse_accounts/tests/test_link_headers.py` (new): the value and its self rule, the root files (GET and HEAD), a data path's 403 as JSON and as problem details, the error index as text and not as a page, an answer's own Link kept, no header on a page or an image.

## 2026-12-05 pending approval: release AM, the Agents page on patentref-mcp 0.6.1, the home page's description, the status page's GitHub schedule and the box's own keyed check (PatentRef 1.30.0)

| File | Change | Why |
|---|---|---|
| `lapse_accounts/site_pages.py`, `templates/lapse_accounts/agents.html` | the Agents page names patentref-mcp 0.6.1 (PyPI's newest since 2026-12-02) where it named 0.6.0: the registry line, the plan mode sentence and the token table of the 0.6.1 README (4,955 tokens a session in the default mode, 623 in plan mode); the plan mode tools carry the limits 0.6.1's descriptions give | the page named a release one behind PyPI's newest, and the 599 tokens of 0.6.0's plan mode |
| `lapse_accounts/previews.py`, `templates/lapse_accounts/home.html` | the home page's meta, Open Graph and Twitter descriptions and its WebAPI block say "refreshed from USPTO releases", as the page's own sub line does, where they said "refreshed every week"; 173 characters, 175 before | marketing does not use the weekly claim |
| `lapse_accounts/status.py`, `templates/lapse_accounts/status.html` | the GitHub probe is scheduled every 5 minutes and GitHub often runs it late or skips it (the page, and status.json's `uptime.schedule_note`); the uptime figure is UptimeRobot's since 2026-10-15. A section and status.json's `keyed_check`: the keyed check the box runs every 15 minutes on a timer of its own (patentref `ops/systemd/keyed_check.py`, 96 runs a day; `KEYED_CADENCE_MIN` 15, stale after `KEYED_FRESH_MIN` 45 minutes), its last run (pass or fail, HTTP status, milliseconds, data version) and its runs of the last 24 hours; shown only, it does not set the state line. It sends the operator key (`LAPSE_API_KEY_FILE`), which has no account and so no monthly cap (`metering.subject_for_prefix`: `monthly_limit` None; `throttling.MonthlyKeyThrottle` through `ratelimit.bump`, where None is no limit), and whose requests no figure counts (`status.own_key_prefixes`: the status page's `own_requests`, `usage_counts.figures`' outside calls and keys, `clients.counter_key`'s kind own, which its User-Agent patentref-keyed-check/1.0 also gives) | the page said GitHub runs a probe every 5 minutes; it ran 4 times in the 24 hours before 2026-12-05 21:20 UTC. A keyed check on a schedule PatentRef controls; every 15 minutes, with a key that spends no cap and pads no figure (the coordinator, 2026-12-05) |

Tests: `test_lookup_questions.py` (the Agents page names 0.6.1 and no 0.6.0, its plan mode tools' limits and 0.6.1's tokens), `test_site_pages.py` (`tests/fixtures/patentref_mcp_0.6.1_README.md`, PyPI's description of 0.6.1: its Run block, configs and plan mode line are 0.6.0's), `test_status.py` (the keyed check's figures from its file, values not of their kind left out, stale after 45 minutes, the page's section before the GitHub one, status.json's new field and the GitHub wording); `test_keyed_check_counts.py` (new: the keyed check's query with a key without an account answers 200 past the Free plan's monthly limit where a Free key's next call answers 429; through the request log, its calls are own_requests on the status page, outside the outside calls and keys, and kind own in the client counts, by key and by User-Agent); `test_link_previews.py` holds the meta, og and twitter descriptions equal to `HOME_DESCRIPTION`.

## 2026-12-11 pending approval: release AN, a repeated claim row read once (PatentRef 1.31.0)

| File | Change | Why |
|---|---|---|
| `API/lapse_claim_rows.py` (new) | `read_once(rows)`: one patent's claim rows in claim_sequence order, a row whose claim_number (as stored) and normalized text (white space runs as one space) repeat those of the row just before it left out and named (`{"code": "repeated_claim_row", "number", "sequence", "same_as_sequence"}`); a row with no text is never a copy; a repeat of a row that is not the one just before it is read as before. `flag_tree(graph, copies)` adds one patent flag per copy to a claim tree (flag_id `US<id>-f<k>` after claimgraph's own, a has_flag relation) | PatentsView's g_claims_2020.tsv repeats the last claim of every utility patent granted 2020-04-07 to 2020-06-30 (91,249 rows; US 10617052 had 21 rows for USPTO's 20 claims, US 10618041 2 for 1), and the long-text file in service carries them; claimgraph 0.3.0 stays as it is (s1d 0.3.2 pins it), so the rule sits in the fork's reads |
| `API/lapse_structure.py` (`tree_answer`), `API/lapse_triage.py`, `API/lapse_similar_structured.py`, `API/lapse_structure_s1d.py` (`Texts.patent`) | each read of a patent's claim rows goes through `read_once` before claimgraph builds the tree; the claim tree (and so the record page, the brief and the counts) carries the flag | every answer that reads the claim text reads a copied row once |
| `API/claim_counts.py`, `API/lapse_structure_counts.py` | `COUNTS_VERSION = "2"`; `counts_from_rows` reads the rows once; `flags(rows)`, and the counts answer's new `flags` after `claim_counts` | the counts of those patents were one claim too many; the version names the rule |
| `lapse_tools/build_text.py` | `RepeatedClaims`: each g_claims file read twice (learn the copies per patent by claim_sequence, whatever the file's row order, then load without them); the count per file in the log and in `_lapse_build` (`repeated_claims`, and `repeated_claims` per g_claims source) | the next full text build leaves the copies out; on the PatentsView files of 2026-12-08 it drops exactly 91,249 rows, all of g_claims_2020.tsv.zip (checked on the box 2026-12-11), and none of the 32 repeated fragments of 15 old reissues |

Tests: `lapse_accounts/tests/test_an_repeated_claims.py` (new): the loader's rule (a repeated last claim, a repeated independent claim, two claims sharing a text under different numbers kept, a repeated number with another text kept, rows with no text, white space, any file order, a triple, a gap, the fragments of a reissue kept, the uuid rule), a build of a small bulk directory (Linux), `read_once`, the claim tree's flag and claimgraph's check, the counts (version 2, flags), the triage facts, the structured similar keys, S1-D's texts. `test_structure_counts.py` follows the answer's new key and version.

## 2026-12-12 pending approval: release AO, the hosted MCP server's keyless lane and the Agents page's Connect by URL (PatentRef 1.32.0)

| File | Change | Why |
|---|---|---|
| `lapse_accounts/keyless_lane.py` (new) | `KeylessLaneMiddleware`, the last middleware: a request with `X-PatentRef-Keyless: mcp` from one of `LAPSE_KEYLESS_LANE_FROM` (the loopback addresses), a GET with no key, Authorization or cookie, to `/api/v1/lapse/status/<id>/`, `/api/v1/lapse/similar` (n at most 10) or `/api/v1/patent/` (o.size 1 to 10), is answered by the API's own view without its key permission and throttles (as `/try` runs its examples); from the box but outside those rules, 400 ERR_Q with the reason; from anywhere else the header is ignored | PatentRef's hosted MCP server (patentref-mcp 0.7.0, hosted mode, at https://patentref.io/mcp) keeps a small keyless allowance and sends each keyless call it admits here; it holds no key of its own |
| `lapse_accounts/requestlog.py` | a lane request is written with the prefix `mcp-keyless` (`keyless_lane.KEYLESS_PREFIX`, which no key prefix can be) | the figures can tell the lane's answers apart |
| `lapse_accounts/status.py` (`own_key_rules`) | a rule `keyless` naming that prefix, so `own_key_prefixes()` holds it | the status page's API figures, the structure usage counter and the client counts leave keyless answers out the way they leave out the service's own requests (counted under own_requests and the kind own); `manage.py own_keys` prints the rule's count |
| `pvapi/settings/lapse_local.py` | the middleware at the end of `MIDDLEWARE`; `LAPSE_KEYLESS_LANE_FROM` (default 127.0.0.1 and ::1); `LAPSE_MCP_HOSTED_CONFIG` (default /etc/patentref-mcp/hosted.json) | the lane, and the Agents page's numbers of the allowance |
| `lapse_accounts/site_pages.py`, `templates/lapse_accounts/agents.html` | the section Connect by URL: the URL, the key header (X-Api-Key, or Authorization: Bearer and the key), the Claude Code line, the tools that answer without a key and the numbers of the keyless allowance read from the hosted server's config file when the page is made (left out when it cannot be read), and that every 0.7.0 answer carries `data_version` and `record_url`; `MCP_RELEASE` 0.7.0, `PYPI_RELEASES` 0.6.1 and 0.7.0 (the registry line names no PyPI release; the plan mode sentence names the release that brought it, 0.6.0); the token table's 0.7.0 rows | the hosted endpoint, said where agents look |

Tests: `lapse_accounts/tests/test_ao_keyless_lane.py` (new, 20): the lane from the box (200, X-Data-Version), the usual 403 without the header and from the web server's network or another address, each refusal of a request outside the rules (400 ERR_Q and its reason), the rules themselves, no account metered and no month reserved, the request log's prefix, `own_key_rules` and `own_key_prefixes`, the status page's figures and the client counts leaving the lane out, the Agents page with the config's numbers, without the config and after the file changes. `test_site_pages.py`, `test_lookup_questions.py`, `test_status.py` and `test_own_account_keys.py` read release AO's page lines and the keyless rule.

## 2026-12-23 pending approval: release AS, the key and sign-up limits, the skills page and the longer request line (PatentRef 1.33.0)

Release AS answers the key farm of December 2026: one operator minted 86 Free keys on one email domain from 4 cloud addresses (Dec 10 to 21) and spread its calls over them to get around the monthly allowance and the per-minute rate (the coordinator's check of 2026-12-22; bus rows 867, 905, 922, 948 and 961). It also carries wave 19, the skills page (gate 14.3), rebased from 8c0a5b8 onto release AO's 651930b.

| File | Change | Why |
|---|---|---|
| `lapse_accounts/signup_limits.py` (new) | what `POST /api/v1/meta/keys/` checks before it mints a key: an account whose keys were all revoked by the operator gets no new key (403 ERR_KEY); a new account's key needs its email address confirmed, read from Supabase Auth's own record of the caller (`GET <SUPABASE_URL>/auth/v1/user` with the caller's token and the public anon key: `email_confirmed_at`, and the record's id and email equal to the token's), and the project's public auth settings must not confirm addresses by themselves (`mailer_autoconfirm`; read at most every 10 minutes, kept for a day when a read fails); no answer from Supabase: 503 ERR_AUTH, Retry-After 60; keys minted or rotated per account per UTC day (`LAPSE_KEY_MINTS_PER_ACCOUNT_DAILY`, 10; 429 ERR_SIGNUP_LIMIT); a new account's key: throwaway domains refused (403 ERR_AUTH), new accounts per email domain per day (`LAPSE_SIGNUP_DOMAIN_DAILY`, 20; a public mail domain `LAPSE_SIGNUP_PUBLIC_DOMAIN_DAILY`, 200), per domain per 30 days unless a public mail domain (`LAPSE_SIGNUP_DOMAIN_30D`, 40) and per client address per day (`LAPSE_SIGNUP_ADDRESS_DAILY`, 3), each 429 ERR_SIGNUP_LIMIT with Retry-After, a refusal giving back what the counters before it took; every key asked for adds one to the key-burst counters (per email domain and per client address per UTC day, no limit) that the box's watchdog reads; `shared_address`: the trusted proxies, the AI platforms' networks of the hosted MCP config and `LAPSE_SHARED_ADDRESSES` are not counted per address | bus rows 867 (limits per domain and address, one free key per verified account, the key-burst alert), 905 (the throwaway-domain block; Proton, Tuta and GMX stay allowed), 922 (the per-address cap), 948 and 961 (refuse a new key after the operator's revocation; a confirmed email before the key) |
| `lapse_accounts/disposable_domains.txt` (new) | the maintained throwaway-domain list: 12,717 domains from github.com/disposable-email-domains/disposable-email-domains (CC0 1.0) at commit 5ce4fd9195ceb06aa0373f04d96f3542be626260, with its header (source, commit, file sha256, how to update); the box's own list `LAPSE_DISPOSABLE_DOMAINS_FILE` (default `/data/api/disposable_domains_extra.txt`, absent until the operator writes it) is read beside it and again when it changes | a list that is kept, not typed; euploading.com, named by Kant in row 905, is on it |
| `lapse_accounts/views.py` | `KeysView.post`: the order of the checks above, the call to Supabase before the transaction (which holds the database's write lock), the account read again inside it; `email_domain`, `is_disposable`, `disposable_domains` and `signup_domain_check` stay as names for the modules that read them here | before release AS the sign-up checks ran only for an account with no key row, so an account the operator revoked minted again at once |
| `lapse_accounts/throttling.py` | `AddressDayThrottle`, after `IPCeilingThrottle`: keyed requests of account keys per client address per UTC day (`LAPSE_IP_PER_DAY`; 0, the default, is the Free plan's monthly allowance, 1,000), shared addresses and keys without an account left out; 429 with Retry-After to the end of the day | the per-address daily cap across keys (row 922); at request time because it caps what one address draws whatever keys it holds and wherever they were minted |
| `pvapi/settings/lapse_local.py` | the throttle in `DEFAULT_THROTTLE_CLASSES` and its rate entry; the settings named above | |
| `gunicorn.conf.py` (new) | `limit_request_line = 8190`, read by gunicorn from the unit's working directory at start and at every reload | a 4,000-character English text in `/api/v1/lapse/similar/?text=` makes a request line of about 4,235 bytes, which gunicorn's default of 4,094 refused (the skills recheck of 2026-12-23); it takes effect at the release's reload, never by a restart |
| `lapse_accounts/skills_page.py` (new, wave 19) | `GET /skills/`: each free agent skill PatentRef publishes (`SKILLS`: its name, what it does, its source folder in the public repository github.com/patentref/patentref-skills, its license, MIT since the repository went out under MIT on 2026-12-23 at commit 25a182d, and its version), how to add it to Claude Code or another agent, who makes it, and the Free plan's limits read when the page is made (`metering.plan_limits`); the link preview of a site page; its Content-Security-Policy allows the one inline style by its SHA-256 (`triage_page.csp_for`) | checklist gate 14.3: a skills page on patentref.io listing each free skill with its source link |
| `lapse_accounts/templates/lapse_accounts/skills.html` (new, wave 19) | the page on `base.html`, tokens only, no script | the site's page template (skill page-template) |
| `lapse_accounts/root_urls.py` (wave 19) | the route `^skills/?$` to `skills_page.page` after the Agents page's | no key, like the other site pages |
| `lapse_accounts/templates/lapse_accounts/agents.html` (wave 19) | a second rail card, Agent skills, linking `/skills/` | gate 14.3's exit: the page is linked from /docs/ and /agents/ |
| `lapse_accounts/throttling.py`, `API/lapse_views.py` | the record pages `/p/<patent_id>/` get a per-IP rate of their own, `PageThrottle` (scope `page`, `LAPSE_PAGE_THROTTLE_RATE`, 240 a clock minute), in place of the account endpoints' `meta` rate (30 a minute, which the box does not override: read in process on 2026-12-23); past it `RecordPage.handle_exception` answers the site's own error page with 429 and Retry-After (`_record_page_error`, noindex), never the REST framework's browsable page | the crawl check of 2026-12-23: a crawler reading the sitemap's record pages at 2 a second met 429 from the 31st page of each minute, and the 429 was the browsable page with its static files missing |
| `lapse_accounts/templates/lapse_accounts/record.html` | `rel="nofollow"` on the four links under Get this as data and on the citations list link (all five answer 403 without a key); the sign-up page and the build facts stay plain links | Google Search Console listed the data paths as blocked by 403 (patentref's robots.txt now disallows `/api/v1/` too, release AS) |
| `lapse_accounts/status.py` | `OPERATOR_ONLY_CHECKS` (`key_burst`): the watchdog's key-burst alerts never put the status page at Degraded, and `public_view` leaves that check and its alert lines out of the public figures | the alert watches the people using the service, not the service; it goes to the operator's desk only |
| `lapse_accounts/throttling.py` | `AddressDayThrottle` counts Free-plan account keys only (no other plan is sold yet) | the public words say "across all its Free keys" |

Tests: `lapse_accounts/tests/test_as_signup_keys.py` (new): the revoked account (create and rotate refused, nothing asked of Supabase) and a rotation that is not a revocation; the confirmed email (unconfirmed, Supabase down or answering 5xx, 401, another account, the settings confirming nobody, the settings' 10 minutes and their day, the switch); keys a day per account; the throwaway list (the maintained file, a subdomain, Proton, Tuta, GMX allowed, the box's own list read again); the list file's form; new accounts per address, per domain in 30 days and on a public mail service, the counters a refusal gives back; existing accounts never counted as new; the key-burst counters; the daily cap per address across keys, what it leaves out and its number; the shared addresses; the reasons in plain words. `lapse_accounts/tests/test_as_gunicorn_conf.py` (new). `lapse_accounts/tests/conftest.py`: Supabase Auth's answers with no network (`supabase_auth`). `lapse_accounts/tests/test_skills_page.py` (wave 19, new) with the license MIT and the repository link. `lapse_accounts/tests/test_as_record_pages.py` (new): the pages' own rate, the site's 429 page with Retry-After, 40 pages in a minute all served, the five links with nofollow; `test_as_signup_keys.py`: the key-burst check never degrades the status and the public figures leave it out, the daily cap counts Free keys only; `test_record_anchors.py` and `test_site_pages.py` pin the links with nofollow.

## 2026-12-28 pending approval: release AP, a q the API could not read answers 400 ERR_Q with the shape to send (PatentRef 1.34.0)

All 154 answers of 500 to the hosted MCP server from 2026-12-23 to 12-28 were GET /api/v1/patent/ from search_patents with a q
of the wrong shape, and direct callers hit the same on /api/v1/patent/ and /api/v1/assignee/: 149 with the operator inside the
field (`{"field": {"_op": value}}`: the search backend's parsing_exception, which API/exceptions.py left at 500 ERR_ES), 5 with
the operator given a plain value (an AttributeError in API/queryparser.py, an HTML 500), and direct calls with `_begins` or
`_contains` on a date field (a query_shard_exception, 500 because the handler looked for failed_shards, which the SQLite
backend does not send). The MCP passed "HTTP 500 ERR_ES: Internal Server Error" on, so the calling model could not tell what
to change. The coordinator's call of 2026-12-28: answer 400 ERR_Q with a reason, and leave upstream parity for these.

| File | Change | Why |
|---|---|---|
| `API/queryparser.py` | `criterion_pair`: a criterion that is not an object (a string, a number, null) or an empty object inside q answers 400 ERR_Q with the reason; a list keeps upstream's text (`LIST_WHERE_OBJECT`); q itself empty or null raises IndexError as before (a lookup endpoint reads it as no q). An operator's value that is not an object of a field (`{"_text_any": "pool"}`), and `_and` or `_or` given something other than a list, answer 400 with the shape to send, the caller's own value in it. `QueryParser.operator_inside`: a field whose value is an object of the grammar's operators answers 400 with the caller's query turned the right way round (`{"_text_any":{"patent_title":"pool"}}`, two operators as an `_and`); an object of other keys goes to the backend as before, so an Elasticsearch match object such as `{"query": ..., "operator": "and"}` keeps working | each of these was a 500; the reason tells a person or a model what to send |
| `API/exceptions.py` | parsing_exception and query_shard_exception answer 400 ERR_Q (`parsing_reason`, `shard_reason`: the operator inside the field, a nested field written as an object, a sort order, `_begins` or `_contains` on a date field ("Date fields take _gte, _lte, _gt, _lt or an exact date") or on a number or boolean field, a sort on a field the data cannot sort on); failed_shards read with a fallback to root_cause (Elasticsearch's number_format_exception inside it stays upstream's 400); every X-Status-Reason made one line of printable ASCII, at most 400 characters (`header_text`), so a reason Django cannot encode cannot turn a 400 into a 500; one line in the API log for each answer of 500 or more (`log_server_error`: method, path without the query string, exception class and a short message with emails, IP addresses and long key-like tokens replaced; never the body) | the 500s that remain can be told apart later, the POST ones included |
| `lapse_accounts/public.py` | `/docs/errors/ERR_Q` lists the three shapes; `/docs/errors/ERR_ES` no longer names prefix and wildcard on numeric, date and boolean fields | they answer 400 now |
| `lapse_tools/compat/run_contract.py` | `expected_status`: the documented doc bug (ex4_DOC_BUG_field_outside_operator) expects 400 ERR_Q; the report's note names upstream's 500 ERR_ES | the daily contract probe (patentref ops/systemd/contract-probe.sh runs this file from the fork clone) and deploy_release.sh's contract check read the new expectation from the same commit as the new answer |

Tests: `lapse_accounts/tests/test_ap_q_shapes.py` (new, 48): the operator inside the field for _text_any, _text_all, _gte,
_contains, _text_phrase and _begins (on assignees.assignee_organization, applicants.applicant_organization, patent_date and
patent_title, as the logged calls sent them), two operators inside one field, one inside an `_and` or an `_or`, `_or` inside
a field, a POST body, an object of other keys (from the backend); the plain value of each operator, `_and` and `_or` not
given a list, a string, a number, null or an empty object as a criterion, `_neq` given a plain value; the list keeping
upstream's text; a non-ASCII value shown as ASCII; `_contains` and `_begins` on patent_date (alone and inside an `_and`) and
`_begins` on withdrawn; ten well-formed queries giving the same rows (the Elasticsearch match object included); every
contract example with the upstream parser's recorded query parsing to that same query; the doc bug's own reason; the
contract runner's expectation; the reasons alone and Elasticsearch's failed_shards; the log line of an unexpected 500 and of
an Elasticsearch-shaped 500 (one line each, no query text, email, address or key) and none for a 400.
