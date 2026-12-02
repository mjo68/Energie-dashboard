#!/usr/bin/env python3
"""HomeWizard P1 meter logger.

Leest de lokale API (v1) van een HomeWizard P1 meter uit en slaat de metingen
op in een SQLite-database. Alleen de Python standaardbibliotheek is nodig.

Voorbereiding: zet in de HomeWizard Energy app de "Lokale API" aan
(Instellingen > Meters > jouw P1 meter > Lokale API).

Gebruik:
    python3 p1logger.py discover
    python3 p1logger.py now     --host 192.168.1.50
    python3 p1logger.py collect --host 192.168.1.50 --interval 10
    python3 p1logger.py serve   --host 192.168.1.50   # dashboard op :8080
    python3 p1logger.py stats   --days 14
    python3 p1logger.py export  --out metingen.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "p1.db")

# Kolom in de database -> veld in de API-respons
FIELDS = {
    "active_power_w": "active_power_w",
    "active_power_l1_w": "active_power_l1_w",
    "active_power_l2_w": "active_power_l2_w",
    "active_power_l3_w": "active_power_l3_w",
    "voltage_l1_v": "active_voltage_l1_v",
    "voltage_l2_v": "active_voltage_l2_v",
    "voltage_l3_v": "active_voltage_l3_v",
    "current_l1_a": "active_current_l1_a",
    "current_l2_a": "active_current_l2_a",
    "current_l3_a": "active_current_l3_a",
    "import_kwh": "total_power_import_kwh",
    "import_t1_kwh": "total_power_import_t1_kwh",
    "import_t2_kwh": "total_power_import_t2_kwh",
    "export_kwh": "total_power_export_kwh",
    "export_t1_kwh": "total_power_export_t1_kwh",
    "export_t2_kwh": "total_power_export_t2_kwh",
    "tariff": "active_tariff",
    "gas_m3": "total_gas_m3",
    "gas_timestamp": "gas_timestamp",
    "wifi_strength": "wifi_strength",
}

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS readings (
    ts INTEGER NOT NULL,            -- unix tijd (UTC, seconden)
    {", ".join(f"{col} {'TEXT' if col == 'gas_timestamp' else 'REAL'}" for col in FIELDS)},
    raw TEXT                        -- volledige JSON (alleen met --raw)
);
CREATE INDEX IF NOT EXISTS idx_readings_ts ON readings(ts);
CREATE TABLE IF NOT EXISTS device (
    host TEXT, product_type TEXT, product_name TEXT, serial TEXT,
    firmware_version TEXT, api_version TEXT, meter_model TEXT,
    smr_version INTEGER, seen_at INTEGER
);
-- historie uit SlimmemeterPortal.nl (ts = einde van het interval)
CREATE TABLE IF NOT EXISTS history_elec (
    ts INTEGER PRIMARY KEY,
    day TEXT NOT NULL,              -- YYYY-MM-DD waar het kwartier bij hoort
    import_kwh REAL, export_kwh REAL,
    import_t1_kwh REAL, import_t2_kwh REAL,
    export_t1_kwh REAL, export_t2_kwh REAL,
    reading_import_kwh REAL, reading_export_kwh REAL,
    temperature_c REAL
);
CREATE INDEX IF NOT EXISTS idx_history_elec_day ON history_elec(day);
CREATE TABLE IF NOT EXISTS history_gas (
    ts INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    gas_m3 REAL, reading_m3 REAL, temperature_c REAL
);
CREATE INDEX IF NOT EXISTS idx_history_gas_day ON history_gas(day);
-- laadpaaltransacties, opgeteld per dag (dag = datum in het laadrapport)
CREATE TABLE IF NOT EXISTS ev_daily (
    day TEXT PRIMARY KEY,
    kwh REAL NOT NULL,
    transactions INTEGER,
    reimbursement REAL,
    currency TEXT,
    chargepoint TEXT,
    imported_at INTEGER
);
-- wijzigingen in huis of gedrag (thermostaat, isolatie, ...) om voor/na te vergelijken
CREATE TABLE IF NOT EXISTS events (
    day TEXT PRIMARY KEY,
    label TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS solar_daily (
    day        TEXT PRIMARY KEY,   -- YYYY-MM-DD
    kwh        REAL,               -- opwek volgens de omvormer
    power_n    INTEGER,            -- aantal 5-minutenwaarden opgehaald
    fetched_at INTEGER
);
CREATE TABLE IF NOT EXISTS solar_power (
    ts  INTEGER PRIMARY KEY,       -- begin van het 5-minutenblok (unix, lokale tijd van de omvormer)
    day TEXT,
    w   REAL
);
-- ERE-marktprijs per ISO-week (Joulo, LRE-E spotmarkt), euro per ERE
CREATE TABLE IF NOT EXISTS ere_price (
    year INTEGER, week INTEGER,
    bid_eur REAL, offer_eur REAL, mid_eur REAL,
    updated_at TEXT, fetched_at INTEGER,
    PRIMARY KEY (year, week)
);
CREATE TABLE IF NOT EXISTS history_days (
    kind TEXT, day TEXT, n INTEGER, fetched_at INTEGER,
    PRIMARY KEY (kind, day)
);
"""

SMP_BASE = "https://app.slimmemeterportal.nl/userapi/v1"
ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


# --------------------------------------------------------------------------- API

def http_get_json(url: str, timeout: float = 5.0) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_device_info(host: str) -> dict:
    return http_get_json(f"http://{host}/api")


def get_data(host: str) -> dict:
    return http_get_json(f"http://{host}/api/v1/data")


# --------------------------------------------------------------------- discovery

def discover(timeout: float = 4.0) -> list[tuple[str, str]]:
    """Zoek HomeWizard apparaten via mDNS (_hwenergy._tcp). Geeft (naam, ip)."""
    found: list[tuple[str, str]] = []
    if not _has_cmd("dns-sd"):
        print("dns-sd niet gevonden (alleen beschikbaar op macOS). "
              "Zoek het IP-adres van je P1 meter in je router of de HomeWizard app.")
        return found

    browse = _run_for(["dns-sd", "-B", "_hwenergy._tcp", "local."], timeout)
    names = []
    for line in browse.splitlines():
        if " Add " in line and "_hwenergy._tcp." in line:
            name = line.split("_hwenergy._tcp.", 1)[1].strip()
            if name and name not in names:
                names.append(name)

    for name in names:
        lookup = _run_for(["dns-sd", "-L", name, "_hwenergy._tcp", "local."], 2.5)
        m = re.search(r"can be reached at (\S+?)\.?:(\d+)", lookup)
        if not m:
            continue
        hostname = m.group(1)
        try:
            ip = socket.gethostbyname(hostname)
        except OSError:
            ip = hostname
        found.append((name, ip))
    return found


def _has_cmd(cmd: str) -> bool:
    return any(os.access(os.path.join(p, cmd), os.X_OK)
               for p in os.environ.get("PATH", "").split(os.pathsep))


def _run_for(cmd: list[str], seconds: float) -> str:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        out, _ = proc.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        proc.terminate()
        out, _ = proc.communicate()
    return out or ""


# ---------------------------------------------------------------------- database

def open_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def save_reading(conn: sqlite3.Connection, data: dict, keep_raw: bool) -> None:
    cols = ["ts", *FIELDS.keys(), "raw"]
    values = [int(time.time())]
    for api_key in FIELDS.values():
        v = data.get(api_key)
        values.append(str(v) if api_key == "gas_timestamp" and v is not None else v)
    values.append(json.dumps(data) if keep_raw else None)
    conn.execute(
        f"INSERT INTO readings ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        values,
    )
    conn.commit()


def save_device(conn: sqlite3.Connection, host: str, info: dict, data: dict) -> None:
    conn.execute(
        "INSERT INTO device VALUES (?,?,?,?,?,?,?,?,?)",
        (host, info.get("product_type"), info.get("product_name"), info.get("serial"),
         info.get("firmware_version"), info.get("api_version"),
         data.get("meter_model"), data.get("smr_version"), int(time.time())),
    )
    conn.commit()


# ---------------------------------------------------------------------- commands

def resolve_host(args) -> str:
    host = args.host or os.environ.get("P1_HOST")
    if host:
        return host
    print("Geen --host opgegeven, zoeken op het netwerk...")
    devices = [d for d in discover() if "p1" in d[0].lower()] or discover()
    if not devices:
        sys.exit("Geen P1 meter gevonden. Geef het IP-adres op met --host of P1_HOST.")
    name, ip = devices[0]
    print(f"Gevonden: {name} op {ip}")
    return ip


def cmd_discover(args) -> None:
    devices = discover(args.timeout)
    if not devices:
        print("Geen HomeWizard apparaten gevonden.")
        return
    for name, ip in devices:
        print(f"{ip:16} {name}")


def cmd_now(args) -> None:
    host = resolve_host(args)
    try:
        data = get_data(host)
    except (urllib.error.URLError, OSError, ValueError) as e:
        sys.exit(f"Kan de P1 meter op {host} niet bereiken: {e}\n"
                 "Controleer het IP-adres en of 'Lokale API' aan staat in de HomeWizard app.")
    if args.json:
        print(json.dumps(data, indent=2))
        return
    print(f"Vermogen nu:      {data.get('active_power_w', '?')} W")
    print(f"Totaal afname:    {data.get('total_power_import_kwh', '?')} kWh")
    print(f"Totaal teruglev.: {data.get('total_power_export_kwh', '?')} kWh")
    if data.get("total_gas_m3") is not None:
        print(f"Gas:              {data['total_gas_m3']} m³")
    print(f"Tarief:           T{data.get('active_tariff', '?')}")


def connect_meter(host: str, db_path: str, interval: float) -> None:
    """Controleer de verbinding en leg de apparaatgegevens vast."""
    try:
        info = get_device_info(host)
        data = get_data(host)
    except (urllib.error.URLError, OSError, ValueError) as e:
        sys.exit(f"Kan de P1 meter op {host} niet bereiken: {e}\n"
                 "Controleer het IP-adres en of 'Lokale API' aan staat in de HomeWizard app.")
    conn = open_db(db_path)
    save_device(conn, host, info, data)
    conn.close()
    print(f"Verbonden met {info.get('product_name')} ({info.get('serial')}), "
          f"firmware {info.get('firmware_version')}. Opslaan in {db_path} "
          f"elke {interval:g}s.")


