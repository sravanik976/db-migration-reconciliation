# dbmig: Database Migration & Reconciliation Framework

![ci](https://github.com/sravanik976/db-migration-reconciliation/actions/workflows/ci.yml/badge.svg)

A Python CLI for moving a legacy relational schema into a new PostgreSQL
database. It masks PII on the way, then proves the copy is complete and
correct with automated reconciliation.

It covers the steps I've had to repeat by hand on Oracle and PostgreSQL
migrations: reflect the source, map the types, rename the cryptic columns,
copy in batches that can survive a dropped connection, keep clear-text PII
out of non-production copies, and produce reconciliation evidence that
someone can sign off on.

```
            ┌──────────── dbmig ─────────────────────────────────────┐
 legacy     │ inspect   reflect schema, row counts, PII scan         │     target
 (crm)  ───►│ plan      type mapping + renames -> target DDL         │──► (core)
 Oracle /   │ migrate   keyset batches, convert + mask, checkpoints  │    PostgreSQL
 Postgres   │ reconcile counts, row checksums, profiles, leak check  │
            └────────────────────────────┬───────────────────────────┘
                                         ▼
                              reports/*.html | *.md | *.json
```

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

make up            # source (5434) and target (5435) Postgres in Docker
make seed          # ~60k rows of fake customers, accounts, transactions, employees
make inspect       # tables, load order, PII scan
make plan          # the DDL that would run on the target
make migrate       # schema + data + reconciliation, non-zero exit on any failure
```

`MASKING_SECRET` is the HMAC key for masking. The Makefile sets a dev value;
in a real run it comes from a secrets manager.

## What it does

### 1. Inspect + PII scan

```
$ dbmig inspect
 #  table                 rows  pk          -> target               masked
 1  branches                25  branch_id   core.branches           -
 2  customers            5,000  cust_id     core.customers          first_nm, last_nm, ssn, dob, email, phone, addr_line1
 3  employees              158  emp_id      core.employees          full_nm, ssn, email, hire_dt
 4  accounts             7,732  acct_id     core.accounts           acct_no
 5  transactions        47,006  txn_id      core.transactions       -

PII scan: 11 column(s) look like PII, 0 without a masking rule
  ok   customers.ssn                ssn / national id        tokenize
  ...
```

Columns are matched by name against PII patterns (SSN, email, phone, DOB,
names, addresses, account numbers, ...). `inspect` exits with code 2 if any
of them has no masking rule, so a pipeline can't move clear-text PII just
because nobody wrote a rule for a new column.

### 2. Schema migration

Tables are reflected with SQLAlchemy and recreated on the target:

| Source | Target |
|---|---|
| `NUMBER(p,0)` / `NUMERIC(p,0)` | `SMALLINT` (p ≤ 4), `INTEGER` (p ≤ 9), `BIGINT` (p ≤ 18), else `NUMERIC(p)` |
| `NUMBER(p,s)` | `NUMERIC(p,s)` |
| bare Oracle `NUMBER` | `NUMERIC` |
| Oracle `DATE` | `TIMESTAMP` (Oracle `DATE` has a time part) |
| `VARCHAR2` / `NVARCHAR2` | `VARCHAR(n)` |
| `CLOB` / `NCLOB` | `TEXT` |
| `BLOB` / `RAW` | `BYTEA` |
| `BINARY_DOUBLE` / `FLOAT` | `DOUBLE PRECISION` |
| `CHAR(1)` Y/N flag with `convert: yn_to_bool` | `BOOLEAN` |

Columns and tables can be renamed in config (`cust_id` → `customer_id`).
Primary keys are created with the tables. Foreign keys and indexes, including
unique constraints, are created **after** the data load: it's faster, and the
load order doesn't have to deal with self-references (`employees.mgr_emp_id`).
Load order is a topological sort of the FK graph.

### 3. Data migration with masking

Rows are copied in primary-key order with keyset pagination
(`WHERE pk > :last ORDER BY pk LIMIT n`), so the last batch costs the same as
the first. Each batch insert and its checkpoint (`_dbmig.table_runs`) commit
in the same target transaction. After a failure, `--resume` continues from the
last committed key.

```yaml
customers:
  columns:
    first_nm:   {rename: first_name, mask: {strategy: fake_name, kind: first}}
    ssn:        {mask: {strategy: tokenize, keep_last: 4}}       # 455-60-1046 -> 656-14-1046
    dob:        {rename: birth_year_date, mask: {strategy: generalize, to: year}}
    email:      {mask: {strategy: tokenize, format: email}}      # -> u_f2ee444bd0@example.com
    phone:      {mask: {strategy: partial, keep_last: 4}}        # -> XXX-XXX-9164
    addr_line1: {rename: address_line1, mask: {strategy: redact, value: "[REDACTED]"}}
    active_flg: {rename: is_active, convert: yn_to_bool}
```

| Strategy | Output | Keeps |
|---|---|---|
| `hash` | HMAC-SHA256 hex, configurable length | uniqueness, joinability |
| `tokenize` | same shape: digits→digits, letters→letters, separators kept; or `format: email` | format, uniqueness, optional last N |
| `partial` | `XXX-XXX-1234` | last N characters |
| `fake_name` | realistic first / last / full name | readability for testers |
| `generalize` | date → year or month; number → bucket | coarse analytics |
| `date_shift` | date ± random days, keyed on another column | intervals between an entity's dates |
| `redact` / `null` | constant / NULL | nothing |

All strategies are **deterministic** HMACs with a secret key. The same input
always masks to the same output, so foreign keys and joins on masked columns
still work, and masked values can't be reversed or rebuilt with a dictionary
without the key. Determinism also makes masked data verifiable (see below).

### 4. Reconciliation

| Check | How | Catches |
|---|---|---|
| `row_count` | `COUNT(*)` on both sides | lost or duplicated rows |
| `checksum` | both tables streamed in key order and merge-joined. Each row is hashed **after applying the same rename/convert/mask plan to the source row**, so masked columns are verified exactly too | missing keys, extra keys, changed values; names the key and the columns that differ |
| `profile.*` | SQL aggregates on each side: null count, distinct count, min, max, sum | truncation, rounding, type and encoding problems; cheap enough for very large tables with checksum off |
| `pii_leak` | every row: does the target still hold its own clear-text source value? (or: search the target for N sampled source values) | masking not applied, or skipped on a code path |

Output goes to `reports/` as JSON (for pipelines) and Markdown + HTML (for
people). Any failed check gives exit code 1.

```
| Table        | Target            | Rows (src / tgt) | Checksum | Profile checks | PII leak checks | Result |
|--------------|-------------------|------------------|----------|----------------|-----------------|--------|
| customers    | core.customers    | 5,000 / 5,000    | match    | 34/34          | 4/4             | PASS   |
| transactions | core.transactions | 47,006 / 47,006  | match    | 27/27          | 0/0             | PASS   |
```

and when something is wrong:

```
- `transactions` checksum: different: 1 [{'key': ['900000000001'], 'columns': ['amount']}]
- `transactions.amount` profile.sum: source=-2001646.68 target=-2001646.67
- `customers.ssn` pii_leak: 1 clear-text source value(s) found in target
```

## Tests

```bash
make test
```

- unit: every masking strategy, type mapping (including Oracle types), FK
  load ordering, converters, value normalisation, config validation, PII
  classifier
- integration (real PostgreSQL, throwaway databases): full run reconciles
  clean; no clear-text PII in the target; re-running is idempotent; a changed
  amount, a deleted row and an unmasked SSN are each caught by the right
  check; a load that fails halfway resumes from its checkpoint and still
  reconciles

CI runs lint, all tests, and a 60k-row end-to-end migration on every push,
and uploads the reconciliation report as a build artifact.

## Oracle sources

Install `pip install -e ".[oracle]"` and use an `oracle+oracledb://` URL for
the source. Type mapping for Oracle types is covered by unit tests. Keyset
paging avoids row-value comparisons, so composite primary keys work on Oracle
too.

## Layout

```
dbmigrator/
  cli.py          click commands
  config.py       YAML + ${ENV:-default} expansion, validation
  introspect.py   reflection, FK-ordered load plan
  typemap.py      source -> target type mapping
  plan.py         per-table rename / convert / mask plan (shared by loader and reconciler)
  masking.py      masking strategies
  converters.py   value conversions (yn_to_bool, trim, ...)
  schema.py       DDL: tables, then FKs and indexes after load
  loader.py       keyset batch copy with checkpoints
  state.py        _dbmig.table_runs progress log
  reconcile.py    count / checksum / profile / PII leak checks
  report.py       JSON, Markdown, HTML output
  pii.py          PII column scanner
config/migration.yaml
source_init/      legacy schema DDL
scripts/          fake data generator
```
