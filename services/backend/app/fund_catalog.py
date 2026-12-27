"""Versioned Tushare fund directory, shared by authenticated BYQ consumers."""

from collections import Counter
from contextlib import contextmanager
import logging
from math import isfinite
import re
from unicodedata import normalize
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError

from . import data_provider as dp
from .db import PgStoreMixin, execute, fetch_one


MARKETS = ("E", "O")
STATUSES = ("L", "D", "I")
CATEGORY_LABELS = {"ETF": "ETF", "LOF": "LOF", "QDII": "QDII", "股票型": "equity", "混合型": "mixed",
               "债券型": "bond", "货币型": "money_market"}
CATEGORIES = ("ETF", "LOF", "equity", "mixed", "bond", "money_market", "QDII")
TEXT_FIELDS = ("name", "management", "custodian", "fund_type", "invest_type", "type", "benchmark")
DATE_FIELDS = ("found_date", "due_date", "list_date", "issue_date", "delist_date", "purc_startdate", "redm_startdate")
FEE_FIELDS = ("m_fee", "c_fee")
BASIC_FIELDS = ("ts_code", "market", "status", *TEXT_FIELDS, *DATE_FIELDS, *FEE_FIELDS)
MANAGER_FIELDS = ("ts_code", "name", "ann_date", "begin_date", "end_date")
PAGE_SIZE = 2000
MAX_PAGES = 32
LEASE_SECONDS = 180
MAX_ATTEMPTS = 3
_SYMBOL = re.compile(r"[0-9]{6}\.(?:SH|SZ|OF)")
_HISTORICAL_SYMBOL = re.compile(r"[0-9]{7}\.(?:SH|SZ|OF)")
_SHARE_SUFFIX = re.compile(r"^(.+?)[ \-]?([ACDEHIYR])(?:类)?$")
_LOG = logging.getLogger(__name__)


class FundCatalogNotFound(LookupError):
    pass


class FundCatalogConflict(Exception):
    pass


class FundCatalogLeaseLost(Exception):
    pass


class IncompleteFundCatalog(dp.ProviderProtocolError):
    pass


def _symbol(value, *, historical=False):
    if not isinstance(value, str) or not (
        _SYMBOL.fullmatch(value) or (historical and _HISTORICAL_SYMBOL.fullmatch(value))
    ):
        raise ValueError("invalid fund catalog code")
    return value


def _provider_text(value, field):
    if value is None:
        return None
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise dp.ProviderProtocolError(f"invalid fund catalog {field}")
    value = value.strip()
    if len(value) > (1024 if field == "benchmark" else 256):
        raise dp.ProviderProtocolError(f"oversized fund catalog {field}")
    return value or None


def _provider_fee(value, field):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise dp.ProviderProtocolError(f"invalid fund catalog {field}")
    try:
        number = float(value)
    except (ValueError, TypeError) as error:
        raise dp.ProviderProtocolError(f"invalid fund catalog {field}") from error
    if not isfinite(number) or number < 0:
        raise dp.ProviderProtocolError(f"invalid fund catalog {field}")
    return number


def _date(value, field):
    parsed = dp._optional_provider_date(value, field)
    return f"{parsed[:4]}-{parsed[4:6]}-{parsed[6:]}" if parsed else None


def _categories(row):
    fund_type = row["fund_type"] or ""
    labels = " ".join(row[key] or "" for key in ("name", "type", "fund_type", "invest_type")).upper()
    return [category for category, applies in (
        ("ETF", bool(re.search(r"ETF|交易型开放式指数", labels)) and "联接" not in labels and "连接" not in labels),
        ("LOF", "LOF" in labels or "上市开放式基金" in labels),
        ("equity", "股票型" in fund_type),
        ("mixed", "混合型" in fund_type),
        ("bond", "债券型" in fund_type),
        ("money_market", "货币型" in fund_type or "货币市场" in labels),
        ("QDII", "QDII" in labels),
    ) if applies]