def collect_loop(host: str, db_path: str, interval: float, keep_raw: bool,
                 quiet: bool, stop: threading.Event) -> int:
    conn = open_db(db_path)
    count, failures = 0, 0
    next_at = time.monotonic()
    while not stop.is_set():
        try:
            data = get_data(host)
            save_reading(conn, data, keep_raw)
            count += 1
            failures = 0
            if not quiet:
                print(f"{datetime.now():%H:%M:%S}  {data.get('active_power_w', '?'):>7} W  "
                      f"afname {data.get('total_power_import_kwh')} kWh  "
                      f"terug {data.get('total_power_export_kwh')} kWh", flush=True)
        except (urllib.error.URLError, OSError, ValueError) as e:
            failures += 1
            print(f"{datetime.now():%H:%M:%S}  fout ({failures}x): {e}", file=sys.stderr, flush=True)

        # bij fouten steeds langer wachten (max 5 minuten)
        delay = interval if failures == 0 else min(300, interval * 2 ** min(failures, 8))
        next_at += delay
        stop.wait(max(0.0, next_at - time.monotonic()))
        if time.monotonic() - next_at > delay:  # achterstand: niet inhalen
            next_at = time.monotonic()
    conn.close()
    return count


def install_stop_handler() -> threading.Event:
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    return stop


def cmd_collect(args) -> None:
    host = resolve_host(args)
    connect_meter(host, args.db, args.interval)
    print("Stoppen met Ctrl+C.")
    stop = install_stop_handler()
    count = collect_loop(host, args.db, args.interval, args.raw, args.quiet, stop)
    print(f"\nGestopt. {count} metingen opgeslagen.")


# ----------------------------------------------------- historie (SlimmemeterPortal)

def load_env(path: str = ENV_PATH) -> None:
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


class SmpClient:
    """Client voor de SlimmemeterPortal UserAPI (max. 60 verzoeken per minuut)."""

    def __init__(self, key: str, min_gap: float = 1.05):
        self.key, self.min_gap, self._last = key, min_gap, 0.0

    def get(self, path: str):
        for attempt in range(6):
            wait = self._last + self.min_gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            req = urllib.request.Request(
                SMP_BASE + path, headers={"API-Key": self.key, "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    pause = int(e.headers.get("Retry-After") or 30)
                    print(f"  limiet bereikt, {pause}s wachten...", flush=True)
                    time.sleep(pause)
                    continue
                body = e.read().decode("utf-8", "replace")
                raise RuntimeError(f"HTTP {e.code} op {path}: {body}") from None
            except (urllib.error.URLError, OSError) as e:
                print(f"  netwerkfout ({e}), opnieuw proberen...", flush=True)
                time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"te veel mislukte pogingen voor {path}")


def nl_num(s):
    if s is None:
        return None
    try:
        return float(str(s).strip().replace(".", "").replace(",", "."))
    except ValueError:  # bv. "-" of "" voor ontbrekende waarden
        return None


def smp_ts(s: str) -> int:
    return int(datetime.strptime(s, "%d-%m-%Y %H:%M:%S %z").timestamp())


def _sum(*vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) if vals else None


def import_elec_day(conn, day_iso: str, usages: list) -> int:
    rows = []
    for u in usages:
        t1_in, t2_in = nl_num(u.get("delivery_low")), nl_num(u.get("delivery_high"))
        t1_out, t2_out = nl_num(u.get("returned_delivery_low")), nl_num(u.get("returned_delivery_high"))
        rows.append((smp_ts(u["time"]), day_iso, _sum(t1_in, t2_in), _sum(t1_out, t2_out),
                     t1_in, t2_in, t1_out, t2_out,
                     nl_num(u.get("delivery_reading_combined")),
                     nl_num(u.get("returned_delivery_reading_combined")),
                     nl_num(u.get("temperature"))))
    conn.executemany("INSERT OR REPLACE INTO history_elec VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def import_gas_day(conn, day_iso: str, usages: list) -> int:
    rows = [(smp_ts(u["time"]), day_iso, nl_num(u.get("delivery")),
             nl_num(u.get("delivery_reading")), nl_num(u.get("temperature"))) for u in usages]
    conn.executemany("INSERT OR REPLACE INTO history_gas VALUES (?,?,?,?,?)", rows)
    return len(rows)


# minimaal aantal intervallen voor een complete dag (zomertijd-dag heeft 92 kwartieren)
COMPLETE = {"elektriciteit": 92, "gas": 23}


def complete_n(kind: str, day: date) -> int:
    """Aantal intervallen waarboven een dag compleet is. Gas: elk uur, dus 24 (23 op de dag dat
    de zomertijd ingaat); anders bleef een laat geleverd uur 00:00 voorgoed ontbreken."""
    if kind != "gas":
        return COMPLETE[kind]
    t0 = datetime.combine(day, datetime.min.time()).timestamp()
    t1 = datetime.combine(date.fromordinal(day.toordinal() + 1), datetime.min.time()).timestamp()
    return min(24, round((t1 - t0) / 3600))


def sync_history(db_path: str, key: str, start: date, end: date, force: bool = False,
                 log=print, kinds=None) -> int:
    """Haal ontbrekende of onvolledige dagen op uit SlimmemeterPortal. Geeft het aantal
    dagen terug dat nu compleet binnen is gekomen."""
    client = SmpClient(key)
    conn = open_db(db_path)
    try:
        connections = client.get("/connections")
        done = {(k, d): n for k, d, n in conn.execute("SELECT kind, day, n FROM history_days")}
        complete = 0
        for c in connections:
            kind = c["connection_type"]
            if kinds and kind not in kinds:
                continue
            if kind not in COMPLETE:
                log(f"Aansluiting {c['meter_identifier']} ({kind}) overgeslagen.")
                continue
            c_start = datetime.strptime(c["start_date"], "%d-%m-%Y").date()
            c_end = datetime.strptime(c["end_date"], "%d-%m-%Y").date() if c.get("end_date") else end
            day, last = max(start, c_start), min(end, c_end)
            todo = []
            while day <= last:
                if force or done.get((kind, day.isoformat()), 0) < complete_n(kind, day):
                    todo.append(day)
                day = date.fromordinal(day.toordinal() + 1)
            log(f"{kind} ({c['meter_identifier']}): {len(todo)} dagen op te halen "
                f"(~{len(todo) * 1.05 / 60:.0f} min)")

            for i, day in enumerate(todo, 1):
                data = client.get(f"/connections/{c['meter_identifier']}/usage/{day:%d-%m-%Y}")
                usages = data.get("usages", [])
                n = (import_elec_day if kind == "elektriciteit" else import_gas_day)(
                    conn, day.isoformat(), usages)
                conn.execute("INSERT OR REPLACE INTO history_days VALUES (?,?,?,?)",
                             (kind, day.isoformat(), n, int(time.time())))
                conn.commit()
                complete += n >= complete_n(kind, day)
                if i % 10 == 0 or i == len(todo) or n < complete_n(kind, day):
                    note = "" if n >= complete_n(kind, day) else "  (onvolledig, volgende keer opnieuw)"
                    log(f"  {day.isoformat()}: {n} intervallen  [{i}/{len(todo)}]{note}")
        return complete
    finally:
        conn.close()


def cmd_import_history(args) -> None:
    load_env()
    key = args.api_key or os.environ.get("SMP_API_KEY")
    if not key:
        sys.exit("Geen API-sleutel. Zet SMP_API_KEY=... in .env naast dit script of gebruik --api-key.")
    parse = lambda s: datetime.strptime(s, "%Y-%m-%d").date()
    start = parse(args.start)
    end = parse(args.end) if args.end else datetime.now().date()
    kinds = {"stroom": ["elektriciteit"], "gas": ["gas"]}.get(args.kind)
    sync_history(args.db, key, start, end, args.force, log=lambda m: print(m, flush=True), kinds=kinds)
    conn = open_db(args.db)
    for kind, table in (("stroom", "history_elec"), ("gas", "history_gas")):
        n, first, last = conn.execute(f"SELECT COUNT(*), MIN(day), MAX(day) FROM {table}").fetchone()
        print(f"Historie {kind}: {n} intervallen, {first} t/m {last}")
    conn.close()


HISTORY_EVERY = 3 * 3600   # seconden tussen automatische historie-updates
HISTORY_DAYS = 7           # zoveel dagen terug opnieuw proberen als ze nog onvolledig zijn


def history_loop(db_path: str, stop: threading.Event) -> None:
    """Achtergrondtaak voor serve: haalt elke paar uur de dagen t/m gisteren op."""
    key = os.environ.get("SMP_API_KEY")
    if not key:
        print("Historie: geen SMP_API_KEY in .env, automatisch bijwerken staat uit.", flush=True)
        return
    while not stop.is_set():
        today = datetime.now().date()
        try:
            n = sync_history(db_path, key, date.fromordinal(today.toordinal() - HISTORY_DAYS),
                             date.fromordinal(today.toordinal() - 1), log=lambda m: None)
            if n:
                print(f"{datetime.now():%H:%M} historie bijgewerkt: {n} dag(en) compleet binnen.",
                      flush=True)
        except Exception as e:  # netwerk of portal; later opnieuw
            print(f"{datetime.now():%H:%M} historie bijwerken mislukt: {e}", flush=True)
        stop.wait(HISTORY_EVERY)


# ------------------------------------------------------------ laadpaal (auto)

def read_xlsx_rows(path: str) -> list[list]:
    """Minimale .xlsx-lezer (eerste werkblad) met alleen de standaardbibliotheek."""
    import zipfile
    from xml.etree import ElementTree as ET
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iterfind("m:si", ns):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{ns['m']}}}t")))
        sheets = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        root = ET.fromstring(z.read(sheets[0]))
    col_idx = lambda ref: sum((ord(ch) - 64) * 26 ** i
                              for i, ch in enumerate(reversed(re.match(r"[A-Z]+", ref).group()))) - 1
    rows = []
    for r in root.iterfind(".//m:sheetData/m:row", ns):
        vals: dict[int, object] = {}
        for c in r.iterfind("m:c", ns):
            t = c.get("t")
            if t == "inlineStr":
                v = "".join(x.text or "" for x in c.iter(f"{{{ns['m']}}}t"))
            else:
                v = c.findtext("m:v", None, ns)
                if v is not None and t == "s":
                    v = shared[int(v)]
            vals[col_idx(c.get("r"))] = v
        if vals:
            rows.append([vals.get(i) for i in range(max(vals) + 1)])
    return rows


def _parse_day(v) -> str:
    s = str(v).strip()
    if re.fullmatch(r"\d+(\.\d+)?", s):  # Excel-serienummer
        return date.fromordinal(date(1899, 12, 30).toordinal() + int(float(s))).isoformat()
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError(f"onbekende datum: {s!r}")


def _num(v):
    if v is None or str(v).strip() == "":
        return None
    s = str(v).strip()
    if "," in s:  # Nederlandse notatie
        s = s.replace(".", "").replace(",", ".")
    return float(s)


def cmd_import_ev(args) -> None:
    path = args.file
    if not path:
        import glob
        files = sorted(glob.glob(os.path.expanduser("~/Downloads/report_*.xlsx")), key=os.path.getmtime)
        if not files:
            sys.exit("Geen bestand opgegeven en geen ~/Downloads/report_*.xlsx gevonden.")
        path = files[-1]
    try:
        print(import_ev_file(args.db, path))
    except ValueError as e:
        sys.exit(str(e))


def import_ev_file(db_path: str, path: str, empty_ok: bool = False) -> str:
    """Importeer een laadpaalrapport; geeft een samenvatting terug. ValueError bij een fout."""
    rows = read_xlsx_rows(path)
    if not rows:
        if empty_ok:
            return "geen transacties in deze periode"
        raise ValueError(f"Leeg bestand: {path}")
    header = [str(h or "").strip().lower() for h in rows[0]]

    def col(*names):
        for n in names:
            for i, h in enumerate(header):
                if h.startswith(n):
                    return i
        return None

    c_day, c_kwh = col("datum"), col("energie")
    c_tx, c_eur, c_cur, c_cp = col("transacties"), col("te ontvangen"), col("munteenheid"), col("oplaadpunt")
    if c_day is None or c_kwh is None:
        raise ValueError(f"Kolommen 'Datum' en 'Energie (kWh)' niet gevonden in {path}. Kopregel: {rows[0]}")

    get = lambda r, i: r[i] if i is not None and i < len(r) else None
    per_day: dict[str, dict] = {}
    for r in rows[1:]:
        if get(r, c_day) in (None, "") or get(r, c_kwh) in (None, ""):
            continue
        d = per_day.setdefault(_parse_day(get(r, c_day)),
                               {"kwh": 0.0, "tx": 0, "eur": 0.0, "cur": get(r, c_cur), "cp": set()})
        d["kwh"] += _num(get(r, c_kwh)) or 0
        d["tx"] += int(_num(get(r, c_tx)) or 1)
        d["eur"] += _num(get(r, c_eur)) or 0
        if get(r, c_cp):
            d["cp"].add(get(r, c_cp))
    if not per_day:
        if empty_ok:
            return "geen transacties in deze periode"
        raise ValueError("Geen transacties gevonden.")

    first, last = min(per_day), max(per_day)
    conn = open_db(db_path)
    # het rapport is leidend voor zijn hele periode (ook correcties en verwijderde dagen)
    removed = conn.execute("DELETE FROM ev_daily WHERE day BETWEEN ? AND ?", (first, last)).rowcount
    now = int(time.time())
    conn.executemany("INSERT INTO ev_daily VALUES (?,?,?,?,?,?,?)", [
        (day, round(d["kwh"], 3), d["tx"], round(d["eur"], 2), d["cur"], "; ".join(sorted(d["cp"])), now)
        for day, d in per_day.items()])
    conn.commit()
    tot = sum(d["kwh"] for d in per_day.values())
    conn.close()
    return (f"{os.path.basename(path)}: {sum(d['tx'] for d in per_day.values())} transacties op "
            f"{len(per_day)} dagen, {tot:.1f} kWh, {first} t/m {last} "
            f"({removed} bestaande dagen vervangen).")


# Laadpaalportaal (EVC-net, bv. 50five). Inloggen gaat met een verificatiemail, dus dat doet
# de gebruiker zelf in de browser. Het dashboard opent daarna de exportlink in diezelfde browser;
# de server wacht tot het rapport in Downloads staat en importeert het.
EVC_URL_DEFAULT = "https://50five-snl.evc-net.com"
EV_STATE = {"lock": threading.Lock(), "waiting_since": None, "result": None, "ok": None}


def evc_base() -> str:
    return os.environ.get("EVC_URL", EVC_URL_DEFAULT).rstrip("/")


def ev_downloads_dir() -> str:
    return os.path.expanduser(os.environ.get("EV_DOWNLOAD_DIR", "~/Downloads"))


def ev_status(conn: sqlite3.Connection) -> dict:
    last = conn.execute("SELECT MAX(day) FROM ev_daily").fetchone()[0]
    row = conn.execute("SELECT value FROM meta WHERE key = 'ev_through'").fetchone()
    through = row[0] if row else None
    today = datetime.now().date()
    yesterday = date.fromordinal(today.toordinal() - 1)
    known = max(x for x in (last, through, f"{today.year}-01-01") if x)
    start = date.fromisoformat(known)
    q = urllib.parse.urlencode({
        "_formName": "default", "startDateField": f"{start:%d-%m-%Y}",
        "endDateField": f"{yesterday:%d-%m-%Y}", "typeField": "TransactionsPerOwnSpotPerDay",
        "cardField": "", "rechargeSpotField": "", "exportButton": "Exporteren"})
    with EV_STATE["lock"]:
        waiting, result, ok = EV_STATE["waiting_since"], EV_STATE["result"], EV_STATE["ok"]
    return {
        "last_day": last, "through": through, "start": start.isoformat(), "end": yesterday.isoformat(),
        "needed": known < yesterday.isoformat(),
        "login_url": f"{evc_base()}/Login/Login", "export_url": f"{evc_base()}/Transactions/List?{q}",
        "waiting": waiting is not None, "result": result, "ok": ok,
    }


def ev_watch_downloads(db_path: str, since: float, end_iso: str, timeout: float = 300) -> None:
    """Wacht op een nieuw report_*.xlsx in Downloads (na 'since') en importeer het."""
    import glob
    folder, deadline, msg, ok = ev_downloads_dir(), time.time() + timeout, None, False
    while time.time() < deadline:
        files = [f for f in glob.glob(os.path.join(folder, "report_*.xlsx"))
                 if os.path.getmtime(f) >= since - 2]
        if files:
            path = max(files, key=os.path.getmtime)
            size = -1
            while size != os.path.getsize(path):   # wacht tot de download klaar is
                size = os.path.getsize(path)
                time.sleep(1)
            try:
                msg = import_ev_file(db_path, path, empty_ok=True)
                conn = open_db(db_path)
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('ev_through', ?)", (end_iso,))
                conn.commit(); conn.close()
                ok = True
            except (ValueError, OSError, sqlite3.Error) as e:
                msg = f"Importeren mislukt: {e}"
            break
        time.sleep(2)
    else:
        msg = (f"Geen nieuw rapport gevonden in {folder}. Was je ingelogd? "
               "Je kunt het bestand ook met import-ev importeren.")
    print(f"{datetime.now():%H:%M} laadpaal: {msg}", flush=True)
    with EV_STATE["lock"]:
        EV_STATE.update(waiting_since=None, result=msg, ok=ok)


def ev_expect(db_path: str) -> dict:
    """Aangeroepen als de gebruiker op 'ophalen' klikt: start het wachten op de download."""
    conn = open_db(db_path)
    st = ev_status(conn)
    conn.close()
    with EV_STATE["lock"]:
        if EV_STATE["waiting_since"] is None:
            EV_STATE.update(waiting_since=time.time(), result=None, ok=None)
            threading.Thread(target=ev_watch_downloads, daemon=True,
                             args=(db_path, EV_STATE["waiting_since"], st["end"])).start()
    st["waiting"] = True
    return st


# --------------------------------------------------------- zonnepanelen (Growatt)

GROWATT_URL_DEFAULT = "https://openapi.growatt.com/v1/"


class GrowattClient:
    """Growatt OpenAPI v1 (header 'token'). Rustig aan: één verzoek per 1,5 s."""

    def __init__(self, token: str, min_gap: float = 1.5):
        self.token, self.min_gap, self._last = token, min_gap, 0.0
        self.base = os.environ.get("GROWATT_URL", GROWATT_URL_DEFAULT).rstrip("/") + "/"
        self._plant = None

    def get(self, path: str, **params):
        for attempt in range(5):
            wait = self._last + self.min_gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
            req = urllib.request.Request(url, headers={"token": self.token, "User-Agent": "p1logger"})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read().decode("utf-8"))
            except (urllib.error.URLError, OSError) as e:
                time.sleep(5 * (attempt + 1))
                last_err = e
                continue
            code = data.get("error_code")
            if code == 0:
                return data.get("data")
            msg = str(data.get("error_msg") or "")
            if "frequent" in msg.lower() or code in (10011, 10012):
                time.sleep(60)
                last_err = RuntimeError(f"Growatt {code}: {msg}")
                continue
            raise RuntimeError(f"Growatt {path}: fout {code} {msg}".strip())
        raise RuntimeError(f"Growatt {path}: te veel mislukte pogingen ({last_err})")

    def plant_id(self) -> int:
        if self._plant is None:
            plants = (self.get("plant/list") or {}).get("plants") or []
            if not plants:
                raise RuntimeError("Growatt: geen installatie gevonden bij deze API-sleutel.")
            self._plant = plants[0]["plant_id"]
        return self._plant


POWER_KEEP_DAYS = 85   # Growatt levert 5-minutenwaarden voor ongeveer de laatste 3 maanden


def _local_ts(s: str) -> int:
    return int(time.mktime(datetime.strptime(s, "%Y-%m-%d %H:%M").timetuple()))