def _basic_row(raw, market, status):
    code = raw["ts_code"]
    try:
        _symbol(code, historical=status == "D")
    except ValueError as error:
        raise dp.ProviderProtocolError("fund catalog returned invalid code") from error
    if code.endswith(".OF") != (market == "O") or (raw["market"], raw["status"]) != (market, status):
        raise dp.ProviderProtocolError("fund catalog returned a row outside its market/state shard")
    row = dict(ts_code=code, market=market, status=status)
    row.update((key, _provider_text(raw[key], key)) for key in TEXT_FIELDS)
    row.update((key, _date(raw[key], key)) for key in DATE_FIELDS)
    row.update((key, _provider_fee(raw[key], key)) for key in FEE_FIELDS)
    if not row["name"]:
        raise dp.ProviderProtocolError("fund catalog name is missing")
    row["missing_fields"] = [key for key in BASIC_FIELDS if row[key] is None]
    row["categories"] = _categories(row)
    row["lifecycle_warnings"] = []
    if status == "L" and row["delist_date"]:
        row["lifecycle_warnings"].append("listed_status_with_delist_date")
    if _HISTORICAL_SYMBOL.fullmatch(code):
        row["lifecycle_warnings"].append("historical_provider_code")
    return row


def _manager_row(raw, code):
    if raw["ts_code"] != code:
        raise dp.ProviderProtocolError("fund manager returned another fund code")
    row = {"ts_code": code, "name": _provider_text(raw["name"], "name")}
    row.update((key, _date(raw[key], key)) for key in MANAGER_FIELDS[2:])
    row["missing_fields"] = [key for key in ("name", "ann_date", "begin_date") if row[key] is None]
    row["date_conflict"] = bool(row["begin_date"] and row["end_date"] and row["end_date"] < row["begin_date"])
    return row


def _page(provider, endpoint, params, fields, project):
    keys, raw, proof = provider._fetch_bounded_dataset(endpoint, params, fields, PAGE_SIZE)
    if (raw or keys) and (len(keys) != len(fields) or set(keys) != set(fields)):
        raise dp.ProviderProtocolError("fund catalog returned unexpected columns")
    if any(len(row) != len(keys) for row in raw):
        raise dp.ProviderProtocolError("fund catalog returned malformed rows")
    return [project(dict(zip(keys, row, strict=True))) for row in raw], proof


def _pages(provider, endpoint, params, fields, project, checkpoint, maximum, *, verify_tail=False):
    def read(offset):
        checkpoint()
        return _page(provider, endpoint, {**params, "offset": offset, "limit": PAGE_SIZE}, fields, project)

    for page in range(maximum):
        offset = page * PAGE_SIZE
        rows, proof = read(offset)
        yield rows, proof
        if len(rows) < PAGE_SIZE:
            if verify_tail and rows:
                tail, tail_proof = read(offset + len(rows))
                if tail:
                    raise IncompleteFundCatalog("fund catalog returned rows after a short terminal page")
                yield tail, tail_proof
            return
    raise IncompleteFundCatalog("fund catalog pagination limit reached")


@dp._observe_access("fund_basic")
def _fetch_catalog(provider, checkpoint):
    rows = {}
    shards = []
    proofs = []
    missing = Counter()
    warnings = Counter()
    for market in MARKETS:
        for status in STATUSES:
            count = 0
            fingerprints = []
            for batch, proof in _pages(provider, "fund_basic", {"market": market, "status": status},
                                       BASIC_FIELDS, lambda row: _basic_row(row, market, status),
                                       checkpoint, MAX_PAGES, verify_tail=True):
                fingerprints.append(proof.request_fingerprint)
                proofs.append(proof)
                for row in batch:
                    code = row["ts_code"]
                    if code in rows:
                        raise IncompleteFundCatalog("fund catalog returned overlapping pages or states")
                    rows[code] = row
                    missing.update(row["missing_fields"])
                    warnings.update(row["lifecycle_warnings"])
                count += len(batch)
            if status in {"L", "D"} and count == 0:
                raise IncompleteFundCatalog("expected domestic fund catalog shard was empty")
            shards.append(dict(market=market, status=status, row_count=count, page_count=len(fingerprints),
                               request_fingerprints=fingerprints))
    coverage = dict(provider="tushare", endpoint="fund_basic", shards=shards, row_count=len(rows),
                    missing_fields={field: missing[field] for field in BASIC_FIELDS},
                    lifecycle_warnings=dict(warnings))
    return (rows, coverage), proofs