def solar_sync(db_path: str, token: str, start: date, log=print) -> int:
    """Haal dagopwek en het 5-minutenvermogen op voor dagen die nog niet compleet zijn
    (en altijd vandaag). Geeft het aantal opgehaalde dagen terug."""
    gw = GrowattClient(token)
    conn = open_db(db_path)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'growatt_plant'").fetchone()
        if row:
            pid = int(row[0])
        else:
            pid = gw.plant_id()
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('growatt_plant', ?)", (str(pid),))
            conn.commit()
        today = datetime.now().date()
        done = {d: (n, f) for d, n, f in conn.execute(
            "SELECT day, power_n, fetched_at FROM solar_daily WHERE kwh IS NOT NULL")}

        def complete(d: date) -> bool:
            # compleet = opgehaald ná het einde van die dag (met een uur speling), met
            # 5-minutenwaarden; Growatt bewaart die maar ~3 maanden, dus oudere dagen alleen het totaal
            row = done.get(d.isoformat())
            end = time.mktime((d.year, d.month, d.day, 23, 59, 0, 0, 0, -1)) + 3600
            old = (today - d).days > POWER_KEEP_DAYS
            return bool(row and row[1] and row[1] >= end and (row[0] or old))

        todo, d = [], start
        while d <= today:
            if d == today or not complete(d):
                todo.append(d)
            d = date.fromordinal(d.toordinal() + 1)
        if not todo:
            return 0
        log(f"zon: {len(todo)} dag(en) op te halen")

        # dagopwek in blokken van 7 dagen
        kwh: dict[str, float] = {}
        i = 0
        while i < len(todo):
            a = todo[i]
            b = min(date.fromordinal(a.toordinal() + 6), todo[-1])
            data = gw.get("plant/energy", plant_id=pid, start_date=a.isoformat(),
                          end_date=b.isoformat(), time_unit="day", perpage=100)
            for e in (data or {}).get("energys", []):
                try:
                    kwh[e["date"]] = float(e.get("energy"))
                except (TypeError, ValueError):
                    pass
            while i < len(todo) and todo[i] <= b:
                i += 1

        # vermogen per 5 minuten, één verzoek per dag (alleen binnen de bewaartermijn van Growatt)
        for n, d in enumerate(todo, 1):
            rows = []
            if (today - d).days <= POWER_KEEP_DAYS:
                data = gw.get("plant/power", plant_id=pid, date=d.isoformat())
                rows = [(_local_ts(p["time"]), d.isoformat(), p["power"])
                        for p in (data or {}).get("powers", []) if p.get("power") is not None]
            if rows:   # nooit opgeslagen waarden wissen met een lege reactie
                conn.execute("DELETE FROM solar_power WHERE day = ?", (d.isoformat(),))
                conn.executemany("INSERT OR REPLACE INTO solar_power VALUES (?,?,?)", rows)
            else:
                rows = conn.execute("SELECT ts, day, w FROM solar_power WHERE day = ?",
                                    (d.isoformat(),)).fetchall()
            day_kwh = kwh.get(d.isoformat())
            if day_kwh is None and rows:   # terugval: integreer het vermogen
                day_kwh = sum(r[2] for r in rows) * 5 / 60 / 1000
            conn.execute("INSERT OR REPLACE INTO solar_daily VALUES (?,?,?,?)",
                         (d.isoformat(), day_kwh, len(rows), int(time.time())))
            conn.commit()
            if n % 25 == 0 or n == len(todo):
                log(f"  zon {d.isoformat()}: {day_kwh or 0:.1f} kWh  [{n}/{len(todo)}]")
        return len(todo)
    finally:
        conn.close()


def cmd_import_solar(args) -> None:
    load_env()
    token = os.environ.get("GROWATT_API_KEY")
    if not token:
        sys.exit("Geen GROWATT_API_KEY in .env.")
    start = datetime.strptime(args.start, "%Y-%m-%d").date()
    try:
        n = solar_sync(args.db, token, start, log=lambda m: print(m, flush=True))
    except RuntimeError as e:
        sys.exit(str(e))
    conn = open_db(args.db)
    cnt, first, last, tot = conn.execute(
        "SELECT COUNT(*), MIN(day), MAX(day), SUM(kwh) FROM solar_daily").fetchone()
    print(f"{n} dag(en) bijgewerkt. Zon: {cnt} dagen, {first} t/m {last}, {tot or 0:.0f} kWh.")
    conn.close()


SOLAR_EVERY = 10 * 60   # seconden tussen updates van vandaag


def solar_loop(db_path: str, stop: threading.Event) -> None:
    token = os.environ.get("GROWATT_API_KEY")
    if not token:
        print("Zon: geen GROWATT_API_KEY in .env, zonnepanelen staan uit.", flush=True)
        return
    start = date(datetime.now().year, 1, 1)
    while not stop.is_set():
        try:
            n = solar_sync(db_path, token, start, log=lambda m: None)
            if n > 1:
                print(f"{datetime.now():%H:%M} zon bijgewerkt: {n} dagen.", flush=True)
        except Exception as e:
            print(f"{datetime.now():%H:%M} zon bijwerken mislukt: {e}", flush=True)
        stop.wait(SOLAR_EVERY)


# ---------- ERE-vergoeding (Emissiereductie-eenheden voor thuisladen) ----------

ERE_URL_DEFAULT = "https://joulo.nl/api/ere-price"
ERE_CITATION = "Bron: Joulo, ERE-marktprijs per week (joulo.nl/status), CC BY 4.0"
ERE_EVERY = 6 * 3600   # de prijs verandert wekelijks
ERE_DEFAULTS = {
    "ERE_PER_KWH": 0.505 * 0.6588,  # 2026: netgemiddeld hernieuwbaar aandeel x omrekenfactor (~0,333)
    "ERE_FEE_PCT": 19.0,            # wat de inboekdienstverlener inhoudt
}


def ere_assumptions() -> dict:
    out = {}
    for k, v in ERE_DEFAULTS.items():
        try:
            out[k.lower()] = float(os.environ.get(k, v))
        except ValueError:
            out[k.lower()] = v
    return out


def ere_sync(db_path: str, weeks_back: int = 104) -> int:
    """Haal de wekelijkse ERE-prijs op (open feed, geen sleutel) en sla die op. Geeft het aantal weken."""
    url = os.environ.get("ERE_URL", ERE_URL_DEFAULT) + f"?weeks_back={weeks_back}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "p1logger"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode("utf-8"))
    if not data.get("ok"):
        raise RuntimeError(f"ERE-feed gaf geen geldige data: {str(data)[:200]}")
    weeks = list(data.get("history") or [])
    if data.get("current"):
        weeks.append(data["current"])
    now = int(time.time())
    conn = open_db(db_path)
    n = 0
    with conn:
        for w in weeks:
            if w.get("year") is None or w.get("week_number") is None:
                continue
            bid, offer, mid = w.get("bid_eur"), w.get("offer_eur"), w.get("mid_eur")
            if mid is None and bid is not None and offer is not None:
                mid = (bid + offer) / 2
            if mid is None:
                continue
            conn.execute("INSERT OR REPLACE INTO ere_price VALUES (?,?,?,?,?,?,?)",
                         (int(w["year"]), int(w["week_number"]), bid, offer, mid, w.get("updated_at"), now))
            n += 1
    conn.close()
    return n


def cmd_import_ere(args) -> None:
    load_env()
    try:
        n = ere_sync(args.db)
    except (OSError, ValueError, RuntimeError) as e:
        sys.exit(f"ERE-prijs ophalen mislukt: {e}")
    conn = open_db(args.db)
    cnt, = conn.execute("SELECT COUNT(*) FROM ere_price").fetchone()
    last = conn.execute("SELECT year, week, mid_eur FROM ere_price ORDER BY year DESC, week DESC LIMIT 1").fetchone()
    conn.close()
    print(f"{n} week/weken opgehaald, {cnt} in de database. Laatste: {last[0]} week {last[1]}, € {last[2]:.3f} per ERE.")
    print(ERE_CITATION)


def ere_loop(db_path: str, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            ere_sync(db_path)
        except Exception as e:
            print(f"{datetime.now():%H:%M} ERE-prijs bijwerken mislukt: {e}", flush=True)
        stop.wait(ERE_EVERY)


def api_ere(conn: sqlite3.Connection) -> dict:
    """Verwachte ERE-vergoeding per kalenderjaar: geladen kWh per week x ERE per kWh x weekprijs x (1 - fee)."""
    a = ere_assumptions()
    keep = 1 - a["ere_fee_pct"] / 100
    prices = conn.execute("SELECT year, week, bid_eur, offer_eur, mid_eur FROM ere_price ORDER BY year, week").fetchall()
    pmap = {(y, w): (b, o, m) for y, w, b, o, m in prices}
    ev = conn.execute("SELECT day, kwh FROM ev_daily WHERE kwh > 0 ORDER BY day").fetchall()
    through = conn.execute("SELECT value FROM meta WHERE key = 'ev_through'").fetchone()
    last_ev = ev[-1][0] if ev else None
    through = max(filter(None, [through[0] if through else None, last_ev]), default=None)

    def price_for(y: int, w: int):
        """Prijs van die week, anders de laatst bekende week ervoor (niet elke week wordt gemeld)."""
        best = None
        for k in pmap:
            if k <= (y, w) and (best is None or k > best):
                best = k
        if best is None and pmap:
            best = min(pmap)  # vóór de eerste bekende week: eerste prijs
        return (best, pmap[best]) if best else (None, None)

    years: dict[int, dict] = {}
    for day, kwh in ev:
        d = datetime.strptime(day, "%Y-%m-%d").date()
        iy, iw, _ = d.isocalendar()
        Y = years.setdefault(d.year, {"weeks": {}})
        wk = Y["weeks"].setdefault((iy, iw), {"iso_year": iy, "week": iw, "kwh": 0.0, "days": 0,
                                               "monday": (d - timedelta(days=d.weekday())).isoformat()})
        wk["kwh"] += kwh
        wk["days"] += 1

    cur = max(pmap) if pmap else None
    cur_mid = pmap[cur][2] if cur else None
    out_years = []
    for y in sorted(years):
        weeks = []
        for key in sorted(years[y]["weeks"]):
            wk = years[y]["weeks"][key]
            pk, p = price_for(*key)
            ere = wk["kwh"] * a["ere_per_kwh"]
            mid = p[2] if p else None
            wk.update({
                "ere": ere,
                "price": mid, "bid": p[0] if p else None, "offer": p[1] if p else None,
                "price_week": f"{pk[0]}-W{pk[1]:02d}" if pk else None,
                "price_own_week": pk == key,
                "gross_eur": ere * mid if mid is not None else None,
                "net_eur": ere * mid * keep if mid is not None else None,
            })
            weeks.append(wk)
        kwh = sum(w["kwh"] for w in weeks)
        ere = sum(w["ere"] for w in weeks)
        net = sum(w["net_eur"] or 0 for w in weeks)
        gross = sum(w["gross_eur"] or 0 for w in weeks)
        out_years.append({
            "year": y, "weeks": weeks, "kwh": kwh, "ere": ere, "gross_eur": gross, "net_eur": net,
            "avg_price": gross / ere if ere else None,
            "net_eur_current": ere * cur_mid * keep if cur_mid is not None else None,
        })
    return {
        "years": out_years,
        "current": ({"year": cur[0], "week": cur[1], "bid": pmap[cur][0], "offer": pmap[cur][1], "mid": cur_mid}
                    if cur else None),
        "prices": [{"year": y, "week": w, "mid": m} for y, w, b, o, m in prices],
        "assumptions": a, "keep": keep, "ev_through": through,
        "citation": ERE_CITATION,
    }


CHARGE_Q_KWH = 0.5    # kwartier met >= 2 kW gemiddeld telt als (mogelijk) laden
HOUSE_Q_KWH = 0.1     # aangenomen huishoudelijk verbruik tijdens zo'n kwartier (~400 W)


# Energietarieven (all-in per eenheid, zonder vaste kosten); aan te passen in .env.
TARIFF_DEFAULTS = {
    "TARIFF_ELEC_DAL": 0.22154,      # euro per kWh, T1 (dal: nacht en weekend)
    "TARIFF_ELEC_NORMAAL": 0.23652,  # euro per kWh, T2 (normaal)
    "TARIFF_GAS": 1.27175,           # euro per m3
}


def tariffs() -> dict:
    out = {}
    for k, v in TARIFF_DEFAULTS.items():
        try:
            out[k.lower()] = float(os.environ.get(k, v))
        except ValueError:
            out[k.lower()] = v
    return out


def elec_eur(total, t1, t2, tf: dict):
    """Kosten van kWh met dal/normaal-verdeling. Zonder verdeling: normaaltarief."""
    if total is None:
        return None
    if t1 is None and t2 is None:
        return total * tf["tariff_elec_normaal"]
    return (t1 or 0) * tf["tariff_elec_dal"] + (t2 or 0) * tf["tariff_elec_normaal"]


def ev_split(conn: sqlite3.Connection, start_iso: str) -> dict[str, dict]:
    """Verdeel laadpaal-kWh over dagen met behulp van de kwartierdata.

    Een laadsessie staat in het rapport op zijn startdag, maar kan over middernacht doorlopen.
    Per rapportdag (op volgorde) vult de laadpaal-energie de kwartieren met hoog vermogen vanaf
    die dag in tijdsvolgorde, tot en met de dag erna; kwartieren die een eerdere sessie al gebruikte
    tellen niet nog eens. Wat de laadpaal meer leverde dan er extra van het net kwam, telt als
    'auto via eigen opwek' (zonnepanelen) op de laaddag zelf.
    """
    lo_iso = date.fromordinal(date.fromisoformat(start_iso).toordinal() - 2).isoformat()
    ev = {d: k for d, k in conn.execute(
        "SELECT day, kwh FROM ev_daily WHERE day >= ? ORDER BY day", (lo_iso,))}
    if not ev:
        return {}
    tf = tariffs()
    rate = lambda t1: tf["tariff_elec_dal"] if (t1 or 0) > 0 else tf["tariff_elec_normaal"]

    # laadkwartieren per dag: [resterende kWh boven het huisverbruik, tarief], in tijdsvolgorde
    quarters: dict[str, list] = {}
    covered = set()
    for d, imp, t1 in conn.execute(
            "SELECT day, import_kwh, import_t1_kwh FROM history_elec WHERE day >= ? ORDER BY ts", (lo_iso,)):
        covered.add(d)
        if imp is not None and imp >= CHARGE_Q_KWH:
            quarters.setdefault(d, []).append([imp - HOUSE_Q_KWH, rate(t1)])
    hist_days = set(covered)
    # dagen zonder historie (nog niet in SlimmemeterPortal): kwartieren uit de live-metingen
    for d, kwh, dt1 in conn.execute("""
        WITH q AS (SELECT ts / 900 AS qk, MAX(import_kwh) AS imp, MAX(import_t1_kwh) AS t1
                   FROM readings WHERE ts >= CAST(strftime('%s', ?, 'utc') AS INTEGER)
                     AND import_kwh IS NOT NULL GROUP BY qk),
             k AS (SELECT qk, imp - LAG(imp) OVER w AS kwh, t1 - LAG(t1) OVER w AS dt1,
                          qk - LAG(qk) OVER w AS gap FROM q WINDOW w AS (ORDER BY qk))
        SELECT date(qk * 900, 'unixepoch', 'localtime'), kwh, dt1 FROM k WHERE gap = 1 ORDER BY qk""",
            (lo_iso,)):
        if d in hist_days:
            continue
        covered.add(d)
        if kwh is not None and kwh >= CHARGE_Q_KWH:
            quarters.setdefault(d, []).append([kwh - HOUSE_Q_KWH, rate(dt1)])

    out: dict[str, dict] = {}
    slot = lambda d: out.setdefault(d, {"ev_kwh": 0.0, "auto_grid_kwh": 0.0, "auto_grid_eur": 0.0,
                                        "auto_solar_kwh": 0.0})
    today = date.today().isoformat()
    for d in sorted(ev):
        slot(d)["ev_kwh"] = ev[d]
        nxt = date.fromordinal(date.fromisoformat(d).toordinal() + 1).isoformat()
        # nog geen kwartierdata voor de laaddag of de nacht erna: voorlopig op de laaddag
        if d not in covered or (nxt not in covered and nxt <= today):
            slot(d)["auto_grid_kwh"] += ev[d]
            slot(d)["auto_grid_eur"] += ev[d] * tf["tariff_elec_normaal"]  # tarief nog onbekend
            continue
        need = ev[d]
        for day in (d, nxt):
            for q in quarters.get(day, ()):
                if need <= 1e-9:
                    break
                take = min(need, q[0])
                if take <= 0:
                    continue
                q[0] -= take
                need -= take
                slot(day)["auto_grid_kwh"] += take
                slot(day)["auto_grid_eur"] += take * q[1]
        if need > 1e-9:
            slot(d)["auto_solar_kwh"] += need
    return out


# --------------------------------------------------------------------- dashboard

def _rows(conn: sqlite3.Connection, sql: str, params=()) -> list[dict]:
    cur = conn.execute(sql, params)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def api_summary(conn: sqlite3.Connection) -> dict:
    latest = _rows(conn, "SELECT * FROM readings ORDER BY ts DESC LIMIT 1")
    if not latest:
        return {"latest": None}
    latest = latest[0]
    latest.pop("raw", None)
    today = _rows(conn, """
        SELECT MAX(import_kwh) - MIN(import_kwh) AS import_kwh,
               MAX(export_kwh) - MIN(export_kwh) AS export_kwh,
               MAX(import_t1_kwh) - MIN(import_t1_kwh) AS import_t1_kwh,
               MAX(import_t2_kwh) - MIN(import_t2_kwh) AS import_t2_kwh,
               MAX(export_t1_kwh) - MIN(export_t1_kwh) AS export_t1_kwh,
               MAX(export_t2_kwh) - MIN(export_t2_kwh) AS export_t2_kwh,
               MAX(gas_m3) - MIN(gas_m3)         AS gas_m3,
               MAX(active_power_w)               AS peak_w,
               MIN(ts)                           AS since
        FROM readings
        WHERE ts >= CAST(strftime('%s', date('now', 'localtime'), 'utc') AS INTEGER)
    """)[0]
    ev_today = conn.execute("SELECT kwh FROM ev_daily WHERE day = date('now', 'localtime')").fetchone()
    today["ev_kwh"] = ev_today[0] if ev_today else None
    today["ev_last_day"] = conn.execute("SELECT MAX(day) FROM ev_daily").fetchone()[0]
    sun = conn.execute("SELECT kwh FROM solar_daily WHERE day = date('now', 'localtime')").fetchone()
    today["solar_kwh"] = sun[0] if sun else None
    tf = tariffs()
    today["import_eur"] = elec_eur(today.get("import_kwh"), today.get("import_t1_kwh"), today.get("import_t2_kwh"), tf)
    today["export_eur"] = elec_eur(today.get("export_kwh"), today.get("export_t1_kwh"), today.get("export_t2_kwh"), tf)
    today["gas_eur"] = None if today.get("gas_m3") is None else today["gas_m3"] * tf["tariff_gas"]
    last = conn.execute("SELECT ts, w FROM solar_power ORDER BY ts DESC LIMIT 1").fetchone()
    today["solar_w"] = last[1] if last and time.time() - last[0] < 30 * 60 else (0.0 if last else None)
    today["solar_at"] = last[0] if last else None
    device = _rows(conn, "SELECT * FROM device ORDER BY seen_at DESC LIMIT 1")
    return {"latest": latest, "today": today, "device": device[0] if device else None,
            "now": int(time.time())}


def api_power(conn: sqlite3.Connection, seconds: int) -> dict:
    seconds = max(300, min(seconds, 400 * 86400))
    bucket = max(1, seconds // 720)
    since = int(time.time()) - seconds
    rows = conn.execute("""
        SELECT (ts / ?) * ? AS t, AVG(active_power_w), MIN(active_power_w), MAX(active_power_w)
        FROM readings WHERE ts >= ? AND active_power_w IS NOT NULL
        GROUP BY t ORDER BY t
    """, (bucket, bucket, since)).fetchall()
    points = [[t, round(a, 1), mn, mx] for t, a, mn, mx in rows]

    # vóór de eerste live meting: kwartierdata uit de historie (kWh per kwartier -> gem. W)
    first_live = rows[0][0] if rows else int(time.time())
    hb = max(bucket, 900)
    hist = conn.execute("""
        SELECT ((ts - 450) / ?) * ? AS t,
               AVG((COALESCE(import_kwh, 0) - COALESCE(export_kwh, 0)) * 4000),
               MIN((COALESCE(import_kwh, 0) - COALESCE(export_kwh, 0)) * 4000),
               MAX((COALESCE(import_kwh, 0) - COALESCE(export_kwh, 0)) * 4000)
        FROM history_elec WHERE ts - 450 >= ? AND ts - 450 < ?
        GROUP BY t ORDER BY t
    """, (hb, hb, since, first_live)).fetchall()
    hist_points = [[t, round(a, 1), mn, mx] for t, a, mn, mx in hist if t + hb <= first_live]
    # opwek zonnepanelen (5-minutenwaarden van de omvormer)
    sb = max(bucket, 300)
    solar = conn.execute("""
        SELECT (ts / ?) * ? AS t, AVG(w) FROM solar_power WHERE ts >= ? GROUP BY t ORDER BY t
    """, (sb, sb, since)).fetchall()
    return {"bucket": bucket, "since": since, "hist_bucket": hb,
            "hist_until": hist_points[-1][0] if hist_points else None,
            "points": hist_points + points,
            "solar_bucket": sb, "solar": [[t, round(w, 1)] for t, w in solar]}


def daily_rows(conn: sqlite3.Connection, start_iso: str) -> list[dict]:
    """Verbruik per dag vanaf start_iso. Historie heeft voorrang; live-metingen vullen aan."""
    days: dict[str, dict] = {}
    for r in _rows(conn, """
        SELECT date(ts, 'unixepoch', 'localtime') AS day,
               MAX(import_kwh) - MIN(import_kwh) AS import_kwh,
               MAX(export_kwh) - MIN(export_kwh) AS export_kwh,
               MAX(import_t1_kwh) - MIN(import_t1_kwh) AS import_t1_kwh,
               MAX(import_t2_kwh) - MIN(import_t2_kwh) AS import_t2_kwh,
               MAX(export_t1_kwh) - MIN(export_t1_kwh) AS export_t1_kwh,
               MAX(export_t2_kwh) - MIN(export_t2_kwh) AS export_t2_kwh,
               MAX(gas_m3) - MIN(gas_m3)         AS gas_m3,
               AVG(active_power_w)               AS avg_w,
               MAX(active_power_w)               AS peak_w
        FROM readings
        WHERE ts >= CAST(strftime('%s', ?, 'utc') AS INTEGER)
        GROUP BY day
    """, (start_iso,)):
        r["source"] = "live"
        days[r["day"]] = r
    for r in _rows(conn, """
        SELECT day, SUM(import_kwh) AS import_kwh, SUM(export_kwh) AS export_kwh,
               SUM(import_t1_kwh) AS import_t1_kwh, SUM(import_t2_kwh) AS import_t2_kwh,
               SUM(export_t1_kwh) AS export_t1_kwh, SUM(export_t2_kwh) AS export_t2_kwh,
               (SUM(import_kwh) - SUM(export_kwh)) * 1000 / 24.0 AS avg_w,
               MAX((import_kwh - COALESCE(export_kwh, 0)) * 4000) AS peak_w,
               AVG(temperature_c) AS temp_c
        FROM history_elec WHERE day >= ? GROUP BY day
    """, (start_iso,)):
        d = days.setdefault(r["day"], {"day": r["day"], "gas_m3": None})
        d.update(r, source="historie")
    for day, gas in conn.execute(
            "SELECT day, SUM(gas_m3) FROM history_gas WHERE day >= ? GROUP BY day", (start_iso,)):
        days.setdefault(day, {"day": day, "import_kwh": None, "export_kwh": None,
                              "source": "historie"})["gas_m3"] = gas

    # verdeling thuis / auto
    split = ev_split(conn, start_iso)
    eur = dict(conn.execute("SELECT day, reimbursement FROM ev_daily WHERE day >= ?", (start_iso,)))
    for day, d in days.items():
        s = split.get(day, {})
        imp = d.get("import_kwh")
        grid = s.get("auto_grid_kwh", 0.0)
        if d.get("source") == "live" and imp is not None:
            grid = min(grid, imp)  # live-metingen dekken niet altijd de hele dag
        d["ev_kwh"] = s.get("ev_kwh", 0.0)
        raw = s.get("auto_grid_kwh", 0.0)
        d["auto_eur"] = s.get("auto_grid_eur", 0.0) * (grid / raw if raw > 0 else 0)
        d["auto_kwh"] = grid
        d["auto_solar_kwh"] = s.get("auto_solar_kwh", 0.0)
        d["home_kwh"] = None if imp is None else imp - grid
        d["ev_eur"] = eur.get(day)

    # kosten: afname min teruglevering per tarief (saldering), gas; zonder vaste kosten
    tf = tariffs()
    for d in days.values():
        imp = elec_eur(d.get("import_kwh"), d.get("import_t1_kwh"), d.get("import_t2_kwh"), tf)
        exp = elec_eur(d.get("export_kwh"), d.get("export_t1_kwh"), d.get("export_t2_kwh"), tf)
        d["import_eur"], d["export_eur"] = imp, exp
        d["elec_eur"] = None if imp is None else imp - (exp or 0)
        d["home_eur"] = None if imp is None else max(0.0, imp - d["auto_eur"])
        d["gas_eur"] = None if d.get("gas_m3") is None else d["gas_m3"] * tf["tariff_gas"]
        parts = [v for v in (d["elec_eur"], d["gas_eur"]) if v is not None]
        d["total_eur"] = sum(parts) if parts else None

    # zonnepanelen: opwek, eigen gebruik en het echte verbruik (afname + opwek - teruglevering)
    sun = dict(conn.execute("SELECT day, kwh FROM solar_daily WHERE day >= ?", (start_iso,)))
    for day, d in days.items():
        solar = sun.get(day)
        d["solar_kwh"] = solar
        exp = d.get("export_kwh")
        if solar is None or exp is None:
            d["self_kwh"] = d["home_solar_kwh"] = d["use_kwh"] = None
            continue
        self_use = max(0.0, solar - exp)                 # direct zelf gebruikt (huis + auto)
        d["self_kwh"] = self_use
        d["home_solar_kwh"] = max(0.0, self_use - (d.get("auto_solar_kwh") or 0))
        imp = d.get("import_kwh")
        d["use_kwh"] = None if imp is None else imp + self_use
        if d.get("home_kwh") is not None:
            d["home_total_kwh"] = d["home_kwh"] + d["home_solar_kwh"]
    return [days[k] for k in sorted(days)]


# Aannames voor "vermeden benzine"; aan te passen in .env (zelfde namen).
EV_DEFAULTS = {
    "EV_KWH_PER_100KM": 18.0,      # verbruik EV incl. laadverlies, gemeten aan de laadpaal
    "PETROL_L_PER_100KM": 6.5,     # vergelijkbare benzineauto
    "PETROL_EUR_PER_L": 1.95,      # prijs Euro95 aan de pomp
    "PETROL_CO2_KG_PER_L": 2.78,   # well-to-wheel (co2emissiefactoren.nl)
    "GRID_CO2_KG_PER_KWH": 0.27,   # Nederlandse stroommix; eigen zonnestroom telt als 0
}


def ev_assumptions() -> dict:
    out = {}
    for k, v in EV_DEFAULTS.items():
        try:
            out[k.lower()] = float(os.environ.get(k, v))
        except ValueError:
            out[k.lower()] = v
    return out


def api_daily(conn: sqlite3.Connection, days: int) -> dict:
    days = max(1, min(days, 400))
    start = date.fromordinal(date.today().toordinal() - days + 1).isoformat()
    return {"days": daily_rows(conn, start), "ev_assumptions": ev_assumptions(), "tariffs": tariffs()}


def api_monthly(conn: sqlite3.Connection, year: int) -> dict:
    months: dict[str, dict] = {}
    for d in daily_rows(conn, f"{year}-01-01"):
        if not d["day"].startswith(str(year)):
            continue
        keys = ("import_kwh", "export_kwh", "gas_m3", "home_kwh", "auto_kwh",
                "auto_solar_kwh", "ev_kwh", "ev_eur", "solar_kwh", "self_kwh", "home_solar_kwh",
                "use_kwh", "home_total_kwh", "import_eur", "export_eur", "elec_eur", "home_eur",
                "auto_eur", "gas_eur", "total_eur")
        m = months.setdefault(d["day"][:7], {"month": d["day"][:7], "n_days": 0,
                                             **{k: 0.0 for k in keys}})
        for k in keys:
            m[k] += d.get(k) or 0
        m["n_days"] += 1
    return {"year": year, "months": [months[k] for k in sorted(months)],
            "ev_assumptions": ev_assumptions(), "tariffs": tariffs()}


# ------------------------------------------------------- gas en buitentemperatuur

# gewogen graaddagen: weegfactor per maand (nov-feb 1,1; mrt+okt 1,0; apr-sep 0,8)
GD_WEIGHT = {1: 1.1, 2: 1.1, 3: 1.0, 4: 0.8, 5: 0.8, 6: 0.8,
             7: 0.8, 8: 0.8, 9: 0.8, 10: 1.0, 11: 1.1, 12: 1.1}
GD_BASE = 18.0
OFF_TEMP, OFF_HOURS = 10.0, 2   # koude dag met <= 2 stookuren: verwarming (bijna) uit


def gas_days(conn: sqlite3.Connection) -> list[dict]:
    rows = _rows(conn, """
        SELECT g.day, g.gas, g.on_hours, COALESCE(e.t, g.t) AS t
        FROM (SELECT day, SUM(gas_m3) AS gas, COUNT(*) AS n, SUM(gas_m3 > 0.1) AS on_hours,
                     AVG(temperature_c) AS t
              FROM history_gas GROUP BY day) g
        LEFT JOIN (SELECT day, AVG(temperature_c) AS t FROM history_elec GROUP BY day) e USING (day)
        WHERE g.n >= 23 ORDER BY g.day
    """)
    out = []
    for r in rows:
        if r["t"] is None or r["gas"] is None:
            continue
        r["off"] = r["t"] < OFF_TEMP and r["on_hours"] <= OFF_HOURS
        out.append(r)
    return out


def _ols(x: list[float], y: list[float]):
    n = len(x)
    mx, my = sum(x) / n, sum(y) / n
    sxx = sum((a - mx) ** 2 for a in x)
    if sxx == 0:
        return None
    b = sum((a - mx) * (c - my) for a, c in zip(x, y)) / sxx
    a0 = my - b * mx
    sst = sum((c - my) ** 2 for c in y) or 1e-9
    sse = sum((c - (a0 + b * a)) ** 2 for a, c in zip(x, y))
    return a0, b, 1 - sse / sst


def fit_signature(days: list[dict], min_n: int = 30) -> dict | None:
    """Energiesignatuur met knikpunt: gas/dag = basis + helling * max(0, stookgrens - T)."""
    pts = [(d["t"], d["gas"]) for d in days if not d["off"]]
    if len(pts) < min_n:
        return None
    best = None
    for i in range(16, 41):                       # stookgrens 8,0 .. 20,0 °C
        tb = i / 2
        res = _ols([max(0.0, tb - t) for t, _ in pts], [g for _, g in pts])
        if res and (best is None or res[2] > best["r2_day"]):
            best = {"tb": tb, "base": res[0], "slope": res[1], "r2_day": res[2], "n": len(pts)}
    return best


def signature_value(model: dict, t: float) -> float:
    return max(0.0, model["base"] + model["slope"] * max(0.0, model["tb"] - t))


def api_gas_timeline(conn: sqlite3.Connection, seconds: int) -> dict:
    """Gasverbruik over tijd in staafjes: 5 min, kwartier, uur of dag, afhankelijk van de periode.

    Uurdata uit de historie (SlimmemeterPortal, t/m gisteren); daarna (en voor staafjes korter
    dan een uur) de gasmeterstand uit de live-metingen, die de meter elke 5 minuten bijwerkt.
    """
    seconds = max(3600, min(seconds, 400 * 86400))
    bucket = 300 if seconds <= 3600 else 900 if seconds <= 21600 else 3600 if seconds <= 7 * 86400 else 86400
    now = int(time.time())
    since = now - seconds
    if bucket == 86400:   # hele dagen
        since = int(datetime.combine(datetime.fromtimestamp(since).date(), datetime.min.time()).timestamp())
    else:
        since -= since % bucket

    inc: list[tuple[int, float, str]] = []   # (begin interval, m³, bron)
    hist_until = None
    if bucket >= 3600:
        rows = conn.execute("SELECT ts, gas_m3 FROM history_gas WHERE ts > ? AND gas_m3 IS NOT NULL ORDER BY ts",
                            (since,)).fetchall()
        inc += [(ts - 3600, g, "historie") for ts, g in rows]
        hist_until = conn.execute("SELECT MAX(ts) FROM history_gas").fetchone()[0]
    live_from = max(since, hist_until or 0) if bucket >= 3600 else since
    live = conn.execute("""
        SELECT ts / 300 * 300 AS t, MAX(gas_m3) FROM readings
        WHERE ts >= ? AND gas_m3 IS NOT NULL GROUP BY t ORDER BY t""", (live_from - 300,)).fetchall()
    for (t0, g0), (t1, g1) in zip(live, live[1:]):
        if t1 - t0 <= 3600 and g1 >= g0 and t1 >= live_from:
            inc.append((t1, g1 - g0, "live"))

    def key(t: int) -> int:
        if bucket == 86400:
            return int(datetime.combine(datetime.fromtimestamp(t).date(), datetime.min.time()).timestamp())
        return t - t % bucket

    agg: dict[int, list] = {}
    for t, g, src in inc:
        if t < since:
            continue
        a = agg.setdefault(key(t), [0.0, set()])
        a[0] += g
        a[1].add(src)
    points = [[t, round(v[0], 4), "+".join(sorted(v[1]))] for t, v in sorted(agg.items())]
    return {"bucket": bucket, "since": since, "now": now, "hist_until": hist_until,
            "tariff_gas": tariffs()["tariff_gas"], "points": points}


def api_gas(conn: sqlite3.Connection) -> dict:
    days = gas_days(conn)
    events = _rows(conn, "SELECT day, label FROM events ORDER BY day")
    # met wijzigingen: 'verwacht' = het model van de oorspronkelijke instelling, bepaald op
    # 1 januari t/m de dag vóór de EERSTE wijziging, in hetzelfde jaar (eerdere jaren hadden
    # een ander huishouden); elke periode daarna wordt daarmee vergeleken
    event = events[0] if events else None
    model, base_days = None, []
    if event:
        base_days = [d for d in days if event["day"][:4] + "-01-01" <= d["day"] < event["day"]]
        model = fit_signature(base_days)
        if not model:
            event, events, base_days = None, [], []
    if not model:
        model = fit_signature(days)
    if not model:
        return {"model": None, "days": days}
    exp = lambda t: signature_value(model, t)
    for d in days:
        d["expected"] = exp(d["t"])
        mo = int(d["day"][5:7])
        d["gd"] = max(0.0, GD_BASE - d["t"])
        d["wgd"] = d["gd"] * GD_WEIGHT[mo]

    # per week (maandag als label)
    weeks: dict[str, dict] = {}
    for d in days:
        dt_ = date.fromisoformat(d["day"])
        monday = date.fromordinal(dt_.toordinal() - dt_.weekday()).isoformat()
        w = weeks.setdefault(monday, {"week": monday, "gas": 0.0, "expected": 0.0, "t": 0.0,
                                      "n": 0, "off_days": 0})
        w["gas"] += d["gas"]; w["expected"] += d["expected"]; w["t"] += d["t"]; w["n"] += 1
        w["off_days"] += d["off"]
    week_list = []
    for w in sorted(weeks.values(), key=lambda w: w["week"]):
        w["t"] /= w["n"]
        week_list.append(w)
    full = [w for w in week_list if w["n"] == 7]
    if event:  # modelkwaliteit alleen beoordelen op de periode waarop het model is bepaald
        full = [w for w in full if w["week"] >= base_days[0]["day"] and date.fromordinal(
            date.fromisoformat(w["week"]).toordinal() + 6).isoformat() < event["day"]]
    if len(full) > 5:
        model["r2_week"] = _ols([w["expected"] for w in full], [w["gas"] for w in full])[2]

    # per maand
    months: dict[str, dict] = {}
    for d in days:
        m = months.setdefault(d["day"][:7], {"month": d["day"][:7], "gas": 0.0, "expected": 0.0,
                                             "gd": 0.0, "wgd": 0.0, "t": 0.0, "n": 0})
        m["gas"] += d["gas"]; m["expected"] += d["expected"]; m["gd"] += d["gd"]
        m["wgd"] += d["wgd"]; m["t"] += d["t"]; m["n"] += 1
    month_list = []
    for m in sorted(months.values(), key=lambda m: m["month"]):
        m["t"] /= m["n"]
        heat = m["gas"] - max(0.0, model["base"]) * m["n"]
        m["heat"] = heat
        m["per_wgd"] = m["gas"] / m["wgd"] if m["wgd"] >= 100 else None
        m["heat_per_wgd"] = heat / m["wgd"] if m["wgd"] >= 100 else None
        month_list.append(m)

    # stookseizoenen (1 sep t/m 31 mei), alleen dagen met data
    seasons: dict[str, dict] = {}
    for d in days:
        y, mo = int(d["day"][:4]), int(d["day"][5:7])
        if 6 <= mo <= 8:
            continue
        start = y if mo >= 9 else y - 1
        s = seasons.setdefault(f"{start}/{start + 1}", {"season": f"{start}/{start + 1}",
                                                       "gas": 0.0, "wgd": 0.0, "n": 0,
                                                       "first": d["day"], "last": d["day"]})
        s["gas"] += d["gas"]; s["wgd"] += d["wgd"]; s["n"] += 1; s["last"] = d["day"]
    for s in seasons.values():
        s["per_wgd"] = s["gas"] / s["wgd"] if s["wgd"] else None

    # dagprofiel per uur (begin van het uur, lokale tijd)
    def profile(where: str, params=()):
        rows = conn.execute(f"""
            SELECT CAST(strftime('%H', ts - 3600, 'unixepoch', 'localtime') AS INTEGER) AS h,
                   AVG(gas_m3), COUNT(DISTINCT day)
            FROM history_gas WHERE {where} GROUP BY h ORDER BY h""", params).fetchall()
        return {"hours": [[h, v] for h, v, _ in rows], "days": max((n for *_, n in rows), default=0)}

    last_day = days[-1]["day"]
    since30 = date.fromordinal(date.fromisoformat(last_day).toordinal() - 29).isoformat()
    profiles = {
        "winter": profile("CAST(substr(day, 6, 2) AS INTEGER) IN (12, 1, 2)"),
        "zomer": profile("CAST(substr(day, 6, 2) AS INTEGER) IN (6, 7, 8)"),
        "recent": profile("day >= ?", (since30,)),
    }

    change = None
    if event:
        # periode 0 = oorspronkelijke instelling, periode i = vanaf wijziging i
        for d in days:
            d["period"] = sum(1 for e in events if d["day"] >= e["day"])
        pre = base_days
        post = [d for d in days if d["period"] > 0]
        cold = lambda ds: [d["day"] for d in ds if d["t"] < 8 and not d["off"]]
        prof = lambda ds: profile(f"day IN ({','.join('?' * len(ds))})", ds) if ds else None
        periods = []
        for i, e in enumerate(events, start=1):
            pd = [d for d in days if d["period"] == i]
            end = events[i]["day"] if i < len(events) else None
            periods.append({
                "n": i, "day": e["day"], "label": e["label"], "end": end,
                "days": len(pd), "cold_days": len(cold(pd)),
                "first": pd[0]["day"] if pd else None, "last": pd[-1]["day"] if pd else None,
                "actual": sum(d["gas"] for d in pd), "expected": sum(d["expected"] for d in pd),
                "model": fit_signature(pd, min_n=20),
            })
        # vergelijk met de nieuwste periode die al een model heeft
        shown = next((p for p in reversed(periods) if p["model"]), None)
        after = shown["model"] if shown else None
        cum, run = [], 0.0
        for d in post:
            run += d["expected"] - d["gas"]
            cum.append([d["day"], round(run, 2), round(d["expected"], 2), round(d["gas"], 2),
                        round(d["t"], 1), d["period"]])
        # profielen op koude dagen (< 8 °C): oorspronkelijk tegen de vergeleken periode
        cmp_days = [d for d in days if shown and d["period"] == shown["n"]]
        change = {
            "day": event["day"], "label": event["label"], "after": after,
            "baseline": {"first": base_days[0]["day"], "last": base_days[-1]["day"], "days": len(base_days)},
            "after_period": shown["n"] if shown else None,
            "periods": periods,
            "days": len(post), "cold_days": len(cold(post)),
            "actual": sum(d["gas"] for d in post),
            "expected_old": sum(d["expected"] for d in post),
            "cumulative": cum,
            "profile_before": prof(cold(pre)), "profile_after": prof(cold(cmp_days)),
        }
        if after:
            # projectie: beide modellen op het weer van de stookmaanden (okt-mei) in de data;
            # de zomer laten we weg omdat het basisverbruik na de wijziging nog onzeker is
            # bij meer dan één jaar data: gemiddeld weer, omgerekend naar één seizoen (243 dagen)
            ref = [d for d in days if int(d["day"][5:7]) not in (6, 7, 8, 9)]
            scale = 243 / len(ref)
            old_y = sum(signature_value(model, d["t"]) for d in ref) * scale
            new_y = sum(signature_value(after, d["t"]) for d in ref) * scale
            change["projection"] = {"old": old_y, "new": new_y, "n": len(ref)}
            change["at"] = [[t, signature_value(model, t), signature_value(after, t)] for t in (0, 5, 10)]

    recent = [d for d in days if d["day"] > date.fromordinal(
        date.fromisoformat(last_day).toordinal() - 28).isoformat()]
    r_gas, r_exp = sum(d["gas"] for d in recent), sum(d["expected"] for d in recent)
    return {
        "model": model, "days": days, "weeks": week_list, "months": month_list,
        "seasons": sorted(seasons.values(), key=lambda s: s["season"]),
        "profiles": profiles, "since30": since30,
        "recent": {"days": len(recent), "gas": r_gas, "expected": r_exp,
                   "first": recent[0]["day"] if recent else None, "last": last_day},
        "off_rule": {"temp": OFF_TEMP, "hours": OFF_HOURS},
        "change": change,
    }


def cmd_event(args) -> None:
    conn = open_db(args.db)
    if args.remove:
        n = conn.execute("DELETE FROM events WHERE day = ?", (args.remove,)).rowcount
        print(f"{n} wijziging verwijderd.")
    elif args.day:
        date.fromisoformat(args.day)
        conn.execute("INSERT OR REPLACE INTO events VALUES (?, ?)", (args.day, args.label or "Wijziging"))
        print(f"Vastgelegd: {args.day} – {args.label or 'Wijziging'}")
    conn.commit()
    for d, l in conn.execute("SELECT day, label FROM events ORDER BY day"):
        print(f"  {d}  {l}")
    conn.close()


class DashboardHandler(BaseHTTPRequestHandler):
    db_path = DEFAULT_DB
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        num = lambda k, d: int(float(q.get(k, [d])[0]))
        try:
            pages = {"/": self.html_path, "/index.html": self.html_path,
                     "/gas": os.path.join(os.path.dirname(self.html_path), "gas.html")}
            if url.path in pages:
                with open(pages[url.path], "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            # geen mode=ro: een WAL-database zonder open schrijver heeft geen -shm-bestand,
            # en dat kan een alleen-lezen verbinding niet aanmaken (bv. bij serve --no-collect)
            conn = sqlite3.connect(self.db_path, timeout=10)
            conn.execute("PRAGMA query_only = ON")
            try:
                if url.path == "/api/summary":
                    body = api_summary(conn)
                elif url.path == "/api/power":
                    body = api_power(conn, num("seconds", 86400))
                elif url.path == "/api/daily":
                    body = api_daily(conn, num("days", 30))
                elif url.path == "/api/ev":
                    body = ev_status(conn)
                elif url.path == "/api/ere":
                    body = api_ere(conn)
                elif url.path == "/api/gas/timeline":
                    body = api_gas_timeline(conn, num("seconds", 86400))
                elif url.path == "/api/gas":
                    body = api_gas(conn)
                elif url.path == "/api/monthly":
                    body = api_monthly(conn, num("year", datetime.now().year))
                else:
                    return self._send(404, b"niet gevonden", "text/plain")
            finally:
                conn.close()
            self._send(200, json.dumps(body).encode(), "application/json")
        except (sqlite3.Error, ValueError, OSError) as e:
            self._send(500, json.dumps({"error": str(e)}).encode(), "application/json")

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/api/ev/fetch":
            return self._send(404, b"niet gevonden", "text/plain")
        try:
            body = ev_expect(self.db_path)
            self._send(200, json.dumps(body).encode(), "application/json")
        except (sqlite3.Error, OSError) as e:
            self._send(500, json.dumps({"error": str(e)}).encode(), "application/json")

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):  # geen regel per request
        pass


def cmd_serve(args) -> None:
    open_db(args.db).close()  # zorg dat schema bestaat
    load_env()  # o.a. aannames voor vermeden benzine
    stop = install_stop_handler()
    collector = None
    if not args.no_collect:
        host = resolve_host(args)
        connect_meter(host, args.db, args.interval)
        collector = threading.Thread(
            target=collect_loop, daemon=True,
            args=(host, args.db, args.interval, args.raw, True, stop))
        collector.start()
    if not args.no_history:
        threading.Thread(target=history_loop, daemon=True, args=(args.db, stop)).start()
    if not args.no_solar:
        threading.Thread(target=solar_loop, daemon=True, args=(args.db, stop)).start()
    if not args.no_ere:
        threading.Thread(target=ere_loop, daemon=True, args=(args.db, stop)).start()
    conn = open_db(args.db)
    st = ev_status(conn)
    conn.close()
    if st["needed"]:
        print(f"Laadpaal: data t/m {st['last_day'] or '-'}. Log in bij 50five en klik op het dashboard "
              f"op 'Ophalen' om {st['start']} t/m {st['end']} op te halen.", flush=True)

    DashboardHandler.db_path = args.db
    server = ThreadingHTTPServer((args.bind, args.port), DashboardHandler)
    server.timeout = 0.5
    shown = "localhost" if args.bind in ("127.0.0.1", "0.0.0.0") else args.bind
    print(f"Dashboard: http://{shown}:{args.port}  (stoppen met Ctrl+C)")
    if args.bind == "0.0.0.0":
        print("Ook bereikbaar vanaf andere apparaten op je netwerk via het IP van deze computer.")
    while not stop.is_set():
        server.handle_request()
    server.server_close()
    if collector:
        collector.join(timeout=5)
    print("\nGestopt.")


def cmd_stats(args) -> None:
    conn = open_db(args.db)
    total, first, last = conn.execute(
        "SELECT COUNT(*), MIN(ts), MAX(ts) FROM readings").fetchone()
    if not total:
        print("Nog geen metingen in de database.")
        return
    fmt = lambda t: datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")
    print(f"{total} metingen van {fmt(first)} t/m {fmt(last)}\n")

    rows = conn.execute(
        """
        SELECT date(ts, 'unixepoch', 'localtime') AS dag,
               MAX(import_kwh) - MIN(import_kwh),
               MAX(export_kwh) - MIN(export_kwh),
               MAX(gas_m3) - MIN(gas_m3),
               AVG(active_power_w),
               MAX(active_power_w),
               COUNT(*)
        FROM readings
        WHERE ts >= strftime('%s', 'now', ?)
        GROUP BY dag ORDER BY dag
        """,
        (f"-{args.days} days",),
    ).fetchall()

    print(f"{'dag':10}  {'afname':>9}  {'terug':>9}  {'netto':>9}  {'gas':>7}  "
          f"{'gem. W':>7}  {'piek W':>7}  {'n':>6}")
    n = lambda v, f: format(v, f) if v is not None else "-"
    for dag, imp, exp, gas, avg, peak, cnt in rows:
        net = (imp or 0) - (exp or 0)
        print(f"{dag:10}  {n(imp, '7.2f')}kWh  {n(exp, '7.2f')}kWh  {net:7.2f}kWh  "
              f"{n(gas, '5.2f')}m³  {n(avg, '7.0f')}  {n(peak, '7.0f')}  {cnt:6}")
    print("\nLet op: dagwaarden lopen van eerste tot laatste meting van die dag.")


def cmd_export(args) -> None:
    conn = open_db(args.db)
    cur = conn.execute(f"SELECT ts, {', '.join(FIELDS)} FROM readings ORDER BY ts")
    with open(args.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["tijd", *FIELDS])
        for row in cur:
            w.writerow([datetime.fromtimestamp(row[0]).isoformat(), *row[1:]])
    print(f"Geëxporteerd naar {args.out}")


def main() -> None:
    p = argparse.ArgumentParser(description="HomeWizard P1 meter uitlezen en opslaan")
    p.add_argument("--db", default=os.environ.get("P1_DB", DEFAULT_DB),
                   help="pad naar SQLite-database (standaard: p1.db naast dit script)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("discover", help="zoek HomeWizard apparaten op het netwerk")
    s.add_argument("--timeout", type=float, default=4.0)
    s.set_defaults(func=cmd_discover)

    s = sub.add_parser("now", help="toon de huidige meting")
    s.add_argument("--host", help="IP-adres van de P1 meter (of env P1_HOST)")
    s.add_argument("--json", action="store_true", help="toon de volledige API-respons")
    s.set_defaults(func=cmd_now)

    s = sub.add_parser("collect", help="meet continu en sla op in de database")
    s.add_argument("--host", help="IP-adres van de P1 meter (of env P1_HOST)")
    s.add_argument("--interval", type=float, default=10.0, help="seconden tussen metingen")
    s.add_argument("--raw", action="store_true", help="bewaar ook de volledige JSON per meting")
    s.add_argument("--quiet", action="store_true", help="geen uitvoer per meting")
    s.set_defaults(func=cmd_collect)

    s = sub.add_parser("serve", help="webdashboard (en meet tegelijk door)")
    s.add_argument("--host", help="IP-adres van de P1 meter (of env P1_HOST)")
    s.add_argument("--port", type=int, default=8080)
    s.add_argument("--bind", default="127.0.0.1",
                   help="adres om op te luisteren; 0.0.0.0 = ook vanaf telefoon/tablet")
    s.add_argument("--interval", type=float, default=10.0, help="seconden tussen metingen")
    s.add_argument("--raw", action="store_true", help="bewaar ook de volledige JSON per meting")
    s.add_argument("--no-collect", action="store_true",
                   help="alleen dashboard tonen; niet zelf meten (als 'collect' al draait)")
    s.add_argument("--no-history", action="store_true",
                   help="historie uit SlimmemeterPortal niet automatisch bijwerken")
    s.add_argument("--no-solar", action="store_true", help="zonnepanelen (Growatt) niet bijwerken")
    s.add_argument("--no-ere", action="store_true", help="ERE-prijs (Joulo) niet bijwerken")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("import-history",
                       help="haal historie op uit SlimmemeterPortal.nl (sleutel in .env)")
    s.add_argument("--start", default=f"{datetime.now().year}-01-01", help="YYYY-MM-DD")
    s.add_argument("--end", help="YYYY-MM-DD (standaard: vandaag)")
    s.add_argument("--api-key", help="anders SMP_API_KEY uit .env of omgeving")
    s.add_argument("--force", action="store_true", help="ook dagen die al compleet zijn opnieuw ophalen")
    s.add_argument("--kind", choices=["alles", "stroom", "gas"], default="alles",
                   help="alleen stroom of alleen gas ophalen")
    s.set_defaults(func=cmd_import_history)

    s = sub.add_parser("import-ev", help="importeer laadpaalrapport (.xlsx) met transacties per dag")
    s.add_argument("file", nargs="?", help="pad naar .xlsx (standaard: nieuwste ~/Downloads/report_*.xlsx)")
    s.set_defaults(func=cmd_import_ev)

    s = sub.add_parser("import-solar", help="haal opwek van de zonnepanelen op (Growatt)")
    s.add_argument("--start", default=f"{datetime.now().year}-01-01", help="YYYY-MM-DD")
    s.set_defaults(func=cmd_import_solar)

    s = sub.add_parser("import-ere", help="haal de wekelijkse ERE-prijs op (Joulo, open feed)")
    s.set_defaults(func=cmd_import_ere)

    s = sub.add_parser("event", help="leg een wijziging vast (bv. thermostaat) voor een voor/na-vergelijking")
    s.add_argument("day", nargs="?", help="YYYY-MM-DD (zonder argumenten: toon lijst)")
    s.add_argument("label", nargs="?", help="omschrijving")
    s.add_argument("--remove", metavar="YYYY-MM-DD", help="verwijder de wijziging op deze dag")
    s.set_defaults(func=cmd_event)

    s = sub.add_parser("stats", help="verbruik per dag")
    s.add_argument("--days", type=int, default=14)
    s.set_defaults(func=cmd_stats)

    s = sub.add_parser("export", help="exporteer alle metingen naar CSV")
    s.add_argument("--out", default="metingen.csv")
    s.set_defaults(func=cmd_export)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