def fetch_catalog(provider, checkpoint):
    return _fetch_catalog(provider, checkpoint)[0]


@dp._observe_access("fund_manager")
def _fetch_managers(provider, code):
    rows = {}
    proofs = []
    for batch, proof in _pages(provider, "fund_manager", {"ts_code": code}, MANAGER_FIELDS,
                           lambda row: _manager_row(row, code), lambda: None, 4):
        proofs.append(proof)
        for row in batch:
            identity = tuple(row[key] for key in MANAGER_FIELDS)
            if identity in rows:
                raise IncompleteFundCatalog("fund manager returned overlapping records")
            rows[identity] = row
    ordered = sorted(rows.values(), key=lambda row: (row["begin_date"] or "", row["ann_date"] or "", row["name"] or ""),
                     reverse=True)
    return ordered, proofs


def fetch_managers(provider, code):
    return _fetch_managers(provider, code)[0]


_VERSION_SQL = """SELECT version_id,published_at,row_count,mode,coverage,changes
                  FROM fund_catalog_versions ORDER BY sequence DESC LIMIT 1"""


def read_version(store):
    with store.engine.connect() as connection:
        return fetch_one(connection, _VERSION_SQL)


@contextmanager
def _snapshot(store):
    with store.engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
        with connection.begin():
            execute(connection, "SET TRANSACTION READ ONLY")
            yield connection


def screen_rows(store, symbol=None, market="O"):
    """Read the currently observed live universe and its exact version together."""
    if market not in MARKETS:
        raise ValueError("invalid fund market")
    if symbol is not None:
        _symbol(symbol)
    with _snapshot(store) as connection:
        version = fetch_one(connection, _VERSION_SQL)
        rows = execute(connection, """
            SELECT payload FROM fund_catalog_current WHERE market=:market AND status='L'
            AND (CAST(:symbol AS TEXT) IS NULL OR code=:symbol) ORDER BY code""",
            {"market": market, "symbol": symbol})
        return [row["payload"] for row in rows], version


def _share_group(row):
    name = normalize("NFKC", row["name"]).upper()
    suffix = _SHARE_SUFFIX.fullmatch(name)
    if suffix is None or not row["management"] or not row["fund_type"]:
        return None
    stem = re.sub(r"\s+", "", suffix.group(1)).rstrip("-")
    if not stem:
        return None
    return "\x1f".join((row["market"], row["management"], row["fund_type"], stem))


class FundCatalogStore(PgStoreMixin):
    SCHEMA_DDL = [
        """CREATE TABLE IF NOT EXISTS fund_catalog_versions (
            sequence BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
            version_id TEXT PRIMARY KEY,
            published_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            row_count INTEGER NOT NULL CHECK (row_count > 0),
            mode TEXT NOT NULL CHECK (mode IN ('full','incremental')),
            coverage JSONB NOT NULL,
            changes JSONB NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS fund_catalog_current (
            code TEXT PRIMARY KEY,
            market TEXT NOT NULL CHECK (market IN ('E','O')),
            status TEXT NOT NULL CHECK (status IN ('L','D','I')),
            name TEXT NOT NULL,
            management TEXT,
            share_group TEXT,
            payload JSONB NOT NULL
        )""",
        """CREATE INDEX IF NOT EXISTS fund_catalog_current_scope
            ON fund_catalog_current (market,status,code)""",
        """CREATE INDEX IF NOT EXISTS fund_catalog_share_group
            ON fund_catalog_current (share_group,code) WHERE share_group IS NOT NULL""",
        """CREATE TABLE IF NOT EXISTS fund_catalog_changes (
            version_id TEXT NOT NULL REFERENCES fund_catalog_versions(version_id),
            code TEXT NOT NULL,
            change TEXT NOT NULL CHECK (change IN ('added','updated','status_changed')),
            previous JSONB,
            current JSONB NOT NULL,
            PRIMARY KEY (version_id,code)
        )""",
        """CREATE INDEX IF NOT EXISTS fund_catalog_changes_code ON fund_catalog_changes (code)""",
        """CREATE TABLE IF NOT EXISTS fund_catalog_runs (
            run_id TEXT PRIMARY KEY,
            mode TEXT NOT NULL CHECK (mode IN ('full','incremental')),
            status TEXT NOT NULL CHECK (status IN ('queued','running','completed','failed')),
            requested_by TEXT NOT NULL,
            requested_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            started_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            version_id TEXT REFERENCES fund_catalog_versions(version_id),
            attempt INTEGER NOT NULL DEFAULT 0,
            claim_id TEXT,
            lease_until TIMESTAMPTZ,
            error TEXT
        )""",
        """CREATE UNIQUE INDEX IF NOT EXISTS fund_catalog_one_active_run
            ON fund_catalog_runs ((true)) WHERE status IN ('queued','running')""",
        """CREATE TABLE IF NOT EXISTS fund_catalog_managers (
            code TEXT PRIMARY KEY REFERENCES fund_catalog_current(code),
            retrieved_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            items JSONB NOT NULL
        )""",
    ]
    _RUN_COLUMNS = "run_id,mode,status,requested_at,started_at,completed_at,error,version_id"

    def version(self):
        return read_version(self)

    def screen_rows(self, symbol=None, market="O"):
        return screen_rows(self, symbol=symbol, market=market)

    def list(self, *, q="", market=None, status=None, category=None, limit=50, offset=0):
        q = q.strip()
        if len(q) > 100 or "\x00" in q or market not in (None, *MARKETS) or status not in (None, *STATUSES):
            raise ValueError("invalid fund catalog filters")
        if category not in (None, *CATEGORIES) or not 1 <= limit <= 100 or not 0 <= offset <= 500_000:
            raise ValueError("invalid fund catalog category or pagination")
        predicates = """
            WHERE (CAST(:market AS TEXT) IS NULL OR market=:market)
            AND (CAST(:status AS TEXT) IS NULL OR status=:status)
            AND (CAST(:category AS TEXT) IS NULL OR jsonb_exists(payload->'categories', :category))
            AND (:q = '' OR strpos(code,:code_q) > 0 OR strpos(lower(name),:q) > 0
                 OR strpos(lower(management),:q) > 0)
        """
        params = dict(market=market, status=status, category=category, q=q.lower(), code_q=q.upper(),
                      limit=limit, offset=offset)
        with _snapshot(self) as connection:
            version = fetch_one(connection, _VERSION_SQL)
            total = fetch_one(connection, "SELECT COUNT(*) AS total FROM fund_catalog_current " + predicates, params)
            rows = execute(connection, "SELECT payload FROM fund_catalog_current " + predicates
                           + " ORDER BY code LIMIT :limit OFFSET :offset", params)
        return dict(version=version, items=[row["payload"] for row in rows],
                    total=total["total"], limit=limit, offset=offset)

    def detail(self, code):
        code = _symbol(code, historical=True)
        with _snapshot(self) as connection:
            version = fetch_one(connection, _VERSION_SQL)
            fund = fetch_one(connection, "SELECT payload,share_group FROM fund_catalog_current WHERE code=:code",
                             {"code": code})
            if fund is None:
                raise FundCatalogNotFound("fund code is absent from the published catalog")
            history = execute(connection, """
                SELECT versions.version_id,published_at,change,previous,current
                FROM fund_catalog_changes JOIN fund_catalog_versions AS versions USING (version_id)
                WHERE code=:code ORDER BY versions.sequence DESC""", {"code": code})
            shares = execute(connection, """SELECT payload FROM fund_catalog_current
                WHERE share_group=:share_group AND code<>:code ORDER BY code LIMIT 50""",
                {"code": code, "share_group": fund["share_group"]})
        return dict(version=version, fund=fund["payload"], history=history,
                    share_classes=[row["payload"] for row in shares],
                    share_class_coverage="name_match_only" if shares else "unverified")

    def status(self):
        with _snapshot(self) as connection:
            version = fetch_one(connection, _VERSION_SQL)
            runs = execute(connection, f"""
                SELECT {self._RUN_COLUMNS} FROM fund_catalog_runs ORDER BY requested_at DESC LIMIT 20""")
        return dict(version=version, runs=runs)

    def enqueue(self, mode, *, actor):
        if mode not in ("full", "incremental"):
            raise ValueError("fund catalog synchronization mode must be full or incremental")
        with self._transaction() as connection:
            execute(connection, "SELECT pg_advisory_xact_lock(hashtextextended('fund-catalog-run.v1',0))")
            current = fetch_one(connection, f"""SELECT {self._RUN_COLUMNS} FROM fund_catalog_runs
                                               WHERE status IN ('queued','running')""")
            if current:
                if current["mode"] != mode:
                    raise FundCatalogConflict("a fund catalog synchronization is already active")
                return current
            if mode == "incremental" and not fetch_one(connection, _VERSION_SQL):
                raise FundCatalogConflict("publish a full fund catalog before incremental synchronization")
            return fetch_one(connection, f"""INSERT INTO fund_catalog_runs (run_id,mode,status,requested_by)
                VALUES (:run_id,:mode,'queued',:actor) RETURNING {self._RUN_COLUMNS}""",
                dict(run_id=uuid4().hex, mode=mode, actor=actor))

    def claim(self):
        with self._transaction() as connection:
            execute(connection, """UPDATE fund_catalog_runs
                SET status='failed',completed_at=clock_timestamp(),error='worker_lease_expired',
                    claim_id=NULL,lease_until=NULL
                WHERE status='running' AND lease_until<=clock_timestamp() AND attempt>=:max_attempts""",
                {"max_attempts": MAX_ATTEMPTS})
            return fetch_one(connection, """
                WITH candidate AS (
                    SELECT run_id FROM fund_catalog_runs
                    WHERE status='queued' OR (status='running' AND lease_until<=clock_timestamp())
                    ORDER BY requested_at LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE fund_catalog_runs AS run
                SET status='running',started_at=COALESCE(started_at,clock_timestamp()),
                    attempt=attempt+1,claim_id=:claim_id,
                    lease_until=clock_timestamp()+ :lease_seconds * interval '1 second'
                FROM candidate WHERE run.run_id=candidate.run_id RETURNING run.run_id,run.mode,run.claim_id""",
                dict(claim_id=uuid4().hex, lease_seconds=LEASE_SECONDS))

    def checkpoint(self, run):
        result = self._execute("""UPDATE fund_catalog_runs
            SET lease_until=clock_timestamp()+ :lease_seconds * interval '1 second'
            WHERE run_id=:run_id AND status='running' AND claim_id=:claim_id AND lease_until>clock_timestamp()
            RETURNING run_id""", {**run, "lease_seconds": LEASE_SECONDS})
        if not result:
            raise FundCatalogLeaseLost()

    def publish(self, run, rows, coverage):
        with self._transaction() as connection:
            active = fetch_one(connection, """
                SELECT run_id FROM fund_catalog_runs WHERE run_id=:run_id AND status='running'
                AND claim_id=:claim_id AND lease_until>clock_timestamp() FOR UPDATE""", run)
            if not active:
                raise FundCatalogLeaseLost()
            previous = {row["code"]: row["payload"] for row in
                        execute(connection, "SELECT code,payload FROM fund_catalog_current")}
            if previous.keys() - rows.keys():
                raise IncompleteFundCatalog("previously published codes were absent from all observed shards")
            changes = Counter()
            updates = []
            for code, current in rows.items():
                old = previous.get(code)
                if old == current:
                    continue
                change = ("added" if old is None else "status_changed" if old["status"] != current["status"]
                          else "updated")
                changes[change] += 1
                updates.append(dict(code=code, market=current["market"], status=current["status"],
                                    name=current["name"], management=current["management"],
                                    share_group=_share_group(current), change=change, previous=old, current=current))
            if not updates and run["mode"] == "incremental":
                current_version = fetch_one(connection, _VERSION_SQL)
                self._complete(connection, run, current_version["version_id"])
                return
            version_id = run["run_id"]
            execute(connection, """INSERT INTO fund_catalog_versions
                (version_id,row_count,mode,coverage,changes) VALUES (:version_id,:row_count,:mode,:coverage,:changes)""",
                dict(version_id=version_id, row_count=len(rows), mode=run["mode"], coverage=coverage,
                     changes={key: changes[key] for key in ("added", "updated", "status_changed")}))
            for start in range(0, len(updates), PAGE_SIZE):
                params = dict(version_id=version_id, batch=updates[start:start + PAGE_SIZE])
                execute(connection, """INSERT INTO fund_catalog_changes (version_id,code,change,previous,current)
                    SELECT :version_id,code,change,previous,current FROM jsonb_to_recordset(:batch)
                    AS row(code TEXT,change TEXT,previous JSONB,current JSONB)""", params)
                execute(connection, """INSERT INTO fund_catalog_current (code,market,status,name,management,share_group,payload)
                    SELECT code,market,status,name,management,share_group,current FROM jsonb_to_recordset(:batch)
                    AS row(code TEXT,market TEXT,status TEXT,name TEXT,management TEXT,share_group TEXT,current JSONB)
                    ON CONFLICT (code) DO UPDATE SET market=EXCLUDED.market,status=EXCLUDED.status,name=EXCLUDED.name,
                        management=EXCLUDED.management,share_group=EXCLUDED.share_group,payload=EXCLUDED.payload""", params)
            self._complete(connection, run, version_id)

    def _complete(self, connection, run, version_id):
        execute(connection, """UPDATE fund_catalog_runs
            SET status='completed',completed_at=clock_timestamp(),version_id=:version_id,claim_id=NULL,lease_until=NULL
            WHERE run_id=:run_id""", {"version_id": version_id, "run_id": run["run_id"]})

    def fail(self, run, error):
        self._execute("""UPDATE fund_catalog_runs
            SET status='failed',completed_at=clock_timestamp(),error=:error,claim_id=NULL,lease_until=NULL
            WHERE run_id=:run_id AND status='running' AND claim_id=:claim_id AND lease_until>clock_timestamp()""",
            {**run, "error": error})

    def run_next(self, provider_factory, *, stopping=lambda: False):
        run = self.claim()
        if run is None:
            return None

        def checkpoint():
            if stopping():
                raise InterruptedError()
            self.checkpoint(run)

        try:
            checkpoint()
            rows, coverage = fetch_catalog(provider_factory(), checkpoint)
            checkpoint()
            self.publish(run, rows, coverage)
        except FundCatalogLeaseLost:
            pass
        except (dp.ProviderError, InterruptedError, SQLAlchemyError) as error:
            if isinstance(error, SQLAlchemyError):
                _LOG.error("fund catalog publish failed with %s", type(error).__name__)
            self.fail(run, catalog_error(error))
        return run["run_id"]

    def managers(self, code):
        code = _symbol(code, historical=True)
        row = self._fetch_one("""SELECT items,retrieved_at FROM fund_catalog_current
            LEFT JOIN fund_catalog_managers USING(code) WHERE code=:code""", {"code": code})
        if row is None:
            raise FundCatalogNotFound("fund code is absent from the published catalog")
        coverage = "not_loaded" if row["items"] is None else "observed_only" if row["items"] else "missing"
        if _HISTORICAL_SYMBOL.fullmatch(code):
            coverage = "not_applicable"
        return dict(symbol=code, items=row["items"] or [], coverage=coverage, retrieved_at=row["retrieved_at"])

    def refresh_managers(self, code, provider_factory):
        code = _symbol(code)
        current = self.managers(code)
        if current["retrieved_at"] and self._fetch_one("""SELECT 1 FROM fund_catalog_managers
            WHERE code=:code AND retrieved_at>clock_timestamp()-interval '1 minute'""", {"code": code}):
            return current
        items = fetch_managers(provider_factory(), code)
        self._execute("""INSERT INTO fund_catalog_managers (code,items)
            VALUES (:code,:items) ON CONFLICT (code) DO UPDATE
            SET items=EXCLUDED.items,retrieved_at=EXCLUDED.retrieved_at""", {"code": code, "items": items})
        return self.managers(code)


def catalog_error(error):
    if isinstance(error, IncompleteFundCatalog):
        return "incomplete_catalog"
    if isinstance(error, dp.ProviderCredentialsMissing):
        return "provider_credentials_missing"
    if isinstance(error, dp.ProviderAuthorizationError):
        return "provider_denied"
    if isinstance(error, dp.ProviderRateLimited):
        return "provider_rate_limited"
    if isinstance(error, dp.ProviderProtocolError):
        return "provider_protocol_error"
    if isinstance(error, InterruptedError):
        return "worker_interrupted"
    if isinstance(error, SQLAlchemyError):
        return "catalog_storage_unavailable"
    return "provider_unavailable"
