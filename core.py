#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Такси ТАП! — жалпы өзөк: база, гео, баа.

ТАП!тын core.py үлгүсү менен:
  DATABASE_URL коюлса  -> Postgres (Railway)
  Коюлбаса             -> SQLite, taxi.db файлы (жергиликтүү сыноо)

Код өзгөрбөй эле экөөндө тең иштейт.
"""

import base64
import datetime
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))

# Туруктуу диск (документтер, чектер). Railway'де Volume тиркелет.
DATA_DIR = (os.environ.get("DATA_DIR") or os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
            or os.path.join(BASE, "data"))
UPLOADS = os.path.join(DATA_DIR, "uploads")
SITE_URL = (os.environ.get("SITE_URL") or "").rstrip("/")
PAY_INFO = os.environ.get("PAY_INFO") or "MBank: +996 ___ ___ ___ (аты-жөнү)"

ADMIN_IDS = ["tg:" + x.strip() for x in (os.environ.get("ADMIN_IDS") or "").split(",") if x.strip()]
ADMIN_PHONES = [x.strip() for x in (os.environ.get("ADMIN_PHONES") or "").split(",") if x.strip()]

DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
IS_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
SQLITE_PATH = os.environ.get("SQLITE_PATH") or os.path.join(BASE, "taxi.db")


def _env_num(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


# ==================== Жөндөөлөр ====================
# Баары Railway → Variables аркылуу өзгөрөт, код тийбейт.

COMMISSION_PCT = _env_num("COMMISSION_PCT", 0)     # пилотто 0 = бекер
MIN_BALANCE = _env_num("MIN_BALANCE", 0)           # мындан аз болсо заказ келбейт
OFFER_SEC = _env_num("OFFER_SEC", 15)              # айдоочуга сунуштун мөөнөтү (айдоочу көргөндөн баштап)
OFFER_GRACE = _env_num("OFFER_GRACE", 10)          # айдоочу али көрө элек болсо (экран өчүк) — кошумча күтүү
SEARCH_MAX_SEC = _env_num("SEARCH_MAX_SEC", 180)   # андан кийин издөө токтойт
LOC_TTL_SEC = _env_num("LOC_TTL_SEC", 600)         # координат ушунча эскирсе — офлайн
ROAD_FACTOR = _env_num("ROAD_FACTOR", 1.3)         # түз сызык → жол аралыгы
AVG_SPEED_KMH = _env_num("AVG_SPEED_KMH", 25)
TRAFFIC_FACTOR = _env_num("TRAFFIC_FACTOR", 1.3)   # OSRM убактысы бош жол үчүн — шаарда көбүрөөк
OSRM_URL = (os.environ.get("OSRM_URL") or "https://router.project-osrm.org").rstrip("/")

# Радиус издөө убактысына жараша кеңейет: (секунд, км)
# Сыноо үчүн гана: бир номер өзүнүн заказын айдоочу катары ала алат.
# Чыныгы иште 0 болушу керек (жалган сапар, рейтинг топтоонун алдын алат).
TEST_SELF_ORDER = os.environ.get("TEST_SELF_ORDER") == "1"

RADIUS_STEPS = [(60, 3.0), (120, 5.0), (10 ** 9, 8.0)]

# Мисал тарифтер — /tarif буйругу менен ар шаарга өзүнчө коюлат.
DEFAULT_TARIFF = {
    "base": _env_num("TARIFF_BASE", 60),
    "per_km": _env_num("TARIFF_KM", 18),
    "per_min": _env_num("TARIFF_MIN", 3),
    "min_price": _env_num("TARIFF_MINPRICE", 100),
}

# Шаарлардын борбору (lat, lon). Жүргүнчүнүн чекити эң жакынына
# 40 км ичинде болсо, ошол шаарга жазылат.
CITIES = {
    "Бишкек": (42.8746, 74.5698),
    "Ош": (40.5283, 72.7985),
    "Каракол": (42.4907, 78.3936),
    "Токмок": (42.8417, 75.2911),
    "Нарын": (41.4287, 75.9911),
    "Талас": (42.5228, 72.2427),
    "Манас": (40.9333, 73.0017),          # мурунку Жалал-Абад шаары (2025-ж. сентябрь)
    "Баткен": (40.0629, 70.8194),
    "Балыкчы": (42.4600, 76.1870),
    "Кара-Балта": (42.8142, 73.8481),
    "Базар-Коргон": (41.0377, 72.7470),
}

# Шаарга жараша демейки тариф (админ панелинен өзгөрөт).
# Базар-Коргон — Яндекс Go «Эконом», 2026-11-10:
#   2,5 км / 9 мүн → 64 с · 2,6 км / 11 мүн → 82 с · 6 км / 12 мүн → 118 с
# Ушул тариф менен: 60 · 70 · 110 с (Яндекстен 6–15% арзан).
CITY_TARIFFS = {
    "Базар-Коргон": {"base": 10, "per_km": 13, "per_min": 2, "min_price": 60},
}
CITY_RADIUS_KM = 40


# ==================== База ====================
# Ар бир агым өз туташуусун сактайт; үзүлүп калса, кайра ачылат.

_local = threading.local()


def _new_conn():
    if IS_PG:
        import psycopg2
        return psycopg2.connect(DATABASE_URL, sslmode=os.environ.get("PGSSLMODE", "prefer"))
    conn = sqlite3.connect(SQLITE_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _connect():
    conn = getattr(_local, "conn", None)
    if conn is not None and not getattr(conn, "closed", 0):
        return conn
    conn = _new_conn()
    _local.conn = conn
    return conn


def _drop():
    conn = getattr(_local, "conn", None)
    _local.conn = None
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _broken(e):
    if type(e).__name__ in ("InterfaceError", "AdminShutdown"):
        return True
    t = str(e).lower()
    return any(w in t for w in ("closed", "ssl", "terminat", "connection",
                                "server", "timeout", "broken pipe"))


def _ph(sql):
    """SQLite '?' -> Postgres '%s'. Postgres'те REAL — 4 байттык сан (убакыт ±64 сек тегеректелет),
    ошондуктан таблица түзгөндө/тилке кошкондо DOUBLE PRECISION колдонулат."""
    if not IS_PG:
        return sql
    if sql.lstrip()[:6].upper() in ("CREATE", "ALTER "):
        sql = re.sub(r"\bREAL\b", "DOUBLE PRECISION", sql)
    return sql.replace("?", "%s")


def _pg_widen_real():
    """Бир жолу: Postgres'теги эски REAL (float4) тилкелерди DOUBLE PRECISION кылат.
    float4'тө 1.8e9 сек сыяктуу убакыт 128 секундга чейин тегеректелип, мисалы айдоочунун
    15 секунддук сунушу дароо бүтүп калчу."""
    if not IS_PG:
        return
    try:
        cols = query("SELECT table_name, column_name FROM information_schema.columns "
                     "WHERE table_schema = current_schema() AND data_type = 'real'", (), "all") or []
    except Exception:
        return
    for c in cols:
        try:
            query('ALTER TABLE "%s" ALTER COLUMN "%s" TYPE DOUBLE PRECISION' % (c["table_name"], c["column_name"]))
        except Exception as e:
            print("widen real:", c, e)


def _query_once(sql, params=(), fetch=None):
    """
    fetch: None, "one", "all", "id" (жаңы id), "count" (өзгөргөн саптар)
    """
    conn = _connect()
    try:
        if IS_PG:
            import psycopg2.extras
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        else:
            cur = conn.cursor()
        if fetch == "id":
            cur.execute(_ph(sql + (" RETURNING id" if IS_PG else "")), params)
            new_id = cur.fetchone()["id"] if IS_PG else cur.lastrowid
            conn.commit()
            return new_id
        cur.execute(_ph(sql), params)
        if fetch == "one":
            row = cur.fetchone()
            out = dict(row) if row else None
        elif fetch == "all":
            out = [dict(r) for r in cur.fetchall()]
        elif fetch == "count":
            out = cur.rowcount
        else:
            out = None
        conn.commit()
        return out
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def query(sql, params=(), fetch=None):
    """Суроо. Туташуу үзүлсө, бир жолу кайра аракет кылат."""
    try:
        return _query_once(sql, params, fetch)
    except Exception as e:
        if not _broken(e):
            raise
        _drop()
        return _query_once(sql, params, fetch)


_PK = "SERIAL PRIMARY KEY" if IS_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        uid TEXT PRIMARY KEY,           -- 'ph:+996555123456' — номер = аккаунт
        name TEXT, phone TEXT,
        lang TEXT DEFAULT 'ky',
        tg_uid TEXT,                    -- номерди ырастаган Telegram ('tg:123')
        notify INTEGER DEFAULT 1,       -- Telegram'га билдирүү жиберилсинби
        created_at REAL)""",
    """CREATE TABLE IF NOT EXISTS drivers (
        uid TEXT PRIMARY KEY,
        car_model TEXT, car_color TEXT, car_plate TEXT,
        status TEXT DEFAULT 'pending',  -- pending | active | blocked
        rating REAL DEFAULT 5.0, rated INTEGER DEFAULT 0,
        rides_done INTEGER DEFAULT 0,
        balance REAL DEFAULT 0,
        online INTEGER DEFAULT 0,
        lat REAL, lon REAL, loc_at REAL, live_until REAL,
        busy_ride INTEGER,
        doc_license TEXT, doc_techpass TEXT, doc_car TEXT,   -- сүрөт файлдары
        reject_note TEXT,
        created_at REAL)""",
    f"""CREATE TABLE IF NOT EXISTS rides (
        id {_PK},
        passenger TEXT NOT NULL, driver TEXT,
        city TEXT,
        p_lat REAL, p_lon REAL, d_lat REAL, d_lon REAL,
        dist_km REAL, price REAL, surge REAL DEFAULT 1.0,
        status TEXT NOT NULL DEFAULT 'searching',
        offered_to TEXT, offered_at REAL, tried TEXT DEFAULT '[]',
        cancel_by TEXT,
        created_at REAL, accepted_at REAL, arrived_at REAL,
        started_at REAL, completed_at REAL)""",
    f"""CREATE TABLE IF NOT EXISTS admin_inbox (
        id {_PK}, text TEXT, path TEXT, at REAL)""",
    f"""CREATE TABLE IF NOT EXISTS ride_events (
        id {_PK}, ride_id INTEGER, status TEXT, actor TEXT, at REAL)""",
    f"""CREATE TABLE IF NOT EXISTS balance_tx (
        id {_PK}, driver TEXT, amount REAL,
        kind TEXT,                      -- topup | commission
        status TEXT DEFAULT 'done',     -- pending | done | rejected
        claimed REAL,                   -- айдоочу жазган сумма (чек боюнча)
        ride_id INTEGER, proof TEXT, approved_by TEXT, at REAL)""",
    """CREATE TABLE IF NOT EXISTS ratings (
        ride_id INTEGER PRIMARY KEY, stars INTEGER, at REAL)""",
    """CREATE TABLE IF NOT EXISTS tariffs (
        city TEXT PRIMARY KEY, base REAL, per_km REAL, per_min REAL, min_price REAL)""",
    """CREATE TABLE IF NOT EXISTS web_sessions (
        token TEXT PRIMARY KEY,         -- браузердеги cookie
        uid TEXT,                       -- ырасталгандан кийин: 'ph:+996...'
        phone TEXT, name TEXT,
        kind TEXT DEFAULT 'rider',      -- rider | driver | admin
        verified INTEGER DEFAULT 0,
        created_at REAL)""",
    """CREATE TABLE IF NOT EXISTS promos (
        code TEXT PRIMARY KEY, amount REAL, first_only INTEGER DEFAULT 1,
        max_uses INTEGER DEFAULT 0,      -- 0 = чексиз
        expires TEXT, active INTEGER DEFAULT 1, created_at REAL)""",
    """CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY, value TEXT)""",
    f"""CREATE TABLE IF NOT EXISTS messages (
        id {_PK}, ride_id INTEGER, sender TEXT, text TEXT, at REAL)""",
    """CREATE TABLE IF NOT EXISTS passenger_ratings (
        ride_id INTEGER PRIMARY KEY, stars INTEGER, at REAL)""",
    "CREATE INDEX IF NOT EXISTS idx_msg_ride ON messages(ride_id)",
    f"""CREATE TABLE IF NOT EXISTS addresses (
        id {_PK}, name TEXT, kind TEXT, lat REAL, lon REAL, aliases TEXT, area TEXT,
        source TEXT, hidden INTEGER DEFAULT 0, osm_key TEXT, created_at REAL)""",
    "CREATE INDEX IF NOT EXISTS idx_rides_status ON rides(status)",
    f"""CREATE TABLE IF NOT EXISTS parks (
        id {_PK}, name TEXT, owner_uid TEXT, phone TEXT,
        share REAL DEFAULT 30,           -- комиссиянын канча пайызы паркка
        ref_bonus REAL DEFAULT 20,       -- парк тарткан жаңы жүргүнчүнүн биринчи сапары үчүн, сом
        promo TEXT, active INTEGER DEFAULT 1, created_at REAL)""",
    f"""CREATE TABLE IF NOT EXISTS park_payouts (
        id {_PK}, park_id INTEGER, amount REAL, note TEXT, at REAL)""",
    f"""CREATE TABLE IF NOT EXISTS driver_online (
        uid TEXT, day TEXT, sec REAL DEFAULT 0, PRIMARY KEY (uid, day))""",
    f"""CREATE TABLE IF NOT EXISTS quote_log (
        id {_PK}, uid TEXT, city TEXT, price REAL, at REAL, ordered INTEGER DEFAULT 0)""",
    f"""CREATE TABLE IF NOT EXISTS offer_log (
        id {_PK}, ride_id INTEGER, driver TEXT, city TEXT, result TEXT, at REAL)""",
    "CREATE INDEX IF NOT EXISTS idx_quote_log ON quote_log(uid, at)",
    f"""CREATE TABLE IF NOT EXISTS park_acts (
        id {_PK}, park_id INTEGER, period TEXT, data TEXT, status TEXT DEFAULT 'sent',
        comment TEXT, created_at REAL, answered_at REAL, reminded INTEGER DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS idx_tx_kind ON balance_tx(kind, at)",
    "CREATE INDEX IF NOT EXISTS idx_drivers_online ON drivers(online, status)",
    # Сапардын чыныгы жолу (айдоочунун GPS чекиттери, сапар учурунда гана)
    """CREATE TABLE IF NOT EXISTS ride_track (ride_id INTEGER, lat REAL, lon REAL, at REAL)""",
    "CREATE INDEX IF NOT EXISTS idx_ride_track ON ride_track(ride_id, at)",
]


# Эски базага жаңы тилкелер (таблица мурун түзүлгөн болсо)
NEW_COLUMNS = {
    "ratings": {"tags": "TEXT", "comment": "TEXT", "car_ok": "INTEGER"},   # мактоо/нааразычылык, пикир (жашыруун)
    "addresses": {"approx": "INTEGER DEFAULT 0",        # жери болжолдуу (аты гана белгилүү)
                  "status": "TEXT DEFAULT 'ok'",        # ok | pending (жүргүнчү/айдоочу сунуштаган)
                  "votes": "INTEGER DEFAULT 0", "suggested_by": "TEXT"},
    "users": {"role": "TEXT", "signup_as": "TEXT", "park_ref": "INTEGER", "park_ref_at": "REAL", "tg_uid": "TEXT", "notify": "INTEGER DEFAULT 1", "terms_at": "REAL",
              "places": "TEXT",                              # {"home": {...}, "work": {...}}
              "p_rating": "REAL", "p_rated": "INTEGER DEFAULT 0",
              "avatar": "TEXT",
              "park_ref_drv": "TEXT"},                       # QR'ын сканерлеткен айдоочу                             # профилдин сүрөтү (uploads ичиндеги файл)   # айдоочулар берген баа
    "web_sessions": {"agreed": "INTEGER DEFAULT 0"},
    "parks": {"code": "TEXT", "scans": "INTEGER DEFAULT 0", "self_approve": "INTEGER DEFAULT 0",   # айдоочуларын өзү тастыктайт
              "share_months": "INTEGER DEFAULT 6", "share_after": "REAL DEFAULT 50"},   # QR коду (автоматтык) жана сканерлөөлөр
    "drivers": {"qr_scans": "INTEGER DEFAULT 0",
                "cancel_block": "REAL",                     # көп жокко чыгарса — ушул убакытка чейин заказ жок
                "seen_at": "REAL", "away_note": "TEXT",   # сайт акыркы жолу ачык турган убакыт / эскертилген этап
                "doc_license": "TEXT", "doc_techpass": "TEXT", "doc_car": "TEXT",
                "reject_note": "TEXT",
                "classes": "TEXT",                 # 'econom,delivery,comfort,minivan'
                "cls_off": "TEXT",                 # айдоочу өзү өчүргөн заказ түрлөрү: 'delivery,stops'
                "next_ride": "INTEGER",            # сапар бүтө электе алган кийинки заказ
                "home_lat": "REAL", "home_lon": "REAL", "home_on": "INTEGER DEFAULT 0",
                "home_day": "TEXT", "home_uses": "INTEGER DEFAULT 0",
                "out_since": "REAL",
                "area_free": "INTEGER DEFAULT 0",          # админ уруксаты: аймак чектөөсүз (тест үчүн)
                "activity": "INTEGER DEFAULT 100",
                "park_id": "INTEGER",
                "doc_selfie": "TEXT",                # күбөлүктү кармап тартылган селфи
                "photos": "TEXT", "photo_at": "REAL",  # фотоконтроль: {"front","back","left","right"} файлдар, жиберилген убакыт
                "photo_status": "TEXT", "photo_note": "TEXT",   # pending | ok | rejected, баш тартуу себеби
                "lic_until": "TEXT",
                # Кошумча документтер: ОСАГО жана такси лицензиясы (мөөнөтү, сүрөтү, номери, абалы pending|ok|rejected)
                "osago_until": "TEXT", "osago_photo": "TEXT", "osago_no": "TEXT", "osago_st": "TEXT",
                "tlic_until": "TEXT", "tlic_photo": "TEXT", "tlic_no": "TEXT", "tlic_st": "TEXT",
                "goal": "INTEGER",
                "car_year": "INTEGER",
                "approved_by": "TEXT", "approved_at": "REAL",   # admin | park:<id> — ким тастыктады
                "blocked_by": "TEXT",
                "diag_dev": "TEXT", "diag_at": "REAL"},          # телефондон келген диагностика (GPS, үн, батарея…)                          # admin | park:<id> — ким бөгөттөдү                  # күндүк максат (сом)                # күбөлүктүн мөөнөтү YYYY-MM-DD                # таксопарк (жок болсо — өз алдынча)   # активдүүлүк 0..100 (Яндекс Pro'догудай)              # аймактан сыртка чыккан убакыт
    "balance_tx": {"claimed": "REAL"},
    "tariffs": {"inc_km": "REAL DEFAULT 0", "inc_min": "REAL DEFAULT 0"},   # отуруу баасына кирген км/мүн (Яндекстей)
    "rides": {"stops": "TEXT", "stop_i": "INTEGER", "offer_seen": "REAL", "del_size": "TEXT", "disp_by": "TEXT", "stop_at": "REAL", "stop_wait": "REAL DEFAULT 0",       # айдоочу сунушту көргөн убакыт
        "note": "TEXT", "source": "TEXT",   # source: web | phone (диспетчер)
              "est_min": "REAL",
              "cancel_reason": "TEXT", "accept_km": "REAL", "requeued": "INTEGER DEFAULT 0",                           # маршруттун пробкасыз убактысы (автоматтык баа үчүн)
              "promo": "TEXT", "discount": "REAL DEFAULT 0",
              "scheduled_at": "REAL",                      # алдын ала заказ
              "cls": "TEXT",                               # econom | comfort | minivan | delivery
              "other_name": "TEXT", "other_phone": "TEXT", # башка адамга / жеткирүүдө алуучу
              "p_addr": "TEXT", "d_addr": "TEXT",
              "wait_fee": "REAL DEFAULT 0",                # акылуу күтүү
              "share_tok": "TEXT"},                        # сапарды бөлүшүү шилтемеси
}


def init_db():
    """Таблицаларды түзөт. Кайра-кайра чакырса коопсуз."""
    for sql in SCHEMA:
        query(sql)
    for table, cols in NEW_COLUMNS.items():
        for col, typ in cols.items():
            try:
                query("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, typ))
            except Exception:
                pass                      # тилке мурунтан бар
    _pg_widen_real()
    try:                                  # эски номерлер → «04KG338APG» (бир жолу)
        for d in query("SELECT uid, car_plate FROM drivers WHERE car_plate IS NOT NULL", (), "all"):
            n = norm_plate(d["car_plate"])
            if n and n != d["car_plate"]:
                query("UPDATE drivers SET car_plate=? WHERE uid=?", (n, d["uid"]))
    except Exception:
        pass
    os.makedirs(UPLOADS, exist_ok=True)


def now():
    return time.time()


# ==================== Колдонуучу ====================

def get_user(uid):
    return query("SELECT * FROM users WHERE uid=?", (uid,), "one")


def ensure_user(uid, name=""):
    u = get_user(uid)
    if u:
        return u
    query("INSERT INTO users (uid, name, created_at) VALUES (?, ?, ?)", (uid, name, now()))
    return get_user(uid)


def set_user(uid, **fields):
    if not fields:
        return
    cols = ", ".join("%s=?" % k for k in fields)
    query("UPDATE users SET %s WHERE uid=?" % cols, tuple(fields.values()) + (uid,))


def is_admin(uid):
    u = get_user(uid) or {}
    return bool(u) and (u.get("tg_uid") in ADMIN_IDS
                        or (u.get("phone") or "") in [phone_uid(p)[3:] for p in ADMIN_PHONES
                                                      if phone_uid(p)])


def is_disp(uid):
    """Диспетчер: телефон заказдарын гана берет (админдин башка укуктары жок)."""
    return bool(uid) and ((get_user(uid) or {}).get("role") == "disp")


def set_disp(phone, on=True, name=None):
    uid = phone_uid(phone)
    if not uid:
        return None
    u = ensure_user(uid, name)
    set_user(uid, phone=uid[3:], role="disp" if on else None, **({"name": name} if name and not u.get("name") else {}))
    return uid


def dispatchers():
    """Диспетчерлердин тизмеси + бүгүнкү жана 30 күндүк жыйынтыгы."""
    t, day = now(), day_start()
    out = []
    for u in query("SELECT uid, name, phone FROM users WHERE role='disp' ORDER BY name", (), "all") or []:
        st = {}
        for k, since in (("day", day), ("month", t - 30 * 86400)):
            r = query("SELECT COUNT(*) AS n, SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) AS ok FROM rides "
                      "WHERE disp_by=? AND created_at>=?", (u["uid"], since), "one") or {}
            st[k] = {"n": int(r.get("n") or 0), "ok": int(r.get("ok") or 0)}
        out.append({"uid": u["uid"], "name": u.get("name") or "", "phone": u.get("phone") or "", **st})
    return out


def tg_of(uid):
    """Билдирүү кайда барат: Telegram чаты (же None)."""
    if uid.startswith("tg:"):
        return uid
    u = get_user(uid) or {}
    return u.get("tg_uid") if u.get("notify", 1) else None


# ==================== Айдоочу ====================

def get_driver(uid):
    return query("SELECT * FROM drivers WHERE uid=?", (uid,), "one")


def add_driver(uid, model, color, plate):
    if get_driver(uid):
        query("UPDATE drivers SET car_model=?, car_color=?, car_plate=?, status='pending' "
              "WHERE uid=?", (model, color, plate, uid))
    else:
        query("INSERT INTO drivers (uid, car_model, car_color, car_plate, created_at) "
              "VALUES (?, ?, ?, ?, ?)", (uid, model, color, plate, now()))


def set_driver(uid, **fields):
    cols = ", ".join("%s=?" % k for k in fields)
    query("UPDATE drivers SET %s WHERE uid=?" % cols, tuple(fields.values()) + (uid,))


def driver_location(uid, lat, lon, live_period=None, msg_date=None):
    """
    Telegram live location: ар жаңыртуу ушул жерге келет.
    Айдоочу турган жерде турса, Telegram жаңыртуу жибербейт —
    ошондуктан онлайнды live_until (бөлүшүү мөөнөтү) боюнча эсептейбиз.
    """
    t = now()
    fields = {"lat": lat, "lon": lon, "loc_at": t, "online": 1}
    cur = query("SELECT out_since, area_free FROM drivers WHERE uid=?", (uid,), "one") if AREA_ON else None
    if AREA_ON and not (cur and cur.get("area_free")) and not in_area_buf(lat, lon):
        fields["out_since"] = (cur and cur["out_since"]) or t
    else:
        fields["out_since"] = None
    if live_period:
        fields["live_until"] = (msg_date or t) + live_period
    set_driver(uid, **fields)
    try:
        track_point(uid, lat, lon, t)
    except Exception as e:                 # жолду жазуу — кошумча, негизги иш токтобосун
        print("track:", e)


TRACK_MIN_M = 20          # 20 метрден аз жылса — жаңы чекит жазылбайт
TRACK_MAX = 3000          # бир сапарга эң көп чекит


def track_point(uid, lat, lon, t=None):
    """Айдоочу сапарда (in_trip) болсо — GPS чекитин сапардын жолуна кошот."""
    d = query("SELECT busy_ride FROM drivers WHERE uid=?", (uid,), "one")
    rid = d and d.get("busy_ride")
    if not rid:
        return
    r = query("SELECT status FROM rides WHERE id=?", (rid,), "one")
    if not r or r["status"] != "in_trip":
        return
    last = query("SELECT lat, lon FROM ride_track WHERE ride_id=? ORDER BY at DESC LIMIT 1", (rid,), "one")
    if last and haversine_km(last["lat"], last["lon"], lat, lon) * 1000 < TRACK_MIN_M:
        return
    n = query("SELECT COUNT(*) AS n FROM ride_track WHERE ride_id=?", (rid,), "one")
    if n and n["n"] >= TRACK_MAX:
        return
    query("INSERT INTO ride_track (ride_id, lat, lon, at) VALUES (?, ?, ?, ?)", (rid, lat, lon, t or now()))


def driver_trip(uid, rid):
    """Айдоочунун бир сапары: даректер, убакыт, акча, жүргүнчүнүн баасы, жана жолу
    (чыныгы GPS жолу болсо — ошол, болбосо — А → токтоочу жерлер → Б маршруту)."""
    r = query("SELECT * FROM rides WHERE id=? AND driver=?", (rid, uid), "one")
    if not r:
        return None
    pts = query("SELECT lat, lon FROM ride_track WHERE ride_id=? ORDER BY at", (rid,), "all") or []
    track = [[round(p["lat"], 5), round(p["lon"], 5)] for p in pts]
    if len(track) > 400:                   # көп болсо — сейректетебиз
        k = len(track) / 400.0
        track = [track[int(i * k)] for i in range(400)] + [track[-1]]
    sts = ride_stops(r)
    plan = None
    if len(track) < 2 and r.get("d_lat") is not None:
        try:
            plan = route_via(r["p_lat"], r["p_lon"], [x["p"] for x in sts], r["d_lat"], r["d_lon"]).get("coords")
        except Exception:
            plan = None
    tx = {}
    for t in query("SELECT kind, SUM(amount) AS a FROM balance_tx WHERE driver=? AND ride_id=? AND status='done' GROUP BY kind",
                   (uid, rid), "all") or []:
        tx[t["kind"]] = round(float(t["a"] or 0))
    st = query("SELECT stars FROM ratings WHERE ride_id=?", (rid,), "one")
    return {"id": r["id"], "status": r["status"], "cls": r.get("cls") or "econom", "price": r.get("price"),
            "dist_km": r.get("dist_km"), "p": [r["p_lat"], r["p_lon"]],
            "d": [r["d_lat"], r["d_lon"]] if r.get("d_lat") is not None else None,
            "p_addr": r.get("p_addr"), "d_addr": r.get("d_addr"), "stops": sts,
            "created_at": r.get("created_at"), "started_at": r.get("started_at"), "completed_at": r.get("completed_at"),
            "fee": -tx.get("commission", 0), "tax": -tx.get("tax", 0), "ins": -tx.get("ins", 0), "bonus": tx.get("promo", 0),
            "stars": st and st.get("stars"), "track": track, "plan": plan}


def is_available(d, t=None):
    t = t or now()
    if not d or d["status"] != "active" or not d["online"] or d["busy_ride"]:
        return False
    if d["lat"] is None or (d["balance"] or 0) < min_balance():
        return False
    if (d.get("cancel_block") or 0) > t:
        return False
    live = (d["live_until"] or 0) > t
    fresh = t - (d["loc_at"] or 0) < LOC_TTL_SEC
    return live or fresh


OUT_MAX_SEC = float(os.environ.get("OUT_MAX_MIN") or 10) * 60   # аймактан сыртта ушунча турса — өзү линиядан чыгат


def auto_offline_out():
    """Аймактан сыртта OUT_MAX_SEC'тен ашык линияда турган (сапарсыз) айдоочуларды офлайн кылат."""
    if not AREA_ON:
        return []
    rows = query("SELECT uid FROM drivers WHERE online=1 AND busy_ride IS NULL AND next_ride IS NULL AND out_since IS NOT NULL "
                 "AND out_since<? AND COALESCE(area_free, 0)=0", (now() - OUT_MAX_SEC,), "all")
    for d in rows:
        set_driver(d["uid"], online=0, live_until=None, out_since=None)
    return [d["uid"] for d in rows]


def online_drivers(city=None):
    rows = query("SELECT * FROM drivers WHERE online=1 AND status='active'", (), "all")
    t = now()
    out = [d for d in rows if is_available(d, t)]
    if city:
        out = [d for d in out if city_of(d["lat"], d["lon"]) == city]
    return out


PEER_KM = 3.0


def peers(uid, km=PEER_KM):
    """Айдоочунун картасы үчүн: жакын жердеги линиядагы башка таксилер.
    Так жайгашуу берилбейт (~100 м тегеректелет), аты/номери жок."""
    me = get_driver(uid)
    if not me or me["lat"] is None:
        return []
    t, out = now(), []
    for d in query("SELECT uid, lat, lon, busy_ride, live_until, loc_at FROM drivers "
                   "WHERE online=1 AND status='active' AND lat IS NOT NULL AND uid<>?", (uid,), "all"):
        if not ((d["live_until"] or 0) > t or t - (d["loc_at"] or 0) < LOC_TTL_SEC):
            continue
        if haversine_km(me["lat"], me["lon"], d["lat"], d["lon"]) <= km:
            out.append({"lat": round(d["lat"], 3), "lon": round(d["lon"], 3), "busy": bool(d["busy_ride"])})
    return out


def add_tx(driver, amount, kind, status="done", ride_id=None, proof=None):
    tx = query("INSERT INTO balance_tx (driver, amount, kind, status, ride_id, proof, at) "
               "VALUES (?, ?, ?, ?, ?, ?, ?)",
               (driver, amount, kind, status, ride_id, proof, now()), "id")
    if status == "done":
        query("UPDATE drivers SET balance=balance+? WHERE uid=?", (amount, driver))
    return tx


def request_topup(driver, claimed, proof):
    """Айдоочу чектин сүрөтүн жүктөдү → админ текшерет."""
    return query("INSERT INTO balance_tx (driver, amount, kind, status, claimed, proof, at) "
                 "VALUES (?, 0, 'topup', 'pending', ?, ?, ?)",
                 (driver, claimed, proof, now()), "id")


def approve_tx(tx_id, amount, admin):
    """Скриншот текшерилди → баланска кошулат. Эки жолу кошулбайт."""
    n = query("UPDATE balance_tx SET status='done', amount=?, approved_by=? "
              "WHERE id=? AND status='pending'", (amount, admin, tx_id), "count")
    if not n:
        return None
    tx = query("SELECT * FROM balance_tx WHERE id=?", (tx_id,), "one")
    query("UPDATE drivers SET balance=balance+? WHERE uid=?", (amount, tx["driver"]))
    return tx


def reject_tx(tx_id, admin):
    n = query("UPDATE balance_tx SET status='rejected', approved_by=? "
              "WHERE id=? AND status='pending'", (admin, tx_id), "count")
    return query("SELECT * FROM balance_tx WHERE id=?", (tx_id,), "one") if n else None


# ==================== Гео жана баа ====================

def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ==================== Иштөө аймагы ====================
# Сервис бир аймакта гана иштейт (демейки: Базар-Коргон району).
# Чеги OpenStreetMap'тен бир жолу жүктөлүп, DATA_DIR'ге сакталат.
# Жүктөлбөсө — болжолдуу төрт бурчтук (AREA_BBOX). SERVICE_AREA=off → бүт өлкө.

AREA_ON = (os.environ.get("SERVICE_AREA") or "on").lower() not in ("off", "0", "")
AREA_CITY = os.environ.get("AREA_CITY") or "Базар-Коргон"
AREA_NAME = os.environ.get("AREA_NAME") or "Базар-Коргон району"
AREA_QUERY = os.environ.get("AREA_QUERY") or "Базар-Коргонский район"
# түштүк, батыш, түндүк, чыгыш
AREA_BBOX = [float(x) for x in (os.environ.get("AREA_BBOX") or "40.96,72.45,41.60,73.25").split(",")]
_area = {"geojson": None, "source": "bbox", "units": []}   # units: [{"name", "city", "gj", "approx"}]


def _bbox_geojson(b):
    s_, w, n, e = b
    return {"type": "Polygon", "coordinates": [[[w, s_], [e, s_], [e, n], [w, n], [w, s_]]]}


def _rings(gj):
    """GeoJSON → тышкы шакекчелердин тизмеси [[lon, lat], ...]."""
    if not gj:
        return []
    if gj["type"] == "Polygon":
        return [gj["coordinates"][0]]
    if gj["type"] == "MultiPolygon":
        return [poly[0] for poly in gj["coordinates"]]
    return []


def _in_ring(lat, lon, ring):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def _polys(gj):
    if not gj:
        return []
    return [gj["coordinates"]] if gj["type"] == "Polygon" else list(gj["coordinates"]) if gj["type"] == "MultiPolygon" else []


def _in_gj(lat, lon, gj):
    """Чекит полигондун ичиндеби — тешиктерди (ичиндеги шаарды) эске алат."""
    return any(_in_ring(lat, lon, p[0]) and not any(_in_ring(lat, lon, h) for h in p[1:]) for p in _polys(gj))


def _unit_size(u):
    pts = [p for r in _rings(u["gj"]) for p in r] or [[0, 0]]
    return (max(p[0] for p in pts) - min(p[0] for p in pts)) * (max(p[1] for p in pts) - min(p[1] for p in pts))


def area_geojson():
    return _area["geojson"] or _bbox_geojson(AREA_BBOX)


def in_area(lat, lon):
    if not AREA_ON:
        return True
    return any(_in_ring(lat, lon, r) for r in _rings(area_geojson()))


AREA_BUF_KM = 0.3          # GPS катасы үчүн: чектен 300 м ичинде болсо — аймакта деп эсептейбиз


def area_near(lat, lon):
    """Аймактын чегиндеги эң жакын чекит: (км, [lat, lon]). Аймак жок болсо (None, None)."""
    best, pt = None, None
    kx = math.cos(math.radians(lat)) * 111.32
    for ring in _rings(area_geojson()):
        for i in range(len(ring) - 1):
            (x1, y1), (x2, y2) = ring[i], ring[i + 1]
            ax, ay = (x1 - lon) * kx, (y1 - lat) * 110.57
            bx, by = (x2 - lon) * kx, (y2 - lat) * 110.57
            dx, dy = bx - ax, by - ay
            t = max(0.0, min(1.0, -(ax * dx + ay * dy) / ((dx * dx + dy * dy) or 1e-12)))
            px, py = ax + t * dx, ay + t * dy
            dd = math.hypot(px, py)
            if best is None or dd < best:
                best, pt = dd, [lat + py / 110.57, lon + px / kx]
    return (round(best, 2), [round(pt[0], 6), round(pt[1], 6)]) if best is not None else (None, None)


_entry_cache = {}


def area_entry(lat, lon):
    """«Жол көрсөтүү» үчүн: аймактын ичиндеги эң жакын айыл/шаар (жолдо турат). Жок болсо — чектин эң жакын чекити.
    → {"km": түз аралык чекке чейин, "p": [lat, lon], "name": ат же None}"""
    key = (round(lat, 2), round(lon, 2), id(area_geojson()))
    hit = _entry_cache.get(key)
    if hit and hit[0] > now() - 600:
        return hit[1]
    km, bp = area_near(lat, lon)
    if km is None:
        return None
    best = None
    try:
        gj = area_geojson()
        if _entry_cache.get("v") != id(gj):              # аймактын ичиндеги айылдар — бир жолу эсептелет
            import addrbook
            _entry_cache.clear(); _entry_cache["v"] = id(gj)
            _entry_cache["vil"] = [(r["lat"], r["lon"], r["name"]) for r in addrbook._rows()
                                   if r.get("kind") == "village" and r.get("lat") is not None and in_area(r["lat"], r["lon"])]
        for vlat, vlon, vname in _entry_cache.get("vil", []):
            r = {"lat": vlat, "lon": vlon, "name": vname}
            d = haversine_km(lat, lon, r["lat"], r["lon"])
            if best is None or d < best[0]:
                best = (d, [r["lat"], r["lon"]], r["name"])
    except Exception:                                   # noqa: BLE001
        best = None
    res = {"km": km, "p": best[1], "name": best[2]} if best and best[0] <= km + 25 else {"km": km, "p": bp, "name": None}
    _entry_cache[key] = (now(), res)                    # айыл чектен анча алыс эмес болсо — ошого
    return res


def in_area_buf(lat, lon):
    if not AREA_ON or in_area(lat, lon):
        return True
    km, _ = area_near(lat, lon)
    return km is not None and km <= AREA_BUF_KM


def unit_city(name):
    """«Базар-Коргон району» / «Базар-Коргон шаары» → «Базар-Коргон» (тариф ушул ат менен)."""
    for suf in (" району", " шаары", " облусу"):
        if name.endswith(suf):
            return name[: -len(suf)]
    return name


def area_title():
    """Админ жазган кардарларга көрүнгөн ат (мис. «Базар-Коргон жана Сузак»). Жок болсо — None."""
    try:
        t = (get_setting("area_title") or "").strip()
    except Exception:
        t = ""
    return t or None


def area_label():
    """Билдирүүлөр үчүн: «Базар-Коргон жана Сузак» же «Базар-Коргон району»."""
    return area_title() or (AREA_NAME if AREA_ON else "")


def area_gen():
    """Илик жөндөмө: «Базар-Коргон районунун», «Манас шаарынын», же «иштөө аймагынын»."""
    if not AREA_ON:
        return "иштөө аймагынын"
    if area_title():
        return area_title() + " аймагынын"
    names = [u["name"] for u in _area["units"]] or [AREA_NAME]
    if len(names) != 1:
        return "иштөө аймагынын"
    n = names[0]
    if n.endswith(" району"):
        return n[:-7] + " районунун"
    if n.endswith(" шаары"):
        return n[:-6] + " шаарынын"
    return n + " аймагынын"


# ---------- Аймакты тизмеден тандоо (облус → район/шаар), чектер OpenStreetMap'тен ----------
GEO_KG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "geo_kg.json")
TOWN_RADIUS_KM = 5.0


def geo_kg():
    with open(GEO_KG_PATH, encoding="utf-8") as f:
        return json.load(f)


def geo_find(name, ob=None):
    """Тизмеден район/шаарды табат: {"name", "ru", "ob", "ob_ru", "kind"}."""
    for o in geo_kg():
        if ob and o["name"] != ob:
            continue
        for u in o["units"]:
            if u["name"] == name:
                return {"name": u["name"], "ru": u["ru"], "ob": o["name"], "ob_ru": o.get("ru", ""), "kind": u["kind"]}
            for t in u.get("towns") or []:
                if t["name"] == name:
                    return {"name": t["name"], "ru": t["ru"], "ob": o["name"], "ob_ru": o.get("ru", ""), "kind": "town"}
    return None


def _circle(lat, lon, km, n=32):
    import math
    pts = []
    for i in range(n + 1):
        a = 2 * math.pi * i / n
        pts.append([round(lon + km / (111.32 * math.cos(math.radians(lat))) * math.cos(a), 6),
                    round(lat + km / 110.57 * math.sin(a), 6)])
    return {"type": "Polygon", "coordinates": [pts]}


def _sel_path():
    return os.path.join(DATA_DIR, "area_sel.json")


def _unit_cache(u):
    return os.path.join(DATA_DIR, "area_%s.json" % "".join(c for c in (u["ru"] + u["ob"]) if c.isalnum()))


def _fetch_unit_poly(u):
    """OSM'ден чек. Табылбаса (кичи шаар — чекит гана) → 5 км тегерек. Кайтарат: (gj, approx)."""
    import urllib.parse
    import urllib.request
    import time as _t
    import re as _re
    ru = _re.sub(r"\s*\(.*?\)", "", u["ru"]).strip()            # «город Манас (бывш. Джалал-Абад)» → «город Манас»
    old = _re.search(r"бывш\.\s*([^)]+)\)", u["ru"])               # мурунку аты — OSM'де көбүнчө ошол бойдон
    ob = ", " + u["ob_ru"] if u.get("ob_ru") else ""
    qs = ([old.group(1).strip() + ob, old.group(1).strip()] if old else []) + [ru + ob, ru, u["name"] + ob]
    near = CITIES.get(unit_city(u["name"]))                          # белгилүү шаар болсо — андан алыс жерди албайбыз
    ok = lambda la, lo: not near or haversine_km(near[0], near[1], la, lo) <= 25      # noqa: E731
    point = None
    for q in qs:
        url = ("https://nominatim.openstreetmap.org/search?format=json&polygon_geojson=1"
               "&polygon_threshold=0.001&countrycodes=kg&limit=5&q=" + urllib.parse.quote(q))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "TaksiTAP/1.0 (taxi service)"})
            with urllib.request.urlopen(req, timeout=15) as r:
                res = json.loads(r.read().decode())
        except Exception as e:
            print("  Аймак: %s — жүктөлбөдү (%s)" % (u["name"], e), flush=True)
            res = []
        for x in res:
            gj = x.get("geojson") or {}
            if not x.get("lat") or not ok(float(x["lat"]), float(x["lon"])):
                continue
            if x.get("osm_type") == "relation" and gj.get("type") in ("Polygon", "MultiPolygon"):
                return gj, False
            if point is None:
                point = (float(x["lat"]), float(x["lon"]))
        _t.sleep(1.1)                                   # Nominatim: секундуна 1 суроо
    if point or near:
        point = point or near
        return _circle(point[0], point[1], TOWN_RADIUS_KM), True
    return None, False


def _unit_ok(u, gj):
    """Кэштеги чек туура жердеби (белгилүү шаардан 25 км ичинде)? Эски ката кэштерди кайра жүктөө үчүн."""
    near = CITIES.get(unit_city(u["name"]))
    if not near or not gj:
        return True
    pts = [p for r in _rings(gj) for p in r]
    la = (min(p[1] for p in pts) + max(p[1] for p in pts)) / 2
    lo = (min(p[0] for p in pts) + max(p[0] for p in pts)) / 2
    return haversine_km(near[0], near[1], la, lo) <= 25


def _apply_units(units):
    """units: [{"name","gj","approx"}] → жалпы чек, аты, борбордук шаар, bbox."""
    global AREA_NAME, AREA_CITY, AREA_BBOX
    polys = []
    for u in units:
        gj = u["gj"]
        polys += [gj["coordinates"]] if gj["type"] == "Polygon" else list(gj["coordinates"])
    _area.update(units=[dict(name=u["name"], city=unit_city(u["name"]), gj=u["gj"], approx=u.get("approx"),
                             custom=u.get("custom", False), osm_gj=u.get("osm_gj")) for u in units],
                 geojson={"type": "MultiPolygon", "coordinates": polys}, source="list")
    AREA_NAME = ", ".join(u["name"] for u in units)
    AREA_CITY = unit_city(units[0]["name"])
    pts = [p for r in _rings(_area["geojson"]) for p in r]
    AREA_BBOX = [min(p[1] for p in pts), min(p[0] for p in pts), max(p[1] for p in pts), max(p[0] for p in pts)]


def set_area_units(names):
    """Админ тизмеден тандады: [{"name", "ob"}, ...]. Ката болсо {"error", "name"}."""
    if not names or len(names) > 12:
        return {"error": "bad_count"}
    units = []
    for n in names:
        u = geo_find(n.get("name"), n.get("ob"))
        if not u:
            return {"error": "unknown", "name": n.get("name")}
        try:
            with open(_unit_cache(u), encoding="utf-8") as f:
                c = json.load(f)
            gj, approx = c["gj"], c.get("approx")
            if not _unit_ok(u, gj):
                raise ValueError("bad cache")
        except (OSError, ValueError, KeyError):
            gj, approx = _fetch_unit_poly(u)
            if not gj:
                return {"error": "not_found", "name": u["name"]}
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(_unit_cache(u), "w", encoding="utf-8") as f:
                json.dump({"gj": gj, "approx": approx}, f)
        own = unit_borders().get(u["name"])           # админ оңдогон чек (мис. реформадан кийин чоңойгон шаар)
        units.append(dict(u, gj=own or gj, approx=False if own else approx, custom=bool(own), osm_gj=gj))
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(_sel_path(), "w", encoding="utf-8") as f:
        json.dump([{"name": u["name"], "ob": u["ob"]} for u in units], f, ensure_ascii=False)
    _apply_units(units)
    _merge_custom()                                     # колго тартылган кошумча чек сакталат
    return {"ok": True, "units": [{"name": u["name"], "approx": u["approx"]} for u in units]}


def area_selection():
    try:
        with open(_sel_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        u = geo_find(AREA_NAME)
        return [{"name": u["name"], "ob": u["ob"]}] if u else []


def area_info():
    gj = area_geojson()
    pts = [p for r in _rings(gj) for p in r]
    lons, lats = [p[0] for p in pts], [p[1] for p in pts]
    return {"on": AREA_ON, "name": AREA_NAME, "city": AREA_CITY,
            "center": list(CITIES.get(AREA_CITY) or ((min(lats) + max(lats)) / 2,
                                                     (min(lons) + max(lons)) / 2)),
            "bbox": [min(lats), min(lons), max(lats), max(lons)],
            "geojson": gj, "source": _area["source"], "gen": area_gen(), "title": area_title(), "label": area_label(),
            "units": [{"name": u["name"], "approx": u.get("approx"), "city": u.get("city")} for u in _area["units"]],
            "selection": area_selection(), "updated": _sel_mtime()}


def _sel_mtime():
    """Аймак акыркы жолу өзгөргөн күн (YYYY-MM-DD) — шарттар барагы үчүн."""
    try:
        return time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(_sel_path())))
    except OSError:
        return None


def area_km2(gj):
    """Чектин аянты (км²): тышкы шакектер − тешиктер, жергиликтүү тегиз проекция."""
    if not gj:
        return 0.0
    polys = [gj["coordinates"]] if gj["type"] == "Polygon" else gj["coordinates"]
    tot = 0.0
    for p in polys:
        for i, ring in enumerate(p):
            if len(ring) < 3:
                continue
            la0 = math.radians(sum(q[1] for q in ring) / len(ring))
            xy = [(q[0] * 111.32 * math.cos(la0), q[1] * 110.57) for q in ring]
            a = abs(sum(xy[k][0] * xy[k - 1][1] - xy[k - 1][0] * xy[k][1] for k in range(len(xy)))) / 2
            tot += -a if i else a
    return round(tot, 1)


def border_hist():
    try:
        return get_setting("unit_border_hist") or {}
    except Exception:                                   # noqa: BLE001
        return {}


def area_units_gj():
    """Админ картасы үчүн: ар бир район/шаардын өз чеги + OSM'дин баштапкы чеги + оңдоолордун тарыхы."""
    H = border_hist()
    return [{"name": u["name"], "city": u.get("city"), "gj": u["gj"], "approx": u.get("approx"), "custom": u.get("custom", False),
             "osm_gj": u.get("osm_gj") if u.get("custom") else None, "km2": area_km2(u["gj"]),
             "osm_km2": area_km2(u.get("osm_gj")), "hist": [{"at": h["at"], "km2": h["km2"]} for h in H.get(u["name"], [])]}
            for u in _area["units"]]


def border_places(points):
    """Тартылган чектин ичине кирген айыл/кичи райондордун аттары (addrbook'тон)."""
    try:
        import addrbook
        ring = [(float(p[0]), float(p[1])) for p in points]
        names = [r["name"] for r in addrbook._rows() if r.get("kind") == "village" and _pip(r["lat"], r["lon"], ring)]
        return sorted(set(names))[:20]
    except Exception:                                   # noqa: BLE001
        return []


def _pip(lat, lon, ring):
    ins, j = False, len(ring) - 1
    for i in range(len(ring)):
        yi, xi, yj, xj = ring[i][0], ring[i][1], ring[j][0], ring[j][1]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi:
            ins = not ins
        j = i
    return ins


def unit_borders():
    """Админ колу менен оңдогон район/шаар чектери: {"Манас шаары": geojson, ...} (OSM'дин эски чегинин ордуна)."""
    try:
        return get_setting("unit_borders") or {}
    except Exception:                                   # noqa: BLE001  (база даяр эмес — мис. тесттин башы)
        return {}


def restore_unit_border(name, idx):
    """Тарыхтагы чекке кайтуу (idx — тарыхтагы катар номери)."""
    h = border_hist().get(name) or []
    if not (0 <= idx < len(h)):
        return False
    ring = h[idx]["gj"]["coordinates"][0]
    return set_unit_border(name, [[q[1], q[0]] for q in ring[:-1]])


def set_unit_border(name, points=None, reset=False):
    """Тизмедеги аймактын чегин алмаштыруу. points: [[lat, lon], ...]; reset — OSM'ге кайтуу. Кайтарат: True/False."""
    if not any(u["name"] == name for u in _area["units"]):
        return False
    b = dict(unit_borders())
    if b.get(name):                                     # мурунку оңдолгон чек тарыхка (акыркы 10)
        H = dict(border_hist())
        H[name] = ([{"at": now(), "gj": b[name], "km2": area_km2(b[name])}] + H.get(name, []))[:10]
        set_setting("unit_border_hist", H)
    if reset:
        b.pop(name, None)
    else:
        try:
            pts = [[float(p[0]), float(p[1])] for p in points or []]
        except (TypeError, ValueError, IndexError):
            return False
        if not (3 <= len(pts) <= 500) or not all(39 < p[0] < 44 and 69 < p[1] < 81 for p in pts):
            return False
        ring = [[round(p[1], 6), round(p[0], 6)] for p in pts]
        ring.append(ring[0])
        b[name] = {"type": "Polygon", "coordinates": [ring]}
    set_setting("unit_borders", b)
    r = set_area_units(area_selection())
    return bool(r.get("ok"))


def _custom_path():
    return os.path.join(DATA_DIR, "area_custom.json")


def set_custom_area(points):
    """
    Админ картага тарткан чек: [[lat, lon], ...] (кеминде 3 чекит).
    OSM чегинин ордуна колдонулат; reset_area() менен OSM'ге кайтат.
    """
    pts = []
    for p in points or []:
        try:
            lat, lon = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError):
            return False
        if not (39 <= lat <= 44 and 69 <= lon <= 81):      # Кыргызстандын чеги
            return False
        pts.append([round(lon, 6), round(lat, 6)])
    if len(pts) < 3 or len(pts) > 500:
        return False
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    gj = {"type": "Polygon", "coordinates": [pts]}
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(_custom_path(), "w", encoding="utf-8") as f:
        json.dump(gj, f)
    _area.update(geojson=None, source="bbox")
    _load_area_base(fetch=False)                        # тизмедеги аймак + ушул кошумча
    _merge_custom()
    return True


def reset_area():
    try:
        os.remove(_custom_path())
    except OSError:
        pass
    _area.update(geojson=None, source="bbox", units=[])
    load_area(fetch=False)


def _merge_custom():
    """Колго тартылган чекти тизмеден тандалган аймакка КОШОТ (алмаштырбайт)."""
    global AREA_BBOX
    try:
        with open(_custom_path(), encoding="utf-8") as f:
            extra = json.load(f)
    except (OSError, ValueError):
        return
    if _area.get("source") in ("list+custom", "custom"):
        return                                          # мурунтан кошулган
    polys = []
    base = _area.get("geojson")
    if base and _area.get("source") in ("list", "osm"):
        polys = [base["coordinates"]] if base["type"] == "Polygon" else list(base["coordinates"])
    had = bool(polys)
    polys += [extra["coordinates"]] if extra["type"] == "Polygon" else list(extra["coordinates"])
    _area.update(geojson={"type": "MultiPolygon", "coordinates": polys},
                 source="list+custom" if had else "custom")
    pts = [p for r in _rings(_area["geojson"]) for p in r]
    AREA_BBOX = [min(p[1] for p in pts), min(p[0] for p in pts), max(p[1] for p in pts), max(p[0] for p in pts)]


def load_area(fetch=True):
    """Аймактын чеги: тизмеден тандалган (же OSM) + админ колго тарткан кошумча."""
    if not AREA_ON:
        return
    _load_area_base(fetch)
    _merge_custom()


def _load_area_base(fetch=True):
    try:                                                # тизмеден тандалган райондор/шаарлар
        with open(_sel_path(), encoding="utf-8") as f:
            sel = json.load(f)
        if sel:
            if fetch:
                r = set_area_units(sel)
                if r.get("ok"):
                    print("  Аймак: %s (тизмеден)" % AREA_NAME, flush=True)
                    return
            else:
                units = []
                for n in sel:
                    u = geo_find(n["name"], n.get("ob"))
                    with open(_unit_cache(u), encoding="utf-8") as f:
                        c = json.load(f)
                    own = unit_borders().get(u["name"])
                    units.append(dict(u, gj=own or c["gj"], approx=False if own else c.get("approx"), custom=bool(own), osm_gj=c["gj"]))
                _apply_units(units)
                return
    except (OSError, ValueError, KeyError, TypeError):
        pass
    path = os.path.join(DATA_DIR, "area_%s.json" % "".join(c for c in AREA_QUERY if c.isalnum()))
    try:
        with open(path, encoding="utf-8") as f:
            _area.update(geojson=json.load(f), source="osm")
            return
    except (OSError, ValueError):
        pass
    if not fetch:
        return
    import urllib.parse
    import urllib.request
    url = ("https://nominatim.openstreetmap.org/search?format=json&polygon_geojson=1"
           "&polygon_threshold=0.001&countrycodes=kg&limit=5&q=" + urllib.parse.quote(AREA_QUERY))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "TaksiTAP/1.0 (taxi service)"})
        with urllib.request.urlopen(req, timeout=15) as r:
            res = json.loads(r.read().decode())
        for x in res:
            gj = x.get("geojson") or {}
            if x.get("osm_type") == "relation" and gj.get("type") in ("Polygon", "MultiPolygon"):
                os.makedirs(DATA_DIR, exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(gj, f)
                _area.update(geojson=gj, source="osm")
                print("  Аймак: %s (OpenStreetMap)" % x.get("display_name", "")[:60], flush=True)
                return
        print("  Аймак: OSM'де табылган жок — болжолдуу чек колдонулат", flush=True)
    except Exception as e:
        print("  Аймак: жүктөлбөдү (%s) — болжолдуу чек" % e, flush=True)


def tariff_zones():
    return get_setting("tariff_zones") or []


def set_tariff_zone(city, points, zid=None, delete=False):
    """Админ тарткан жер → ушул тариф (мис. аэропорттун тегереги «Манас» тарифи менен)."""
    if zid and points is None and not delete:          # тарткан жерди өзгөртпөй, тарифин гана алмаштыруу
        zs = tariff_zones()
        z = next((z for z in zs if z.get("id") == zid), None)
        if not z or not city:
            return False
        z["city"] = city
        set_setting("tariff_zones", zs)
        return True
    zs = [z for z in tariff_zones() if z.get("id") != zid]
    if delete:
        set_setting("tariff_zones", zs)
        return True
    try:
        pts = [[float(p[0]), float(p[1])] for p in points or []]
    except (TypeError, ValueError, IndexError):
        return False
    if len(pts) < 3 or not city or not all(39 < p[0] < 44 and 69 < p[1] < 81 for p in pts):
        return False
    ring = [[p[1], p[0]] for p in pts] + [[pts[0][1], pts[0][0]]]
    zs.append({"id": zid or int(now() * 1000) % 10 ** 9, "city": city, "gj": {"type": "Polygon", "coordinates": [ring]}})
    set_setting("tariff_zones", zs)
    return True


def city_of(lat, lon):
    if AREA_ON:
        for z in tariff_zones():                         # админ кол менен тарткан тариф зоналары — биринчи
            if _in_gj(lat, lon, z["gj"]) and in_area(lat, lon):
                return z["city"]
        units = _area["units"]
        for u in sorted(units, key=_unit_size):          # кичине (шаар) биринчи — райондун ичиндеги шаар
            if _in_gj(lat, lon, u["gj"]):
                return u["city"]
        for u in sorted(units, key=_unit_size):          # тешиктин ичи, бирок шаар тандалбаса — район
            if any(_in_ring(lat, lon, r) for r in _rings(u["gj"])):
                return u["city"]
        return AREA_CITY if in_area(lat, lon) else None
    best, best_d = None, CITY_RADIUS_KM
    for name, (clat, clon) in CITIES.items():
        d = haversine_km(lat, lon, clat, clon)
        if d < best_d:
            best, best_d = name, d
    return best


def get_tariff(city):
    row = query("SELECT * FROM tariffs WHERE city=?", (city or "",), "one")
    return row or dict(CITY_TARIFFS.get(city) or DEFAULT_TARIFF, city=city)


def set_tariff(city, base, per_km, per_min, min_price, inc_km=0, inc_min=0):
    query("DELETE FROM tariffs WHERE city=?", (city,))
    query("INSERT INTO tariffs (city, base, per_km, per_min, min_price, inc_km, inc_min) VALUES (?, ?, ?, ?, ?, ?, ?)",
          (city, base, per_km, per_min, min_price, inc_km or 0, inc_min or 0))


# ==================== Жергиликтүү коэффициент (алты бурчтуктар) ====================
HEX = 0.0034                     # уюлдун «радиусу» градус менен (~380 м)
SURGE_LOCAL = os.environ.get("SURGE_LOCAL", "1") != "0"
SURGE_MAX = 1.5


def _hex_xy(lat, lon):
    return lon * math.cos(math.radians(41.0)), lat           # жергиликтүү тегиз проекция


def hex_of(lat, lon):
    """Кадимки «жалпак үстү» алты бурчтук тор: (q, r)."""
    x, y = _hex_xy(lat, lon)
    q = (2.0 / 3 * x) / HEX
    r = (-1.0 / 3 * x + math.sqrt(3) / 3 * y) / HEX
    # куб координаталар менен тегеректөө
    cx, cz = q, r
    cy = -cx - cz
    rx, ry, rz = round(cx), round(cy), round(cz)
    dx, dy, dz = abs(rx - cx), abs(ry - cy), abs(rz - cz)
    if dx > dy and dx > dz:
        rx = -ry - rz
    elif dy <= dz:
        rz = -rx - ry
    return int(rx), int(rz)


def hex_center(q, r):
    x = HEX * 3.0 / 2 * q
    y = HEX * math.sqrt(3) * (r + q / 2.0)
    return y, x / math.cos(math.radians(41.0))


def surge_cells(minutes=30):
    """Ар бир уюл: акыркы 30 мүн заказдар (талап) − бош айдоочулар (сунуш) → коэффициент ×1.0…×1.5."""
    t0 = now() - minutes * 60
    rows = query("SELECT p_lat, p_lon, status, cancel_by FROM rides WHERE created_at>? AND p_lat IS NOT NULL",
                 (t0,), "all")
    dem, sup = {}, {}
    for x in rows:
        w = 2 if x["status"] == "searching" or (x["status"] == "cancelled" and x["cancel_by"] == "system") else 1
        k = hex_of(x["p_lat"], x["p_lon"])
        dem[k] = dem.get(k, 0) + w
    for d in online_drivers():
        if not d.get("busy_ride") and d.get("lat") is not None:
            k = hex_of(d["lat"], d["lon"])
            sup[k] = sup.get(k, 0) + 1
    out = {}
    for k, n in dem.items():
        kk = round(min(SURGE_MAX, 1 + 0.1 * max(0, n - sup.get(k, 0))), 1)
        out[k] = {"k": kk, "n": n}
    return out


def cell_k(lat, lon):
    if not SURGE_LOCAL or lat is None:
        return 1.0
    c = surge_cells().get(hex_of(lat, lon))
    return c["k"] if c else 1.0


def surge_k(city):
    """Заказ көп, айдоочу аз болсо баа 1.5 эсеге чейин көтөрүлөт."""
    waiting = query("SELECT COUNT(*) AS n FROM rides WHERE status='searching' AND city=?",
                    (city or "",), "one")["n"]
    drivers = len(online_drivers(city)) or 1
    ratio = (waiting + 1) / drivers
    return 1.0 if ratio <= 1 else round(min(1.5, 1 + 0.25 * (ratio - 1)), 2)


def road_km(lat1, lon1, lat2, lon2):
    """Тез баалоо (маршрутсуз): түз сызык × коэффициент. ETA жана радиус үчүн."""
    return haversine_km(lat1, lon1, lat2, lon2) * ROAD_FACTOR


_ROUTES = {}
_ROUTES_LOCK = threading.Lock()


def route(lat1, lon1, lat2, lon2):
    """
    Жол боюнча маршрут (OSRM): {"km", "min", "coords": [[lat, lon], ...], "real": bool}.
    OSRM жооп бербесе — түз сызык (real=False), сервис токтобойт.
    """
    key = tuple(round(x, 4) for x in (lat1, lon1, lat2, lon2))
    with _ROUTES_LOCK:
        hit = _ROUTES.get(key)
    if hit:
        return hit
    out = None
    if OSRM_URL:
        import urllib.request
        url = "%s/route/v1/driving/%.6f,%.6f;%.6f,%.6f?overview=full&geometries=geojson" % (
            OSRM_URL, lon1, lat1, lon2, lat2)
        try:
            with urllib.request.urlopen(url, timeout=4) as r:
                j = json.loads(r.read().decode())
            rt = j["routes"][0]
            pts = [[c[1], c[0]] for c in rt["geometry"]["coordinates"]]
            step = max(1, len(pts) // 400)              # картага 400 чекит жетиштүү
            pts = pts[::step] + ([pts[-1]] if (len(pts) - 1) % step else [])
            out = {"km": round(rt["distance"] / 1000.0, 2),
                   "min": round(rt["duration"] / 60.0 * TRAFFIC_FACTOR, 1),
                   "coords": pts, "real": True}
        except Exception as e:
            print("  OSRM:", e, flush=True)
    if not out:
        km = road_km(lat1, lon1, lat2, lon2)
        out = {"km": round(km, 2), "min": round(km / AVG_SPEED_KMH * 60, 1),
               "coords": [[lat1, lon1], [lat2, lon2]], "real": False}
    with _ROUTES_LOCK:
        if len(_ROUTES) > 2000:
            _ROUTES.clear()
        if out["real"]:
            _ROUTES[key] = out
    return out


# ==================== Пик сааттары (пробка) ====================
# Админ коёт: мис. 07:30–09:30, 17:00–19:30 → ошол сааттарда сапардын убактысы ×k эсептелет.
def peak_config():
    s = get_setting("peak") or {}
    return {"ranges": s.get("ranges") or [], "k": float(s.get("k") or 1.3)}


def _hm_ok(x):
    return isinstance(x, str) and len(x) == 5 and x[2] == ":" and x[:2].isdigit() and x[3:].isdigit() \
        and int(x[:2]) < 24 and int(x[3:]) < 60


def set_peak(ranges, k):
    try:
        k = float(k)
    except (TypeError, ValueError):
        return False
    rs = [[a, b] for a, b in (ranges or []) if _hm_ok(a) and _hm_ok(b) and a != b]
    if len(rs) != len(ranges or []) or len(rs) > 6 or not 1.0 <= k <= 3.0:
        return False
    set_setting("peak", {"ranges": rs, "k": k})
    return True


def peak_k(at=None):
    cfg = peak_config()
    lt = time.gmtime((at if at is not None else now()) + TZ)
    m = lt.tm_hour * 60 + lt.tm_min
    for a, b in cfg["ranges"]:
        x, y = int(a[:2]) * 60 + int(a[3:]), int(b[:2]) * 60 + int(b[3:])
        if (x <= m < y) if x < y else (m >= x or m < y):        # түн ортосунан өтсө да
            return cfg["k"]
    return 1.0


# ==================== Автоматтык баа жана пробка ====================
# 1) Пробка: бүткөн сапарлардын чыныгы убактысы / маршруттун убактысы → ар бир саат үчүн коэффициент.
# 2) Баа: жума сайын — жүргүнчүлөр бааны көрүп заказ бербей кетсе арзандатат,
#    айдоочулар заказдан баш тартса кымбаттатат (±3%, админ койгон чекте).
AUTO_DEF = {"on": True, "kmin": 0.85, "kmax": 1.15, "step": 0.03}
TRAFFIC_MIN_N = 8          # бир саатка ушунча сапар болгондо гана ишенебиз
AUTO_MIN_QUOTES, AUTO_MIN_OFFERS = 30, 20


def auto_cfg():
    return dict(AUTO_DEF, **(get_setting("autoprice") or {}))


def set_auto_cfg(on, kmin, kmax):
    try:
        kmin, kmax = float(kmin), float(kmax)
    except (TypeError, ValueError):
        return False
    if not (0.5 <= kmin <= 1.0 <= kmax <= 1.5):
        return False
    set_setting("autoprice", {"on": bool(on), "kmin": kmin, "kmax": kmax})
    return True


def auto_k(city):
    cfg = auto_cfg()
    if not cfg["on"] or not city:
        return 1.0
    v = float((get_setting("auto_k") or {}).get(city, 1.0))
    return max(cfg["kmin"], min(cfg["kmax"], v))


def traffic_k(city, at=None):
    if not auto_cfg()["on"] or not city:
        return None
    h = time.gmtime((at if at is not None else now()) + TZ).tm_hour
    return ((get_setting("traffic_model") or {}).get(city) or {}).get(str(h))


def log_quote(uid, city, price):
    """Бааны көргөн жүргүнчү (30 мүнөттө бир жолу эсептелет)."""
    if not uid or not city or not price:
        return
    r = query("SELECT id FROM quote_log WHERE uid=? AND at>? AND ordered=0 ORDER BY id DESC LIMIT 1",
              (uid, now() - 1800), "one")
    if r:
        query("UPDATE quote_log SET city=?, price=?, at=? WHERE id=?", (city, price, now(), r["id"]))
    else:
        query("INSERT INTO quote_log (uid, city, price, at) VALUES (?, ?, ?, ?)", (uid, city, price, now()))


def mark_quote_ordered(uid):
    r = query("SELECT id FROM quote_log WHERE uid=? AND at>? ORDER BY id DESC LIMIT 1", (uid, now() - 1800), "one")
    if r:
        query("UPDATE quote_log SET ordered=1 WHERE id=?", (r["id"],))


def log_offer(r, driver, result):
    if r:
        query("INSERT INTO offer_log (ride_id, driver, city, result, at) VALUES (?, ?, ?, ?, ?)",
              (r["id"], driver, r.get("city"), result, now()))


def build_traffic_model(days=30):
    rows = query("SELECT city, est_min, started_at, completed_at FROM rides WHERE status='completed' AND est_min>0 "
                 "AND started_at IS NOT NULL AND completed_at>?", (now() - days * 86400,), "all")
    groups = {}
    for r in rows:
        real = (r["completed_at"] - r["started_at"]) / 60.0
        if real <= 0 or r["est_min"] < 2:
            continue
        h = time.gmtime(r["started_at"] + TZ).tm_hour
        groups.setdefault(r["city"], {}).setdefault(str(h), []).append(real / r["est_min"])
    model = {}
    for city, hs in groups.items():
        for h, xs in hs.items():
            if len(xs) >= TRAFFIC_MIN_N:
                xs.sort()
                med = xs[len(xs) // 2]
                if med > 1.05:
                    model.setdefault(city, {})[h] = round(min(1.8, med), 2)
    set_setting("traffic_model", model)
    return model


def auto_metrics(city, days=7):
    since = now() - days * 86400
    q = query("SELECT COUNT(*) AS n, COALESCE(SUM(ordered),0) AS o FROM quote_log WHERE city=? AND at>?",
              (city, since), "one")
    o = query("SELECT result, COUNT(*) AS n FROM offer_log WHERE city=? AND at>? GROUP BY result", (city, since), "all")
    off = {x["result"]: int(x["n"]) for x in o}
    acc, miss = off.get("accept", 0), off.get("miss", 0)
    nq = int(q["n"] or 0)
    return {"quotes": nq, "ordered": int(q["o"] or 0), "conv": round(int(q["o"] or 0) / nq, 2) if nq else None,
            "offers": acc + miss, "miss": round(miss / (acc + miss), 2) if acc + miss else None}


def auto_tune(force=False):
    """Дүйшөмбү 04:00дөн кийин жумасына бир жолу. Кайтарат: [(шаар, эски, жаңы, себеп, метрика)]."""
    cfg = auto_cfg()
    lt = time.gmtime(now() + TZ)
    week = time.strftime("%Y-%W", lt)
    if not force:
        if not cfg["on"] or lt.tm_wday != 0 or lt.tm_hour < 4 or get_setting("auto_week") == week:
            return []
        set_setting("auto_week", week)
    ks = dict(get_setting("auto_k") or {})
    out = []
    for city in [r["city"] for r in query("SELECT DISTINCT city FROM quote_log WHERE at>? AND city IS NOT NULL",
                                          (now() - 7 * 86400,), "all")]:
        m = auto_metrics(city)
        old = float(ks.get(city, 1.0))
        new, why = old, "өзгөргөн жок"
        if m["quotes"] < AUTO_MIN_QUOTES or m["offers"] < AUTO_MIN_OFFERS:
            why = "маалымат аз"
        elif m["conv"] < 0.35 and m["miss"] < 0.25:
            new, why = old - cfg["step"], "жүргүнчүлөр көп кетип калды — арзандатылды"
        elif m["miss"] > 0.40 and m["conv"] > 0.50:
            new, why = old + cfg["step"], "айдоочулар көп баш тартты — кымбаттатылды"
        new = round(max(cfg["kmin"], min(cfg["kmax"], new)), 2)
        ks[city] = new
        out.append({"city": city, "old": old, "new": new, "why": why, "m": m})
    set_setting("auto_k", ks)
    hist = (get_setting("auto_hist") or [])[-19:] + [{"at": now(), "rows": out}]
    set_setting("auto_hist", hist)
    return out


def auto_daily():
    """Күнүнө бир жолу 04:00дө — пробка моделин жаңылоо."""
    lt = time.gmtime(now() + TZ)
    day = time.strftime("%Y-%m-%d", lt)
    if lt.tm_hour < 4 or get_setting("traffic_day") == day:
        return False
    set_setting("traffic_day", day)
    build_traffic_model()
    return True


# ==================== Алыс подача ====================
# Жакынкы бош айдоочу free_km'ден алыс болсо, ашкан ар бир км үчүн per_km сом кошулат (max чейин).
# Баа заказ берилгенде белгиленет — кийин башка айдоочу барса да өзгөрбөйт.
FAR_DEF = {"on": True, "free_km": 1.0, "per_km": 10, "max": 80}
ROAD_K = 1.3               # түз сызык → жол аралыгы


def far_cfg():
    return dict(FAR_DEF, **(get_setting("far_pickup") or {}))


def set_far_cfg(on, free_km, per_km, mx):
    try:
        free_km, per_km, mx = float(free_km), float(per_km), float(mx)
    except (TypeError, ValueError):
        return False
    if not (0.5 <= free_km <= 20 and 0 <= per_km <= 100 and 0 <= mx <= 500):
        return False
    set_setting("far_pickup", {"on": bool(on), "free_km": free_km, "per_km": per_km, "max": mx})
    return True


def nearest_km(lat, lon):
    ds = online_drivers()
    if not ds:
        return None
    return min(haversine_km(lat, lon, d["lat"], d["lon"]) for d in ds) * ROAD_K


def far_fee(lat, lon):
    """(акы, жакынкы айдоочуга чейинки км). Айдоочу жок болсо — (0, None)."""
    cfg = far_cfg()
    km = nearest_km(lat, lon)
    if not cfg["on"] or km is None or km <= cfg["free_km"]:
        return 0, km
    fee = min(cfg["max"], (km - cfg["free_km"]) * cfg["per_km"])
    return int(math.floor(fee / 10.0 + 0.5) * 10), km


def price_of(t, km, minutes, k=1.0):
    """Баа = max(минимум, отуруу + (км − кирген км)×a + (мүн − кирген мүн)×b) × k, 10 сомго тегеректелет.
    «Кирген» км/мүн — Яндекстегидей отуруу баасына кошулуп кеткен аралык (демейки 0)."""
    km2 = max(0.0, km - float(t.get("inc_km") or 0))
    mn2 = max(0.0, minutes - float(t.get("inc_min") or 0))
    raw = (t["base"] + t["per_km"] * km2 + t["per_min"] * mn2) * k
    return int(max(t["min_price"] * k, math.floor(raw / 10.0 + 0.5) * 10))


# ==================== Туруктуу баалар (айылдар) ====================
# Админ «А → Б = N сом» деп коёт. Кайдан (А тегерегинде) кайда (Б тегерегинде) барса — баа ушул,
# талап коэффициенти тийбейт. Эки тарапка тең иштейт. Класс коэффициенти (Комфорт ×1.3) көбөйтүлөт.
FIXED_R_KM = 2.0


def fixed_routes():
    return get_setting("fixed_routes") or []


def set_fixed_routes(items):
    out = []
    for i, x in enumerate(items or []):
        try:
            a, b = x["a"], x["b"]
            r = {"id": int(x.get("id") or (i + 1)),
                 "a": {"name": str(a["name"])[:40], "lat": float(a["lat"]), "lon": float(a["lon"])},
                 "b": {"name": str(b["name"])[:40], "lat": float(b["lat"]), "lon": float(b["lon"])},
                 "price": int(float(x["price"])), "r": float(x.get("r") or FIXED_R_KM)}
        except (KeyError, TypeError, ValueError):
            return False
        if not (10 <= r["price"] <= 20000 and 0.3 <= r["r"] <= 10):
            return False
        out.append(r)
    if len(out) > 100:
        return False
    set_setting("fixed_routes", out)
    return True


def fixed_match(p_lat, p_lon, d_lat, d_lon):
    near = lambda pt, lat, lon, r: haversine_km(pt["lat"], pt["lon"], lat, lon) <= r
    for x in fixed_routes():
        for a, b in ((x["a"], x["b"]), (x["b"], x["a"])):
            if near(a, p_lat, p_lon, x["r"]) and near(b, d_lat, d_lon, x["r"]):
                return dict(x, label="%s → %s" % (a["name"], b["name"]))
    return None


MAX_STOPS = 3


def route_via(p_lat, p_lon, stops, d_lat, d_lon):
    """А → токтоочу жерлер → Б: бөлүктөрдүн суммасы."""
    pts = [(p_lat, p_lon)] + [tuple(x) for x in stops] + [(d_lat, d_lon)]
    km = mn = 0.0
    coords, real = [], True
    for a, b in zip(pts, pts[1:]):
        r = route(a[0], a[1], b[0], b[1])
        km += r["km"]; mn += r["min"]; real = real and r.get("real", False)
        coords += (r.get("coords") or [])[1 if coords else 0:]
    return {"km": km, "min": mn, "coords": coords, "real": real}


def stop_fee():
    return int((get_setting("finance") or {}).get("stop_fee", 0) or 0)


def quote(p_lat, p_lon, d_lat=None, d_lon=None, cls="econom", stops=None):
    """Маршрут → баа (price_of). Баа заказ берилгенде белгиленет, жолдо өзгөрбөйт.
    prices — ар бир класстын баасы (класстын коэффициенти × тариф)."""
    city = city_of(p_lat, p_lon)
    t = get_tariff(city)
    k = max(surge_k(city), cell_k(p_lat, p_lon))
    cfg = class_config()
    if cls not in cfg or not cfg[cls]["on"]:
        cls = next(c for c in cfg if cfg[c]["on"])
    base = {"city": city, "dist_km": None, "price": None, "surge": k, "tariff": t, "cls": cls,
            "prices": {c: None for c in cfg if cfg[c]["on"]}}
    if d_lat is not None and city and not in_area(d_lat, d_lon):
        # шаар аралык каттамдар — бизде жок (аларды башка айдоочулар иштейт)
        return dict(base, dest_out=True)
    if d_lat is None:
        return base
    stops = [x for x in (stops or []) if x and in_area(x[0], x[1])][:MAX_STOPS]
    if stops:
        base["stops"] = len(stops)
    rt = route_via(p_lat, p_lon, stops, d_lat, d_lon) if stops else route(p_lat, p_lon, d_lat, d_lon)
    pk = traffic_k(city) or peak_k()                       # үйрөнгөн пробка, болбосо кол менен коюлган пик
    km, minutes = rt["km"], rt["min"] * pk                 # пик саатта жол узагыраак
    if pk > 1.05:
        base["peak"] = round(pk, 2)
    ak = auto_k(city)
    fx = None if stops else fixed_match(p_lat, p_lon, d_lat, d_lon)
    if fx:
        prices = {c: int(round(fx["price"] * cfg[c]["k"] / 10.0) * 10) for c in cfg if cfg[c]["on"]}
        return dict(base, surge=1.0, dist_km=round(km, 1), minutes=round(minutes), price=prices[cls],
                    prices=prices, route=rt, fixed=fx["label"])
    ff, fkm = far_fee(p_lat, p_lon)
    sf = stop_fee() * len(stops)
    prices = {c: price_of(t, km, minutes, k * cfg[c]["k"] * ak) + ff + sf for c in cfg if cfg[c]["on"]}
    if ff:
        base["far_fee"], base["far_km"] = ff, round(fkm, 1)
    return dict(base, dist_km=round(km, 1), minutes=round(minutes), price=prices[cls],
                prices=prices, route=rt, auto=ak)


# ==================== Класстар ====================
# Коэффициент тарифке көбөйтүлөт. Админ «Тарифтер» бөлүмүнөн өзгөртөт.
CLASSES = {
    "econom": {"name": "Эконом", "k": 1.0, "on": True},
    "comfort": {"name": "Комфорт", "k": 1.3, "on": False},    # айдоочулары чыкканда күйгүзүлөт
    "minivan": {"name": "Минивэн", "k": 1.5, "on": False},
    "delivery": {"name": "Жеткирүү", "k": 1.0, "on": True},
}
DEFAULT_DRIVER_CLASSES = ("econom", "delivery")


def class_config():
    saved = get_setting("classes") or {}
    out = {}
    for c, d in CLASSES.items():
        x = dict(d)
        x.update({k: v for k, v in (saved.get(c) or {}).items() if k in ("k", "on")})
        out[c] = x
    if not any(x["on"] for x in out.values()):
        out["econom"]["on"] = True             # баары өчсө — заказ бербей калбасын
    return out


# ==================== Жеткирүү: буюмдун өлчөмү ====================
DEL_SIZES = [   # id, аты, мисал, чек, кошумча баа (сом) — админ «Тарифтер» бөлүмүнөн өзгөртөт
    # fee — туруктуу кошумча (сом), pct — сапардын баасынан пайыз; экөө тең болсо — кошулат
    {"id": "s", "ic": "📄", "name": "Кичине", "ex": "документ, ачкыч, телефон", "lim": "2 кгга чейин", "fee": 0, "pct": 0, "on": True},
    {"id": "m", "ic": "📦", "name": "Орто", "ex": "пакет, торт, кутуча", "lim": "10 кгга чейин", "fee": 30, "pct": 0, "on": True},
    {"id": "l", "ic": "🧳", "name": "Чоң", "ex": "чемодан, мешок", "lim": "25 кгга чейин, багажникке", "fee": 70, "pct": 0, "on": True},
    {"id": "xl", "ic": "🛋", "name": "Өтө чоң", "ex": "бир нече мешок, жабдык", "lim": "50 кгга чейин, арткы отургуч да", "fee": 0, "pct": 40, "on": True},
]


def del_size_fee(sz, base):
    """Өлчөмдүн кошумчасы, сом: туруктуу + сапардын баасынан пайыз (ондукка тегеректелет)."""
    if not sz:
        return 0
    return int(sz.get("fee") or 0) + int(round((base or 0) * float(sz.get("pct") or 0) / 100.0 / 10.0) * 10)


def del_sizes(all_=False):
    saved = get_setting("del_sizes") or {}
    out = []
    for x in DEL_SIZES:
        sv = saved.get(x["id"]) or {}
        y = dict(x); y.update({k: v for k, v in sv.items() if k in ("fee", "pct", "on", "lim")})
        if "fee" in sv and "pct" not in sv:      # эски сактоо (пайыз жок кезде) — пайыз кошулбасын
            y["pct"] = 0
        y["fee"], y["pct"] = int(y.get("fee") or 0), float(y.get("pct") or 0)
        if all_ or y["on"]:
            out.append(y)
    return out


def del_size(sid):
    return next((x for x in del_sizes() if x["id"] == sid), None)


def set_del_sizes(rows):
    clean = {}
    for x in DEL_SIZES:
        r = (rows or {}).get(x["id"]) or {}
        try:
            fee, pct = int(r.get("fee", x["fee"])), float(r.get("pct", x["pct"]) or 0)
        except (TypeError, ValueError):
            return False
        if not (0 <= fee <= 5000 and 0 <= pct <= 300):
            return False
        clean[x["id"]] = {"fee": fee, "pct": pct, "on": bool(r.get("on", True)) or x["id"] == "s",
                          "lim": (str(r.get("lim") or x["lim"]))[:40]}
    set_setting("del_sizes", clean)
    return True


def set_class_config(rows):
    clean = {}
    for c, x in (rows or {}).items():
        if c not in CLASSES:
            return False
        try:
            k = float(x.get("k", CLASSES[c]["k"]))
        except (TypeError, ValueError):
            return False
        if not 0.5 <= k <= 5:
            return False
        clean[c] = {"k": k, "on": bool(x.get("on", True))}
    if not any(x["on"] for x in clean.values()) and len(clean) == len(CLASSES):
        return False                           # жок дегенде бир класс күйүк болушу керек
    set_setting("classes", clean)
    return True


def driver_classes(d):
    raw = (d or {}).get("classes")
    return set(raw.split(",")) if raw else set(DEFAULT_DRIVER_CLASSES)


DRIVER_OPTS = ("econom", "delivery", "stops", "comfort", "minivan")   # айдоочу Кабинеттен күйгүзүп/өчүрө алат


def driver_off(d):
    raw = (d or {}).get("cls_off")
    return set(x for x in raw.split(",") if x) if raw else set()


def can_take(d, cls, ride=None):
    """Комфорт / минивэн айдоочусу эконом заказды да ала алат.
    Айдоочу өзү өчүргөн түрлөр (мис. Жеткирүү, «Бир нече дарек») ага сунушталбайт."""
    have, off = driver_classes(d), driver_off(d)
    cls = cls or "econom"
    if cls in off:
        return False
    if ride is not None and "stops" in off and ride_stops(ride):
        return False
    return cls in have or (cls == "econom" and bool(have & {"comfort", "minivan"}))


# ==================== Акылуу күтүү ====================

def wait_config():
    w = get_setting("wait") or {}
    return {"free_min": float(w.get("free_min", 3)), "per_min": float(w.get("per_min", 3)),
            "stop_free_min": float(w.get("stop_free_min", 2))}       # ар бир токтоочу жерде акысыз мүнөт


def set_wait_config(free_min, per_min, stop_free_min=None):
    if free_min is None or per_min is None or not (0 <= free_min <= 30 and 0 <= per_min <= 100):
        return False
    sf = wait_config()["stop_free_min"] if stop_free_min is None else stop_free_min
    if not 0 <= sf <= 30:
        return False
    set_setting("wait", {"free_min": free_min, "per_min": per_min, "stop_free_min": sf})
    return True


def stop_wait_fee(arrived_at, at=None):
    """Токтоочу жерде: акысыз мүнөттөрдөн кийин ар бир башталган мүнөт акылуу."""
    w = wait_config()
    over = (at or now()) - arrived_at - w["stop_free_min"] * 60
    return int(math.ceil(over / 60.0) * w["per_min"]) if over > 0 else 0


def activity_km():
    """Активдүүлүк 0 болгон айдоочу ушунча км «алысыраак» эсептелет (100 → 0)."""
    try:
        return float(get_setting("activity_km") if get_setting("activity_km") is not None else 0.8)
    except (TypeError, ValueError):
        return 0.8


def set_activity_km(v):
    if v is None or not (0 <= v <= 5):
        return False
    set_setting("activity_km", v)
    return True


def wait_fee_for(r, at=None):
    """Айдоочу келгенден кийин акысыз мүнөттөр, андан ары ар бир баштал мүнөт акылуу."""
    if not r.get("arrived_at"):
        return 0
    w = wait_config()
    over = (at or now()) - r["arrived_at"] - w["free_min"] * 60
    return int(math.ceil(over / 60.0) * w["per_min"]) if over > 0 else 0


# ==================== Сапар ====================
# searching → accepted → arrived → in_trip → completed
#                                            ↘ cancelled (каалаган кадамда)

def create_ride(passenger, q, p_lat, p_lon, d_lat=None, d_lon=None, note=None, source="web",
                promo=None, discount=0, scheduled_at=None, other_name=None, other_phone=None,
                p_addr=None, d_addr=None, stops=None, del_size=None):
    status = "scheduled" if scheduled_at else "searching"
    rid = query("INSERT INTO rides (passenger, city, p_lat, p_lon, d_lat, d_lon, dist_km, "
                "price, surge, status, created_at, note, source, promo, discount, scheduled_at, "
                "cls, other_name, other_phone, p_addr, d_addr) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (passenger, q["city"], p_lat, p_lon, d_lat, d_lon, q["dist_km"],
                 q["price"], q["surge"], status, now(), note, source, promo,
                 discount or 0, scheduled_at, q.get("cls") or "econom", other_name, other_phone,
                 p_addr, d_addr), "id")
    est = (q.get("route") or {}).get("min")
    if est:
        query("UPDATE rides SET est_min=? WHERE id=?", (est, rid))
    if stops:
        query("UPDATE rides SET stops=?, stop_i=0 WHERE id=?", (json.dumps(stops, ensure_ascii=False), rid))
    if del_size:
        query("UPDATE rides SET del_size=? WHERE id=?", (del_size, rid))
    log_event(rid, status, passenger)
    return rid


def ride_stops(r):
    try:
        return json.loads(r.get("stops") or "[]") if r else []
    except (TypeError, ValueError):
        return []


def stop_done(rid, uid):
    """Токтоочу жер, эки кадам: 1) «✓ Келдим» — күтүү башталат; 2) «▶ Жолду улантуу» — күтүү акысы
    (акысыз мүнөттөрдөн ашса) баага кошулуп, кийинки чекитке өтөт."""
    r = get_ride(rid)
    if not r or r["driver"] != uid or r["status"] != "in_trip":
        return None
    n, i = len(ride_stops(r)), int(r.get("stop_i") or 0)
    if i >= n:
        return i
    if not r.get("stop_at"):
        query("UPDATE rides SET stop_at=? WHERE id=?", (now(), rid))
        log_event(rid, "stop_%d_in" % (i + 1), uid)
        return i
    fee = stop_wait_fee(r["stop_at"])
    query("UPDATE rides SET stop_i=?, stop_at=NULL, stop_wait=COALESCE(stop_wait,0)+?, wait_fee=COALESCE(wait_fee,0)+?, "
          "price=CASE WHEN price IS NULL THEN NULL ELSE price+? END WHERE id=?", (i + 1, fee, fee, fee, rid))
    log_event(rid, "stop_%d" % (i + 1), uid)
    return i + 1


def get_ride(rid):
    return query("SELECT * FROM rides WHERE id=?", (rid,), "one")


def active_ride_of(uid):
    return query("SELECT * FROM rides WHERE (passenger=? OR driver=?) AND status IN "
                 "('scheduled','searching','accepted','arrived','in_trip') ORDER BY id DESC LIMIT 1",
                 (uid, uid), "one")


# Алдын ала заказ: убактысынан SCHEDULE_LEAD мүнөт мурун издөө башталат.
SCHEDULE_LEAD = 10 * 60
SCHEDULE_MIN, SCHEDULE_MAX = 20 * 60, 3 * 86400


def activate_scheduled():
    """Убактысы жеткен алдын ала заказдарды издөөгө чыгарат. Ошол заказдарды кайтарат."""
    out = []
    for r in query("SELECT * FROM rides WHERE status='scheduled' AND scheduled_at<=?",
                   (now() + SCHEDULE_LEAD,), "all"):
        n = query("UPDATE rides SET status='searching', created_at=? WHERE id=? AND status='scheduled'",
                  (now(), r["id"]), "count")
        if n:
            log_event(r["id"], "searching", "system")
            out.append(r)
    return out


def lost_orders(days=7):
    """Айдоочу табылбай калган заказдар — кайсы жерде айдоочу жетишпейт."""
    return query("SELECT id, p_lat, p_lon, created_at FROM rides WHERE status='cancelled' "
                 "AND cancel_by='system' AND created_at>=? ORDER BY id DESC LIMIT 500",
                 (now() - days * 86400,), "all")


def log_event(rid, status, actor):
    query("INSERT INTO ride_events (ride_id, status, actor, at) VALUES (?, ?, ?, ?)",
          (rid, status, actor, now()))


def offer(rid, driver):
    query("UPDATE rides SET offered_to=?, offered_at=?, offer_seen=NULL WHERE id=? AND status='searching'",
          (driver, now(), rid))


def offer_deadline(r):
    """Сунуштун бүтүү убактысы: айдоочу көргөн болсо — көргөндөн OFFER_SEC; көрө элек болсо — OFFER_SEC + OFFER_GRACE."""
    seen = r.get("offer_seen")
    if seen:
        return seen + OFFER_SEC
    return (r.get("offered_at") or now()) + OFFER_SEC + OFFER_GRACE


def offer_seen(rid, driver):
    """Айдоочунун экранына сунуш чыкты (сайт ачык) — 15 секунд ушул учурдан саналат."""
    query("UPDATE rides SET offer_seen=? WHERE id=? AND offered_to=? AND offer_seen IS NULL AND status='searching'",
          (now(), rid, driver))


def mark_tried(rid, driver):
    r = get_ride(rid)
    tried = json.loads(r["tried"] or "[]")
    if driver not in tried:
        tried.append(driver)
    n = query("UPDATE rides SET tried=?, offered_to=NULL, offered_at=NULL, offer_seen=NULL WHERE id=? "
              "AND offered_to=?", (json.dumps(tried), rid, driver), "count")
    if n:
        add_activity(driver, ACT_SKIP)             # сунуштан баш тартты / жооп бербеди
        log_offer(r, driver, "miss")


def accept(rid, driver):
    """
    Атомдук: эки айдоочу бир заказды ала албайт.
    UPDATE ... WHERE status='searching' AND offered_to=? — бир гана жолу өтөт.
    """
    n = query("UPDATE rides SET driver=?, status='accepted', accepted_at=?, offered_to=NULL "
              "WHERE id=? AND status='searching' AND offered_to=?",
              (driver, now(), rid, driver), "count")
    if not n:
        return False
    log_offer(get_ride(rid), driver, "accept")
    d = get_driver(driver)
    try:
        rr = get_ride(rid)
        query("UPDATE rides SET accept_km=? WHERE id=?", (haversine_km(d["lat"], d["lon"], rr["p_lat"], rr["p_lon"]) * ROAD_K, rid))
    except Exception:
        pass
    if d.get("busy_ride") and d["busy_ride"] != rid:
        set_driver(driver, next_ride=rid)        # азыркы сапарды бүтүрүп барат
    else:
        set_driver(driver, busy_ride=rid)
    log_event(rid, "accepted", driver)
    add_activity(driver, ACT_ACCEPT)
    return True


_NEXT = {"accepted": ("arrived", "arrived_at"),
         "arrived": ("in_trip", "started_at"),
         "in_trip": ("completed", "completed_at")}


def advance(rid, driver):
    """Айдоочунун кийинки кадамы. Жаңы абалды кайтарат же None."""
    r = get_ride(rid)
    if not r or r["driver"] != driver or r["status"] not in _NEXT:
        return None
    if (get_driver(driver) or {}).get("busy_ride") != rid:
        return None                              # кийинки заказ — азыркы бүтө элек
    new, col = _NEXT[r["status"]]
    if new == "in_trip":
        fee = wait_fee_for(r)
        if fee:
            query("UPDATE rides SET wait_fee=?, price=CASE WHEN price IS NULL THEN NULL "
                  "ELSE price+? END WHERE id=?", (fee, fee, rid))
    n = query("UPDATE rides SET status=?, %s=? WHERE id=? AND status=?" % col,
              (new, now(), rid, r["status"]), "count")
    if not n:
        return None
    log_event(rid, new, driver)
    if new == "completed":
        _finish(rid, driver)
    return new


# ==================== Активдүүлүк ====================
ACT_ACCEPT, ACT_DONE, ACT_SKIP, ACT_CANCEL = 1, 1, -3, -10


def add_activity(uid, delta):
    query("UPDATE drivers SET activity=MAX(0, MIN(100, COALESCE(activity,100)+?)) WHERE uid=?" if not IS_PG else
          "UPDATE drivers SET activity=GREATEST(0, LEAST(100, COALESCE(activity,100)+?)) WHERE uid=?", (delta, uid))


def _finish(rid, driver):
    add_activity(driver, ACT_DONE)
    r = get_ride(rid)
    d = get_driver(driver) or {}
    query("UPDATE drivers SET busy_ride=next_ride, next_ride=NULL, rides_done=rides_done+1 WHERE uid=?",
          (driver,))
    if d.get("home_on") and r["d_lat"] is not None and d.get("home_lat") is not None and \
            haversine_km(r["d_lat"], r["d_lon"], d["home_lat"], d["home_lon"]) < 1.5:
        set_driver(driver, home_on=0)            # үйгө жетти — режим өчөт
    if r.get("discount"):
        # промокод: жүргүнчү азыраак төлөдү — айырманы платформа айдоочуга кайтарат
        add_tx(driver, r["discount"], "promo", ride_id=rid)
    pct = commission_pct()
    if pct > 0 and r["price"]:
        fee = math.floor(r["price"] * pct / 100.0 + 0.5)        # бүтүн сомго
        if fee > 0:
            add_tx(driver, -fee, "commission", ride_id=rid)
    cfg = finance_config()
    for kind, p in (("tax", cfg["tax_pct"]), ("ins", cfg["ins_pct"])):     # киреше салыгы, камсыздандыруу — балансынан
        if p > 0 and r["price"]:
            v = round(r["price"] * p / 100.0, 2)        # тыйынга чейин так (39 с × 1% = 0.39 с)
            if v > 0:
                add_tx(driver, -v, kind, ride_id=rid)


def cancel(rid, by, allowed=("scheduled", "searching", "accepted", "arrived"), reason=None):
    r = get_ride(rid)
    if not r or r["status"] not in allowed:
        return None
    n = query("UPDATE rides SET status='cancelled', cancel_by=?, cancel_reason=? WHERE id=? AND status=?",
              (by, reason, rid, r["status"]), "count")
    if not n:
        return None
    if r["driver"]:
        d = get_driver(r["driver"]) or {}
        if d.get("next_ride") == rid:
            set_driver(r["driver"], next_ride=None)
        elif d.get("busy_ride") == rid:
            set_driver(r["driver"], busy_ride=d.get("next_ride"), next_ride=None)
    log_event(rid, "cancelled", by)
    return r


# ==================== Линияда болгон убакыт ====================
_online_tick = {"at": 0}
ONLINE_STEP = 60


def online_tick():
    """dispatch'тан чакырылат: мүнөтүнө бир жолу линиядагы айдоочуларга +60 сек (Бишкек күнү боюнча)."""
    t = now()
    if t - _online_tick["at"] < ONLINE_STEP:
        return 0
    step = min(t - _online_tick["at"], 2 * ONLINE_STEP) if _online_tick["at"] else ONLINE_STEP
    _online_tick["at"] = t
    day = time.strftime("%Y-%m-%d", time.gmtime(t + TZ))
    n = 0
    for d in query("SELECT uid, live_until, loc_at FROM drivers WHERE online=1 AND status='active'", (), "all"):
        if not ((d["live_until"] or 0) > t or t - (d["loc_at"] or 0) < LOC_TTL_SEC):
            continue
        if not query("UPDATE driver_online SET sec=sec+? WHERE uid=? AND day=?", (step, d["uid"], day), "count"):
            try:
                query("INSERT INTO driver_online (uid, day, sec) VALUES (?, ?, ?)", (d["uid"], day, step))
            except Exception:
                query("UPDATE driver_online SET sec=sec+? WHERE uid=? AND day=?", (step, d["uid"], day))
        n += 1
    return n


def online_sec(uid, since):
    d0 = time.strftime("%Y-%m-%d", time.gmtime(since + TZ))
    return float(query("SELECT COALESCE(SUM(sec),0) AS s FROM driver_online WHERE uid=? AND day>=?", (uid, d0), "one")["s"])


# ==================== Жокко чыгаруу ====================
NOSHOW_SEC = 5 * 60            # жүргүнчүнү ушунча күтсө — «Келбеди» баскычы
DRV_CANCEL_DAY, DRV_BLOCK_SEC = 3, 30 * 60
P_CANCEL_WEEK = 3
P_REASONS = {"plans": "Пландарым өзгөрдү", "slow": "Айдоочу көпкө келбей жатат", "mistake": "Жаңылыш заказ бердим",
             "other": "Башка"}
D_REASONS = {"addr": "Дарек туура эмес", "broken": "Машина бузулду", "other": "Башка", "noshow": "Жүргүнчү келбеди"}


def driver_requeue(rid, driver, reason):
    """Айдоочу баш тартты → заказ кайра изделет (жүргүнчү эч нерсе баспайт)."""
    r = get_ride(rid)
    if not r or r["driver"] != driver or r["status"] not in ("accepted", "arrived"):
        return None
    tried = json.loads(r["tried"] or "[]")
    if driver not in tried:
        tried.append(driver)
    n = query("UPDATE rides SET status='searching', driver=NULL, offered_to=NULL, offered_at=NULL, accepted_at=NULL, "
              "arrived_at=NULL, accept_km=NULL, tried=?, created_at=?, requeued=COALESCE(requeued,0)+1, cancel_reason=? "
              "WHERE id=? AND driver=? AND status=?", (json.dumps(tried), now(), reason, rid, driver, r["status"]), "count")
    if not n:
        return None
    d = get_driver(driver) or {}
    if d.get("next_ride") == rid:
        set_driver(driver, next_ride=None)
    elif d.get("busy_ride") == rid:
        set_driver(driver, busy_ride=d.get("next_ride"), next_ride=None)
    log_event(rid, "requeued", driver)
    query("INSERT INTO ride_events (ride_id, status, actor, at) VALUES (?, ?, ?, ?)", (rid, "drv_cancel:" + (reason or ""), driver, now()))
    return r


def driver_cancels_today(uid):
    lt = now() + TZ
    day = lt - lt % 86400 - TZ
    return int(query("SELECT COUNT(*) AS n FROM ride_events WHERE actor=? AND status LIKE ? "
                     "AND status<>'drv_cancel:noshow' AND at>=?", (uid, "drv_cancel:" + chr(37), day), "one")["n"])


def passenger_cancels(uid, days=7):
    return int(query("SELECT COUNT(*) AS n FROM rides WHERE passenger=? AND status='cancelled' AND created_at>? "
                     "AND (cancel_by=? OR cancel_reason='noshow') AND COALESCE(accepted_at,0)>0",
                     (uid, now() - days * 86400, uid), "one")["n"])


def cancel_stats(days=7, limit=30):
    rows = query("SELECT passenger, COUNT(*) AS n FROM rides WHERE status='cancelled' AND created_at>? "
                 "AND (cancel_by=passenger OR cancel_reason='noshow') AND COALESCE(accepted_at,0)>0 "
                 "GROUP BY passenger ORDER BY n DESC LIMIT ?", (now() - days * 86400, limit), "all")
    out = []
    for r in rows:
        u = get_user(r["passenger"]) or {}
        out.append({"uid": r["passenger"], "name": u.get("name") or "", "phone": u.get("phone") or "", "n": int(r["n"])})
    rs = query("SELECT cancel_reason AS k, COUNT(*) AS n FROM rides WHERE status='cancelled' AND created_at>? "
               "AND cancel_reason IS NOT NULL GROUP BY cancel_reason", (now() - days * 86400,), "all")
    drs = query("SELECT status, COUNT(*) AS n FROM ride_events WHERE status LIKE ? AND at>? GROUP BY status",
                ("drv_cancel:" + chr(37), now() - days * 86400), "all")
    return {"passengers": out, "reasons": {r["k"]: int(r["n"]) for r in rs},
            "driver_reasons": {r["status"][11:]: int(r["n"]) for r in drs}}


GOOD_TAGS = {"care": "Камкордук", "music": "Жагымдуу музыка", "polite": "Сылык мамиле",
             "talk": "Кызыктуу маек", "clean": "Салон таза", "smooth": "Жайлуу айдоо"}
BAD_TAGS = {"rude": "Орой мамиле", "dirty": "Салон кир", "unsafe": "Кооптуу айдоо",
            "route": "Жолду билбейт", "late": "Кечикти", "smoke": "Тамеки жыты"}


def rate(rid, passenger, stars, tags=None, comment=None, car_ok=None):
    """Жүргүнчүнүн баасы (бир жолу). Кийин мактоолорду/пикирди толуктаса болот (rate_extra)."""
    r = get_ride(rid)
    if not r or r["passenger"] != passenger or r["status"] != "completed":
        return False
    if query("SELECT ride_id FROM ratings WHERE ride_id=?", (rid,), "one"):
        if tags is None and comment is None and car_ok is None:
            return False                                   # кайра баалоо — жок
        return rate_extra(rid, passenger, tags, comment, car_ok)
    tg = ",".join(t for t in (tags or []) if t in GOOD_TAGS or t in BAD_TAGS)[:200]
    query("INSERT INTO ratings (ride_id, stars, at, tags, comment, car_ok) VALUES (?, ?, ?, ?, ?, ?)",
          (rid, stars, now(), tg or None, (comment or "").strip()[:300] or None,
           None if car_ok is None else (1 if car_ok else 0)))
    d = get_driver(r["driver"])
    n = (d["rated"] or 0) + 1
    avg = ((d["rating"] or 5.0) * (n - 1) + stars) / n
    set_driver(r["driver"], rating=round(avg, 2), rated=n)
    return True


def rate_extra(rid, passenger, tags=None, comment=None, car_ok=None):
    r = get_ride(rid)
    if not r or r["passenger"] != passenger:
        return False
    f = {}
    if tags is not None:
        f["tags"] = ",".join(t for t in tags if t in GOOD_TAGS or t in BAD_TAGS)[:200] or None
    if comment is not None:
        f["comment"] = comment.strip()[:300] or None
    if car_ok is not None:
        f["car_ok"] = 1 if car_ok else 0
    if f:
        query("UPDATE ratings SET %s WHERE ride_id=?" % ", ".join(k + "=?" for k in f), tuple(f.values()) + (rid,))
    return True


def driver_praise(uid):
    """Айдоочуга: кайсы мактоолор канча жолу айтылды (ким айтканы жашыруун)."""
    rows = query("SELECT g.tags, g.car_ok FROM ratings g JOIN rides r ON r.id=g.ride_id WHERE r.driver=?", (uid,), "all")
    cnt, car = {}, [0, 0]
    for x in rows:
        for t in (x["tags"] or "").split(","):
            if t:
                cnt[t] = cnt.get(t, 0) + 1
        if x["car_ok"] is not None:
            car[0 if x["car_ok"] else 1] += 1
    good = sorted(((GOOD_TAGS[k], n) for k, n in cnt.items() if k in GOOD_TAGS), key=lambda z: -z[1])
    bad = sorted(((BAD_TAGS[k], n) for k, n in cnt.items() if k in BAD_TAGS), key=lambda z: -z[1])
    return {"good": good, "bad": bad, "car_ok": car[0], "car_bad": car[1]}


def rate_passenger(rid, driver, stars):
    r = get_ride(rid)
    if not r or r["driver"] != driver or r["status"] != "completed":
        return False
    if query("SELECT ride_id FROM passenger_ratings WHERE ride_id=?", (rid,), "one"):
        return False
    query("INSERT INTO passenger_ratings (ride_id, stars, at) VALUES (?, ?, ?)", (rid, stars, now()))
    u = get_user(r["passenger"]) or {}
    n = (u.get("p_rated") or 0) + 1
    avg = ((u.get("p_rating") or 5.0) * (n - 1) + stars) / n
    set_user(r["passenger"], p_rating=round(avg, 2), p_rated=n)
    return True


# ==================== Сакталган даректер ====================

def get_places(uid):
    u = get_user(uid) or {}
    try:
        saved = json.loads(u.get("places") or "{}")
    except ValueError:
        saved = {}
    recent, seen = [], set()
    for r in query("SELECT d_lat, d_lon, d_addr FROM rides WHERE passenger=? AND d_lat IS NOT NULL "
                   "AND d_addr IS NOT NULL AND status='completed' ORDER BY id DESC LIMIT 30", (uid,), "all"):
        k = (round(r["d_lat"], 3), round(r["d_lon"], 3))
        if k in seen:
            continue
        seen.add(k)
        recent.append({"name": r["d_addr"], "lat": r["d_lat"], "lon": r["d_lon"]})
        if len(recent) >= 4:
            break
    fav = [dict(v, kind=k) for k, v in saved.items() if k.startswith("f") and isinstance(v, dict)]
    return {"home": saved.get("home"), "work": saved.get("work"), "fav": fav, "recent": recent}


PLACE_ICONS = ("⭐", "❤️", "👵", "🛒", "🏥", "🏫", "🕌", "🏋️", "☕", "🚉")
MAX_FAV = 10


def set_place(uid, kind, lat=None, lon=None, name="", title="", icon=""):
    """home / work / f1…fN (жүргүнчүнүн өз сактаган жерлери: аты + иконкасы)."""
    if kind == "new":
        kind = None
    elif kind not in ("home", "work") and not (isinstance(kind, str) and re.fullmatch(r"f\d{1,3}", kind)):
        return False
    u = get_user(uid) or {}
    try:
        saved = json.loads(u.get("places") or "{}")
    except ValueError:
        saved = {}
    if kind is None:
        if lat is None or sum(1 for k in saved if k.startswith("f")) >= MAX_FAV:
            return False
        n = 1
        while "f%d" % n in saved:
            n += 1
        kind = "f%d" % n
    if lat is None:
        saved.pop(kind, None)
    else:
        v = {"lat": lat, "lon": lon, "name": (name or "")[:80]}
        if kind.startswith("f"):
            v["title"] = (title or "Сакталган жер")[:24]
            v["icon"] = icon if icon in PLACE_ICONS else "⭐"
        saved[kind] = v
    set_user(uid, places=json.dumps(saved, ensure_ascii=False))
    return True


# ==================== Чат ====================

MSG_MAX = 300


def add_message(rid, sender, text):
    text = (text or "").strip()[:MSG_MAX]
    if not text:
        return False
    if query("SELECT COUNT(*) AS n FROM messages WHERE ride_id=?", (rid,), "one")["n"] >= 100:
        return False
    query("INSERT INTO messages (ride_id, sender, text, at) VALUES (?, ?, ?, ?)", (rid, sender, text, now()))
    return True


def messages(rid):
    return query("SELECT id, sender, text, at FROM messages WHERE ride_id=? ORDER BY id", (rid,), "all")


# ==================== Сапарды бөлүшүү ====================

def share_token(rid):
    r = get_ride(rid)
    if not r:
        return None
    if r.get("share_tok"):
        return r["share_tok"]
    tok = secrets.token_urlsafe(10)
    query("UPDATE rides SET share_tok=? WHERE id=?", (tok, rid))
    return tok


def ride_by_share(tok):
    if not tok or len(tok) > 40:
        return None
    return query("SELECT * FROM rides WHERE share_tok=?", (tok,), "one")


# ==================== Үйгө карай ====================
HOME_USES_PER_DAY = 2


def _today_str():
    return time.strftime("%Y-%m-%d", time.gmtime(now() + 6 * 3600))


def home_uses_left(d):
    used = (d.get("home_uses") or 0) if d.get("home_day") == _today_str() else 0
    return max(0, HOME_USES_PER_DAY - used)


def set_home_mode(uid, on):
    d = get_driver(uid) or {}
    if not on:
        set_driver(uid, home_on=0)
        return True
    if d.get("home_lat") is None or home_uses_left(d) <= 0:
        return False
    used = (d.get("home_uses") or 0) if d.get("home_day") == _today_str() else 0
    set_driver(uid, home_on=1, home_day=_today_str(), home_uses=used + 1)
    return True


def toward_home(d, ride):
    """Бара турган жер айдоочунун үйүнө азыркы жеринен кеминде 1 км жакын болсо — ылайык."""
    if not d.get("home_on"):
        return True
    if ride["d_lat"] is None or d.get("home_lat") is None or d.get("lat") is None:
        return False
    now_km = haversine_km(d["lat"], d["lon"], d["home_lat"], d["home_lon"])
    after_km = haversine_km(ride["d_lat"], ride["d_lon"], d["home_lat"], d["home_lon"])
    return after_km <= now_km - 1.0


# ==================== Заказда тиркемеден чыгып кетүү ====================
AWAY_SEC = 60             # сайт ушунча убакыт ачылбаса — Telegram'га эскертүү


def driver_seen(uid):
    query("UPDATE drivers SET seen_at=? WHERE uid=?", (now(), uid))


def away_drivers():
    """Жүргүнчү күтүп жаткан (accepted/arrived) заказы бар, бирок сайты AWAY_SEC'тен
    ашык ачылбаган айдоочулар. Ар бир этапта бир гана жолу: [(driver_uid, ride)]."""
    out, t = [], now()
    for d in query("SELECT uid, busy_ride, seen_at, away_note FROM drivers WHERE busy_ride IS NOT NULL "
                   "AND seen_at IS NOT NULL AND seen_at<?", (t - AWAY_SEC,), "all"):
        r = get_ride(d["busy_ride"])
        if not r or r["status"] not in ("accepted", "arrived"):
            continue
        key = "%s:%s" % (r["id"], r["status"])
        if d["away_note"] == key:
            continue
        query("UPDATE drivers SET away_note=? WHERE uid=?", (key, d["uid"]))
        out.append((d["uid"], r))
    return out


def away_min(uid):
    d = query("SELECT busy_ride, seen_at FROM drivers WHERE uid=?", (uid,), "one")
    if not d or not d["busy_ride"] or not d["seen_at"] or now() - d["seen_at"] < AWAY_SEC:
        return 0
    return int((now() - d["seen_at"]) // 60) or 1


# ==================== Кийинки заказ (сапар бүтө электе) ====================
CHAIN_KM = 1.5            # азыркы сапардын аягынан жаңы заказга чейин


def chain_drivers():
    """Сапарда жүргөн, кийинки заказы жок, сапары бүтүүгө жакын айдоочулар:
    [(driver, ride)] — ride: азыркы сапар (бара турган жери белгилүү)."""
    out = []
    t = now()
    for d in query("SELECT * FROM drivers WHERE online=1 AND status='active' AND busy_ride IS NOT NULL "
                   "AND next_ride IS NULL", (), "all"):
        if d["lat"] is None or (d["balance"] or 0) < min_balance():
            continue
        if not ((d["live_until"] or 0) > t or t - (d["loc_at"] or 0) < LOC_TTL_SEC):
            continue
        r = get_ride(d["busy_ride"])
        if not r or r["status"] != "in_trip" or r["d_lat"] is None:
            continue
        if haversine_km(d["lat"], d["lon"], r["d_lat"], r["d_lon"]) > 2.0:
            continue                             # аягына дагы алыс
        out.append((d, r))
    return out


def searching_rides():
    return query("SELECT * FROM rides WHERE status='searching' ORDER BY id", (), "all")


# ==================== Сайт: кирүү ====================
# SMS акчалуу, ошондуктан номер Telegram бот аркылуу ырасталат:
# сайт токен берет → t.me/<бот>?start=web_<токен> → бот номерди сурайт →
# номер дал келсе, сессия ырасталат.

def phone_uid(phone):
    d = "".join(c for c in phone or "" if c.isdigit())
    if d.startswith("0") and len(d) == 10:
        d = "996" + d[1:]
    if len(d) == 9:
        d = "996" + d
    return "ph:+" + d if len(d) >= 11 else None


def web_session_new(phone, name, kind="rider", agreed=False):
    tok = secrets.token_urlsafe(18)
    query("INSERT INTO web_sessions (token, phone, name, kind, created_at, agreed) VALUES (?, ?, ?, ?, ?, ?)",
          (tok, phone, name, kind, now(), 1 if agreed else 0))
    return tok


def web_session(tok):
    if not tok:
        return None
    return query("SELECT * FROM web_sessions WHERE token=?", (tok,), "one")


def web_session_verify(tok, phone_seen=None, tg_uid=None):
    """
    Номер дал келсе, сессияны ырастайт. Аккаунт = номер ('ph:+996...').
    tg_uid — ырастаган Telegram аккаунту: ага кийин билдирүүлөр барат.
    Админ сессиясы админ болбосо ырасталбайт.
    """
    s = web_session(tok)
    if not s:
        return None
    uid = phone_uid(s["phone"])
    if not uid:
        return None
    if phone_seen is not None and phone_uid(phone_seen) != uid:
        return None
    u = ensure_user(uid, s["name"] or "")
    fields = {"phone": uid[3:]}
    if s["name"] and not u.get("name"):
        fields["name"] = s["name"]
    if tg_uid:
        fields["tg_uid"] = tg_uid
    if s.get("agreed") and not u.get("terms_at"):
        fields["terms_at"] = now()               # шарттарга макулдук берилген убакыт
    set_user(uid, **fields)
    if s.get("kind") == "admin" and not is_admin(uid) and not is_disp(uid):   # диспетчер да ушул баракчадан кирет
        return None
    query("UPDATE web_sessions SET verified=1, uid=? WHERE token=?", (uid, tok))
    return uid


def admins():
    """Билдирүү алуучу админдер (Telegram)."""
    out = list(ADMIN_IDS)
    for p in ADMIN_PHONES:
        t = tg_of(phone_uid(p) or "")
        if t and t not in out:
            out.append(t)
    return out


# ==================== Файлдар ====================

MAX_UPLOAD = 4 * 1024 * 1024


def save_upload(data_url):
    """'data:image/jpeg;base64,...' → файлдын аты. Сүрөт браузерде кичирейтилет."""
    if not isinstance(data_url, str) or not data_url.startswith("data:image/"):
        return None
    head, _, b64 = data_url.partition(",")
    ext = "png" if "png" in head else "webp" if "webp" in head else "jpg"
    try:
        raw = base64.b64decode(b64, validate=True)
    except ValueError:
        return None
    if not raw or len(raw) > MAX_UPLOAD:
        return None
    name = "%d_%s.%s" % (int(now()), secrets.token_hex(8), ext)
    os.makedirs(UPLOADS, exist_ok=True)
    with open(os.path.join(UPLOADS, name), "wb") as f:
        f.write(raw)
    return name


def set_avatar(uid, data_url):
    """Профилдин сүрөтүн сактайт (эскиси өчөт). None → сүрөттү алып салуу."""
    old = (get_user(uid) or {}).get("avatar")
    name = save_upload(data_url) if data_url else None
    if data_url and not name:
        return None
    set_user(uid, avatar=name)
    if old and old != name:
        p = upload_path(old)
        if p:
            try:
                os.remove(p)
            except OSError:
                pass
    return name or ""


def avatar_url(u):
    return ("/av/" + u["avatar"]) if u and u.get("avatar") else None


def upload_path(name):
    """Коопсуз жол: папкадан чыгып кетпейт."""
    name = os.path.basename(name or "")
    p = os.path.join(UPLOADS, name)
    return p if name and os.path.isfile(p) else None


# ---------- Унаа: номер жана бирдиктүү сап ----------
_PLATE_CYR = dict(zip("АВЕКМНОРСТУХГДЛИФЗЖ", "ABEKMHOPCTYXGDLIFZJ"))
PLATE_REGIONS = {"01": "Бишкек", "02": "Ош шаары", "03": "Баткен", "04": "Жалал-Абад", "05": "Нарын",
                 "06": "Ош облусу", "07": "Талас", "08": "Чүй", "09": "Ысык-Көл"}


def norm_plate(raw):
    """«04 KG 338 APG», «04338арг» → «04KG338APG». Туура эмес болсо — None."""
    import re
    s = "".join(_PLATE_CYR.get(c, c) for c in (raw or "").upper())
    s = re.sub(r"[^0-9A-Z]", "", s)
    m = re.fullmatch(r"(0[1-9])(?:KG)?(\d{3})([A-Z]{2,3})", s)
    return "%sKG%s%s" % m.groups() if m else None


def car_text(color, model):
    """«Асфальт түстө Хюндай Солярис»."""
    color, model = (color or "").strip(), (model or "").strip()
    return ("%s түстө %s" % (color, model)) if color and model else (model or color)


def register_driver(uid, name, model, color, plate, docs):
    """Сайттан айдоочу болуу арызы. docs: {'license','techpass','car'} → файл аттары."""
    if name:
        set_user(uid, name=name)
    fields = dict(car_model=model, car_color=color, car_plate=plate, status="pending",
                  reject_note=None, doc_license=docs.get("license"),
                  doc_techpass=docs.get("techpass"), doc_car=docs.get("car"),
                  doc_selfie=docs.get("selfie"))
    if docs.get("lic_until"):
        fields["lic_until"] = docs["lic_until"]
    if get_driver(uid):
        set_driver(uid, **fields)
    else:
        query("INSERT INTO drivers (uid, created_at) VALUES (?, ?)", (uid, now()))
        set_driver(uid, **fields)


def lic_days_left(d):
    """Айдоочулук күбөлүктүн мөөнөтү бүткөнчө канча күн калды (белгисиз болсо None)."""
    v = (d or {}).get("lic_until")
    try:
        end = datetime.date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return None
    return (end - datetime.date.fromtimestamp(now())).days


LIC_WARN_DAYS = (30, 7, 1)

# ==================== ОСАГО жана такси лицензиясы ====================
XDOCS = {"osago": "ОСАГО полиси", "tlic": "Такси лицензиясы"}


def xdoc_left(d, k):
    return lic_days_left({"lic_until": (d or {}).get(k + "_until")})


def xdoc_required():
    """Админ «Милдеттүү» кылганбы (демейки — эч бири милдеттүү эмес)."""
    r = get_setting("xdoc_req") or {}
    return {k: bool(r.get(k)) for k in XDOCS}


def set_xdoc_required(v):
    set_setting("xdoc_req", {k: bool((v or {}).get(k)) for k in XDOCS})


def xdoc_state(d):
    out = {}
    for k, name in XDOCS.items():
        left = xdoc_left(d, k)
        out[k] = {"name": name, "until": d.get(k + "_until"), "left": left, "no": d.get(k + "_no"),
                  "has_photo": bool(d.get(k + "_photo")), "st": d.get(k + "_st")}
    return out


def xdoc_block(d):
    """Милдеттүү документ жок / мөөнөтү бүткөн / кабыл алынбаган болсо — анын аты (линияга чыгууга тоскоол)."""
    req = xdoc_required()
    for k, name in XDOCS.items():
        if not req[k]:
            continue
        left = xdoc_left(d, k)
        if not d.get(k + "_photo") or left is None or left < 0 or d.get(k + "_st") == "rejected":
            return k
    return None


def set_xdoc(uid, k, until, no, photo):
    set_driver(uid, **{k + "_until": until, k + "_no": no or None, k + "_photo": photo, k + "_st": "pending"})


def xdoc_review(uid, k, ok):
    set_driver(uid, **{k + "_st": "ok" if ok else "rejected"})


def xdoc_daily():
    """Күнүнө бир жолу: ОСАГО/лицензиянын мөөнөтү 30/7/1 күн калганда же бүткөндө — [(uid, kind, name, days, date)]."""
    today = datetime.date.fromtimestamp(now()).isoformat()
    if get_setting("xdoc_day") == today:
        return []
    set_setting("xdoc_day", today)
    out, req = [], xdoc_required()
    for d in query("SELECT * FROM drivers WHERE status='active'", (), "all") or []:
        for k, name in XDOCS.items():
            left = xdoc_left(d, k)
            if left is None:
                continue
            if left < 0:
                if left == -1:
                    out.append((d["uid"], "expired", name, left, d[k + "_until"]))
                if req[k] and d["online"] and not d["busy_ride"]:
                    set_driver(d["uid"], online=0, live_until=None)
            elif left in LIC_WARN_DAYS:
                out.append((d["uid"], "soon", name, left, d[k + "_until"]))
    return out


def lic_daily():
    """Күнүнө бир жолу: мөөнөтү жакындаганга эскертүү, бүткөндү линиядан чыгаруу.
    Кайтарат: [(uid, 'soon'|'expired', days, date)]."""
    today = datetime.date.fromtimestamp(now()).isoformat()
    if get_setting("lic_day") == today:
        return []
    set_setting("lic_day", today)
    out = []
    for d in query("SELECT uid, lic_until, online, busy_ride FROM drivers WHERE status='active' "
                   "AND lic_until IS NOT NULL", (), "all"):
        left = lic_days_left(d)
        if left is None:
            continue
        if left < 0:
            if left == -1 or d["online"]:
                out.append((d["uid"], "expired", left, d["lic_until"]))
            if d["online"] and not d["busy_ride"]:
                set_driver(d["uid"], online=0, live_until=None)
        elif left in LIC_WARN_DAYS:
            out.append((d["uid"], "soon", left, d["lic_until"]))
    return out


def last_ride_of(uid, within_sec=900):
    """Активдүү сапар, же жакында бүткөнү (баалоо үчүн)."""
    r = active_ride_of(uid)
    if r:
        return r
    return query("SELECT * FROM rides WHERE passenger=? AND status IN ('completed','cancelled') "
                 "AND created_at>? ORDER BY id DESC LIMIT 1", (uid, now() - within_sec), "one")


def rated(rid):
    return query("SELECT ride_id FROM ratings WHERE ride_id=?", (rid,), "one") is not None


# ==================== Айдоочунун сайты ====================

def day_start(tz_hours=6):
    """Бишкек убактысы боюнча бүгүнкү күндүн башы."""
    t = now()
    return t - ((t + tz_hours * 3600) % 86400)


def driver_today(uid):
    r = query("SELECT COUNT(*) AS n, COALESCE(SUM(price), 0) AS s FROM rides "
              "WHERE driver=? AND status='completed' AND completed_at>=?",
              (uid, day_start()), "one")
    return {"rides": r["n"], "earned": int(r["s"] or 0)}


def driver_daily(uid, days=7):
    """Акыркы 7 күн: ар күнү канча сапар, канча сом, сапарда өткөн убакыт (мүн)."""
    t0 = day_start() - (days - 1) * 86400
    rows = query("SELECT price, completed_at, accepted_at FROM rides WHERE driver=? AND status='completed' "
                 "AND completed_at>=?", (uid, t0), "all")
    out = [{"day": t0 + i * 86400, "rides": 0, "earned": 0, "min": 0} for i in range(days)]
    for r in rows:
        i = int((r["completed_at"] - t0) // 86400)
        if 0 <= i < days:
            out[i]["rides"] += 1
            out[i]["earned"] += int(r["price"] or 0)
            if r["accepted_at"]:
                out[i]["min"] += max(0, (r["completed_at"] - r["accepted_at"]) / 60.0)
    for o in out:
        o["min"] = round(o["min"])
    return out


HEAT_CELL = 0.004          # ~400 м


def demand_heat(minutes=120):
    """Акыркы 2 саатта заказ көп болгон жерлер (айдоочуга «кайда барсам болот» картасы)."""
    rows = query("SELECT p_lat, p_lon, status, cancel_by FROM rides WHERE created_at>? AND p_lat IS NOT NULL",
                 (now() - minutes * 60,), "all")
    cells = {}
    for r in rows:
        k = (round(r["p_lat"] / HEAT_CELL), round(r["p_lon"] / HEAT_CELL))
        c = cells.setdefault(k, {"n": 0, "lost": 0})
        c["n"] += 1
        if r["status"] == "cancelled" and r["cancel_by"] == "system":
            c["lost"] += 1                         # айдоочу табылбай калган — талап бар
    return [{"lat": k[0] * HEAT_CELL, "lon": k[1] * HEAT_CELL, "n": v["n"], "lost": v["lost"]}
            for k, v in cells.items()]


ROLE_ASK_FROM = 1795320000          # ушул убакыттан кийин катталгандардан гана суралат (2026-11-22)


def ask_role(uid):
    """Жаңы адамга «Айдоочу катары же Жүргүнчү катары?» суроосу керекпи."""
    u = get_user(uid) or {}
    if u.get("signup_as") or (u.get("created_at") or 0) < ROLE_ASK_FROM or get_driver(uid):
        return False
    return query("SELECT id FROM rides WHERE passenger=? LIMIT 1", (uid,), "one") is None


def set_signup_as(uid, role):
    if role in ("rider", "driver") and not (get_user(uid) or {}).get("signup_as"):
        set_user(uid, signup_as=role)
        return True
    return False


def signups_today():
    t0 = day_start()
    rows = query("SELECT signup_as, COUNT(*) AS n FROM users WHERE created_at>=? GROUP BY signup_as", (t0,), "all")
    return {(r["signup_as"] or "unknown"): r["n"] for r in rows}


def passenger_history(uid, limit=30):
    rows = query("SELECT r.id, r.status, r.price, r.discount, r.wait_fee, r.dist_km, r.p_addr, r.d_addr, r.cls, r.created_at, "
                 "r.completed_at, r.p_lat, r.p_lon, r.d_lat, r.d_lon, r.driver, d.car_plate, d.car_model, d.car_color, u.name AS d_name "
                 "FROM rides r LEFT JOIN drivers d ON d.uid=r.driver LEFT JOIN users u ON u.uid=r.driver "
                 "WHERE r.passenger=? ORDER BY r.id DESC LIMIT ?", (uid, limit), "all")
    done = [r["id"] for r in rows if r["status"] == "completed"]
    rt = {x["ride_id"] for x in query("SELECT ride_id FROM ratings WHERE ride_id IN (%s)" % ",".join("?" * len(done)), tuple(done), "all")} if done else set()
    for r in rows:
        r["car"] = car_text(r.pop("car_color", None), r.pop("car_model", None)) if r.get("driver") else ""
        r["rated"] = r["id"] in rt
        r.pop("driver", None)
    return rows


def client_card(uid):
    """Диспетчер үчүн: кардардын аты жана мурунку даректери (көп колдонгону биринчи)."""
    u = get_user(uid) or {}
    rows = query("SELECT p_lat, p_lon, p_addr, d_lat, d_lon, d_addr FROM rides WHERE passenger=? "
                 "ORDER BY id DESC LIMIT 30", (uid,), "all")
    seen = {}
    for r in rows:
        for lat, lon, a in ((r["p_lat"], r["p_lon"], r["p_addr"]), (r["d_lat"], r["d_lon"], r["d_addr"])):
            if lat is None or not a:
                continue
            k = a.strip().lower()
            if k in seen:
                seen[k]["n"] += 1
            else:
                seen[k] = {"name": a, "lat": lat, "lon": lon, "n": 1}
    places = sorted(seen.values(), key=lambda x: -x["n"])[:6]
    act = active_ride_of(uid)
    return {"name": u.get("name"), "rides": len(rows), "places": places, "active": act["id"] if act else None}


def phone_rides(hours=24):
    """Диспетчер берген заказдар (акыркы N саат): статус, айдоочу, унаа."""
    rows = query("SELECT r.*, u.name AS p_name, u.phone AS p_phone, du.name AS d_name, du.phone AS d_phone, "
                 "d.car_model, d.car_color, d.car_plate, xu.name AS x_name FROM rides r LEFT JOIN users u ON u.uid=r.passenger "
                 "LEFT JOIN users du ON du.uid=r.driver LEFT JOIN drivers d ON d.uid=r.driver "
                 "LEFT JOIN users xu ON xu.uid=r.disp_by "
                 "WHERE r.source='phone' AND r.created_at>=? ORDER BY r.id DESC LIMIT 50",
                 (now() - hours * 3600,), "all")
    return [{"id": r["id"], "status": r["status"], "price": r["price"], "cls": r.get("cls") or "econom",
             "passenger": r["p_name"], "phone": r["p_phone"], "p_addr": r.get("p_addr"), "d_addr": r.get("d_addr"),
             "note": r.get("note"), "at": r["created_at"], "disp": r.get("x_name"), "disp_uid": r.get("disp_by"),
             "driver": ({"name": r["d_name"], "phone": r["d_phone"], "plate": r["car_plate"],
                         "car": car_text(r["car_color"], r["car_model"])} if r.get("driver") else None)}
            for r in rows]


def driver_history(uid, limit=20):
    rows = query("SELECT id, status, price, dist_km, created_at, completed_at FROM rides "
                 "WHERE driver=? ORDER BY id DESC LIMIT ?", (uid, limit), "all")
    ids = [r["id"] for r in rows if r["status"] == "completed"]
    m = {}
    if ids:                                   # ар бир сапардан кармалгандар (комиссия, салык, камсыздандыруу, промо)
        for t in query("SELECT ride_id, kind, SUM(amount) AS a FROM balance_tx WHERE driver=? AND status='done' AND ride_id IN (%s) "
                       "GROUP BY ride_id, kind" % ",".join("?" * len(ids)), (uid,) + tuple(ids), "all"):
            m.setdefault(t["ride_id"], {})[t["kind"]] = round(float(t["a"] or 0))
    for r in rows:
        x = m.get(r["id"], {})
        r["fee"], r["tax"], r["ins"], r["bonus"] = -x.get("commission", 0), -x.get("tax", 0), -x.get("ins", 0), x.get("promo", 0)
    return rows


def offer_for(uid):
    return query("SELECT * FROM rides WHERE status='searching' AND offered_to=? LIMIT 1",
                 (uid,), "one")


# ==================== Админ панели ====================

def _is_out(d):
    return bool(AREA_ON and d["lat"] is not None and not in_area(d["lat"], d["lon"]))


def admin_overview():
    t0 = day_start()
    drivers = query("SELECT d.*, u.name, u.phone FROM drivers d LEFT JOIN users u ON u.uid=d.uid",
                    (), "all")
    online = [d for d in drivers if is_available(d) or d["busy_ride"]]
    rides = query("SELECT r.*, u.name AS p_name, u.phone AS p_phone FROM rides r "
                  "LEFT JOIN users u ON u.uid=r.passenger WHERE r.status IN "
                  "('scheduled','searching','accepted','arrived','in_trip') ORDER BY r.id DESC", (), "all")
    today = query("SELECT COUNT(*) AS n, COALESCE(SUM(price),0) AS s FROM rides "
                  "WHERE status='completed' AND completed_at>=?", (t0,), "one")
    lost = query("SELECT COUNT(*) AS n FROM rides WHERE status='cancelled' AND cancel_by='system' "
                 "AND created_at>=?", (t0,), "one")
    fee = query("SELECT COALESCE(SUM(-amount),0) AS s FROM balance_tx WHERE kind='commission' "
                "AND at>=?", (t0,), "one")
    pend_tx = query("SELECT t.*, u.name, u.phone FROM balance_tx t LEFT JOIN users u ON "
                    "u.uid=t.driver WHERE t.status='pending' ORDER BY t.id", (), "all")
    return {
        "stats": {"online": sum(1 for d in online if not _is_out(d)), "busy": sum(1 for d in online if d["busy_ride"]),
                  "online_out": sum(1 for d in online if _is_out(d)),
                  "active": len(rides), "searching": sum(1 for r in rides if r["status"] == "searching"),
                  "done_today": today["n"], "gross_today": int(today["s"] or 0),
                  "fee_today": round(fee["s"] or 0), "lost_today": lost["n"], "signups": signups_today()},
        "drivers": [{"uid": d["uid"], "name": d["name"], "pos": [d["lat"], d["lon"]],
                     "busy": bool(d["busy_ride"]), "plate": d["car_plate"]}
                    for d in online if d["lat"] is not None],
        # эс алуудагылар: линияда эмес, акыркы 24 саатта жайгашкан жери белгилүү болгон айдоочулар
        "resting": [{"uid": d["uid"], "name": d["name"], "pos": [d["lat"], d["lon"]], "plate": d["car_plate"],
                     "ago": int(now() - (d.get("loc_at") or 0))}
                    for d in drivers if d not in online and d.get("status") == "active" and d["lat"] is not None
                    and d.get("loc_at") and now() - d["loc_at"] < 86400],
        "rides": [{"id": r["id"], "status": r["status"], "p": [r["p_lat"], r["p_lon"]],
                   "d": [r["d_lat"], r["d_lon"]] if r["d_lat"] is not None else None,
                   "price": r["price"], "city": r["city"], "passenger": r["p_name"],
                   "note": r.get("note"), "source": r.get("source") or "web",
                   "scheduled_at": r.get("scheduled_at"), "cls": r.get("cls") or "econom",
                   "other": " ".join(x for x in (r.get("other_name"), r.get("other_phone")) if x),
                   "phone": r["p_phone"], "driver": r["driver"],
                   "age": int(now() - (r["created_at"] or now()))} for r in rides],
        "pending_drivers": [{"uid": d["uid"], "name": d["name"], "phone": d["phone"],
                             "car": "%s %s" % (d["car_color"] or "", d["car_model"] or ""),
                             "plate": d["car_plate"]} for d in drivers if d["status"] == "pending"],
        "pending_topups": [{"id": t["id"], "uid": t["driver"], "name": t["name"],
                            "phone": t["phone"], "at": t["at"], "claimed": t["claimed"],
                            "proof": t["proof"]} for t in pend_tx],
    }


# ==================== Админдин билдирүүлөрү (Кабинетте көрүнөт) ====================
INBOX_KEEP_DAYS = 30


def inbox_add(text, path=None):
    """Админге келген ар бир кабар — бир жолу сакталат (бир нече админге бирдей кабар кайталанбайт)."""
    text = (text or "").strip()
    if not text:
        return
    t = now()
    if query("SELECT id FROM admin_inbox WHERE text=? AND at>?", (text[:2000], t - 30), "one"):
        return
    query("INSERT INTO admin_inbox (text, path, at) VALUES (?, ?, ?)", (text[:2000], path or "/admin", t))
    query("DELETE FROM admin_inbox WHERE at<?", (t - INBOX_KEEP_DAYS * 86400,))


def inbox(uid, limit=60):
    seen = float(get_setting("inbox_seen:" + uid) or 0)
    rows = query("SELECT id, text, path, at FROM admin_inbox ORDER BY at DESC LIMIT ?", (limit,), "all") or []
    return [dict(r, new=r["at"] > seen) for r in rows]


def inbox_unread(uid):
    seen = float(get_setting("inbox_seen:" + uid) or 0)
    r = query("SELECT COUNT(*) AS n FROM admin_inbox WHERE at>?", (seen,), "one")
    return int((r or {}).get("n") or 0)


def inbox_seen(uid):
    set_setting("inbox_seen:" + uid, now())


def admin_todo():
    """Админ карай турган иштердин саны: жаңы айдоочулар, толуктоолор, фотоконтроль."""
    n = 0
    for sql in ("SELECT COUNT(*) AS n FROM drivers WHERE status='pending'",
                "SELECT COUNT(*) AS n FROM balance_tx WHERE status='pending'",
                "SELECT COUNT(*) AS n FROM drivers WHERE photo_status='pending'"):
        try:
            r = query(sql, (), "one"); n += int((r or {}).get("n") or 0)
        except Exception:
            pass
    return n


def admin_drivers():
    return query("SELECT d.uid, d.status, d.balance, d.rating, d.rides_done, d.car_model, "
                 "d.car_color, d.car_plate, d.online, d.busy_ride, d.loc_at, d.live_until, d.lat, d.lon, "
                 "d.doc_license, d.doc_techpass, d.doc_car, d.doc_selfie, d.lic_until, d.reject_note, d.created_at, d.classes, "
                 "d.photos, d.photo_status, d.photo_at, d.photo_note, d.approved_by, d.approved_at, d.blocked_by, d.park_id, "
                 "d.activity, d.diag_dev, d.diag_at, d.area_free, u.tg_uid, d.osago_until, d.osago_photo, d.osago_no, d.osago_st, d.tlic_until, d.tlic_photo, d.tlic_no, d.tlic_st, "
                 "p.name AS park_name, p.code AS park_code, p.self_approve AS park_self, "
                 "u.name, u.phone FROM drivers d LEFT JOIN users u ON u.uid=d.uid LEFT JOIN parks p ON p.id=d.park_id "
                 "ORDER BY d.status='pending' DESC, d.rides_done DESC", (), "all")


def admin_rides(limit=60, t0=None, t1=None):
    """Админдин сапарлар тизмеси. t0/t1 берилсе — ошол убакыт аралыгы (күн тандоо)."""
    where, args = "", []
    if t0 is not None and t1 is not None:
        where, args = "WHERE r.created_at>=? AND r.created_at<? ", [t0, t1]
    rows = query("SELECT r.id, r.status, r.city, r.price, r.dist_km, r.created_at, r.cancel_by, "
                 "r.driver, p.name AS p_name, p.phone AS p_phone, du.name AS d_name, "
                 "(SELECT -SUM(amount) FROM balance_tx t WHERE t.ride_id=r.id AND t.kind='commission') AS fee, "
                 "(SELECT -SUM(amount) FROM balance_tx t WHERE t.ride_id=r.id AND t.kind='tax') AS tax, "
                 "(SELECT -SUM(amount) FROM balance_tx t WHERE t.ride_id=r.id AND t.kind='ins') AS ins "
                 "FROM rides r LEFT JOIN users p ON p.uid=r.passenger "
                 "LEFT JOIN users du ON du.uid=r.driver " + where + "ORDER BY r.id DESC LIMIT ?",
                 tuple(args + [limit]), "all")
    for r in rows:
        r["d_away"] = away_min(r["driver"]) if r["driver"] and r["status"] in ("accepted", "arrived", "in_trip") else 0
    return rows


def all_tariffs():
    """Аймак күйүк болсо — ошол шаардын тарифи гана (башкалары колдонулбайт)."""
    saved = {t["city"]: t for t in query("SELECT * FROM tariffs", (), "all")}
    cities = (list(dict.fromkeys(u["city"] for u in _area["units"])) or [AREA_CITY]) if AREA_ON else list(CITIES)
    cities += [c for c in zone_tariff_cities() if c not in cities]     # зонага гана тиешелүү тарифтер (мис. «Сузак айылы»)
    return [dict(saved.get(c) or dict(CITY_TARIFFS.get(c) or DEFAULT_TARIFF, city=c),
                 saved=c in saved) for c in cities]


ZONE_TARIFFS_KEY = "zone_tariff_cities"


def zone_tariff_cities():
    """Райондун эмес, тариф зонасынын гана тарифтери (админ зона тартканда тандайт)."""
    return list(dict.fromkeys((get_setting(ZONE_TARIFFS_KEY) or []) + [z["city"] for z in tariff_zones()]))


# ==================== Жөндөөлөр (админ панелинен) ====================

_settings_cache = {}


def get_setting(key, default=None):
    """5 секунд кэш: dispatch ар 2 секундда ар бир айдоочу үчүн сурайт."""
    hit = _settings_cache.get(key)
    if hit and hit[0] > now():
        return hit[1] if hit[1] is not None else default
    row = query("SELECT value FROM settings WHERE key=?", (key,), "one")
    try:
        val = json.loads(row["value"]) if row else None
    except ValueError:
        val = None
    _settings_cache[key] = (now() + 5, val)
    return val if val is not None else default


_set_lock = threading.Lock()


def set_setting(key, value):
    """Бир эле учурда эки суроо жазса да ката чыкпасын (UPSERT)."""
    _settings_cache.pop(key, None)
    v = json.dumps(value, ensure_ascii=False)
    with _set_lock:
        n = query("UPDATE settings SET value=? WHERE key=?", (v, key), "count")
        if not n:
            try:
                query("INSERT INTO settings (key, value) VALUES (?, ?)", (key, v))
            except Exception:
                query("UPDATE settings SET value=? WHERE key=?", (v, key))


# ==================== Каржы ====================
# Комиссия: пайыз (percent) + бекер мезгил (free_until, Бишкек убактысы менен күн).
# free_until өткөндө бекер мезгил өзү бүтүп, пайыз иштей баштайт.

TZ = 6 * 3600   # Бишкек UTC+6


def finance_config():
    c = get_setting("finance") or {}
    return {"percent": float(c.get("percent", COMMISSION_PCT)),
            "free_until": c.get("free_until") or None,          # "2027-01-01"
            "min_balance": float(c.get("min_balance", MIN_BALANCE)),
            "stop_fee": int(c.get("stop_fee", 0) or 0),           # ар бир токтоочу жер үчүн, сом
            "tax_pct": float(c.get("tax_pct", 1.0)),             # киреше салыгы, % (жалпы иштегенден)
            "ins_pct": float(c.get("ins_pct", 1.0))}             # камсыздандыруу төгүмү, %


def set_finance_config(percent, free_until=None, min_balance=0, tax_pct=None, ins_pct=None, stop_fee=None):
    old = finance_config()
    stop_fee = old["stop_fee"] if stop_fee is None else int(stop_fee)
    if not (0 <= stop_fee <= 500):
        return False
    tax_pct = old["tax_pct"] if tax_pct is None else tax_pct
    ins_pct = old["ins_pct"] if ins_pct is None else ins_pct
    if not (0 <= percent <= 30) or not (-100000 <= min_balance <= 100000) or not (0 <= tax_pct <= 20) or not (0 <= ins_pct <= 20):
        return False
    if free_until:
        try:
            time.strptime(free_until, "%Y-%m-%d")
        except ValueError:
            return False
    set_setting("finance", {"percent": round(percent, 2), "free_until": free_until or None,
                            "min_balance": min_balance, "tax_pct": round(tax_pct, 2), "ins_pct": round(ins_pct, 2),
                            "stop_fee": stop_fee})
    return True


def _date_ts(d):
    """'2027-01-01' → ошол күндүн башы (Бишкек), unix убакыт."""
    import calendar
    return calendar.timegm(time.strptime(d, "%Y-%m-%d")) - TZ


def free_active(cfg=None):
    cfg = cfg or finance_config()
    return bool(cfg["free_until"]) and now() < _date_ts(cfg["free_until"])


def commission_pct():
    cfg = finance_config()
    return 0.0 if free_active(cfg) else cfg["percent"]


def min_balance():
    return finance_config()["min_balance"]


def finance_mode_text():
    cfg = finance_config()
    if free_active(cfg):
        return "Бекер — %s чейин, андан кийин %g%%" % (cfg["free_until"], cfg["percent"])
    if cfg["percent"] <= 0:
        return "Бекер (комиссия жок)"
    return "Ар бир сапардан %g%%" % cfg["percent"]


def period_starts():
    """Бишкек убактысы менен: бүгүн, ушул жума (дүйшөмбүдөн), ушул ай."""
    t = now() + TZ
    lt = time.gmtime(t)
    day = t - (t % 86400)
    week = day - lt.tm_wday * 86400
    month = day - (lt.tm_mday - 1) * 86400
    return {"today": day - TZ, "week": week - TZ, "month": month - TZ}


def _ride_sum(since, driver=None):
    q = "SELECT COUNT(*) AS n, COALESCE(SUM(price),0) AS s FROM rides WHERE status='completed' AND completed_at>=?"
    args = [since]
    if driver:
        q += " AND driver=?"
        args.append(driver)
    r = query(q, tuple(args), "one")
    return int(r["n"]), float(r["s"] or 0)


def _tx_sum(kind, since, driver=None):
    q = "SELECT COALESCE(SUM(amount),0) AS s FROM balance_tx WHERE kind=? AND status='done' AND at>=?"
    args = [kind, since]
    if driver:
        q += " AND driver=?"
        args.append(driver)
    return float(query(q, tuple(args), "one")["s"] or 0)


def driver_finance(uid):
    """Айдоочунун кабинети: бүгүн / жума / ай — сапар, жүгүртүү, комиссия, бонус, линияда болгон убакыт, колунда калганы."""
    out, cfg = {}, finance_config()
    for k, since in dict(period_starts(), all=0).items():
        n, gross = _ride_sum(since, uid)
        fee = -_tx_sum("commission", since, uid)
        bonus = max(0.0, _tx_sum("promo", since, uid))
        tax, ins = round(-_tx_sum("tax", since, uid), 2), round(-_tx_sum("ins", since, uid), 2)
        out[k] = {"rides": n, "gross": int(gross), "fee": round(fee), "bonus": round(bonus),
                  "tax": tax, "ins": ins, "net": int(gross - fee + bonus), "clean": round(gross - fee - tax - ins + bonus, 2),
                  "online_sec": round(online_sec(uid, since))}
    out["pct"] = {"fee": commission_pct(), "tax": cfg["tax_pct"], "ins": cfg["ins_pct"]}
    return out


# ==================== Фотоконтроль ====================
PHOTO_SIDES = ("front", "back", "left", "right")
PHOTO_DAYS = 30                          # ар 30 күндө унаанын 4 тарабын кайра тартуу


def photo_state(d):
    """Айдоочунун фотоконтролу: status (none|pending|ok|rejected), need (кайра тартуу керекпи), days_left."""
    st = d.get("photo_status") or "none"
    at = d.get("photo_at") or 0
    left = int((at + PHOTO_DAYS * 86400 - now()) // 86400) if st == "ok" and at else None
    need = st in ("none", "rejected") or (st == "ok" and (left is None or left < 0))
    return {"status": st, "need": need, "days_left": left, "note": d.get("photo_note") or "", "at": at or None}


def set_car_photos(uid, files):
    if not all(files.get(s) for s in PHOTO_SIDES):
        return False
    set_driver(uid, photos=json.dumps({s: files[s] for s in PHOTO_SIDES}), photo_at=now(), photo_status="pending", photo_note=None)
    return True


def review_car_photos(uid, ok, note=""):
    d = get_driver(uid)
    if not d or d.get("photo_status") != "pending":
        return False
    set_driver(uid, photo_status="ok" if ok else "rejected", photo_note=None if ok else (note or "")[:200])
    return True


def hot_spot(lat, lon, km=12.0, minutes=30, min_n=3):
    """Айдоочуга эң жакын «заказ көп» жер: акыркы 30 мүнөттө кеминде 3 заказ болгон уюл."""
    if lat is None:
        return None
    best = None
    for key, v in surge_cells(minutes).items():
        if v["n"] < min_n:
            continue
        cl, co = hex_center(*key)
        dist = haversine_km(lat, lon, cl, co)
        if dist > km or (AREA_ON and not in_area(cl, co)):
            continue
        score = v["n"] / (1 + dist / 3)
        if not best or score > best["score"]:
            best = {"lat": round(cl, 5), "lon": round(co, 5), "n": v["n"], "km": round(dist, 1), "score": score}
    if best:
        best.pop("score")
        try:
            import addrbook
            best["name"] = addrbook.nearest_landmark(best["lat"], best["lon"], 800)
        except Exception:                               # noqa: BLE001
            best["name"] = None
    return best


def drivers_fin(period="month"):
    """Админ: ар бир айдоочу боюнча — сапар, жалпы иштеген, комиссия, салык, камсыздандыруу, бонус, таза киреше."""
    since = 0 if period == "all" else period_starts().get(period, period_starts()["month"])
    rides = {r["driver"]: r for r in query("SELECT driver, COUNT(*) AS n, COALESCE(SUM(price),0) AS s FROM rides "
                                           "WHERE status='completed' AND completed_at>=? GROUP BY driver", (since,), "all")}
    tx = {}
    for t in query("SELECT driver, kind, COALESCE(SUM(amount),0) AS a FROM balance_tx WHERE status='done' AND at>=? "
                   "AND kind IN ('commission','tax','ins','promo') GROUP BY driver, kind", (since,), "all"):
        tx.setdefault(t["driver"], {})[t["kind"]] = float(t["a"] or 0)
    rows = []
    for d in query("SELECT uid, car_plate, status FROM drivers WHERE status IN ('active','blocked')", (), "all"):
        u = get_user(d["uid"]) or {}
        r, x = rides.get(d["uid"]) or {}, tx.get(d["uid"], {})
        g = round(float(r.get("s") or 0))
        fee, tax, ins, bonus = round(-x.get("commission", 0)), round(-x.get("tax", 0), 2), round(-x.get("ins", 0), 2), round(max(0, x.get("promo", 0)))
        rows.append({"uid": d["uid"], "name": u.get("name") or "", "phone": u.get("phone") or "", "plate": d.get("car_plate") or "",
                     "rides": int(r.get("n") or 0), "gross": g, "fee": fee, "tax": tax, "ins": ins, "bonus": bonus,
                     "clean": round(g - fee - tax - ins + bonus, 2)})
    rows.sort(key=lambda z: (-z["gross"], z["name"]))
    tot = {k: sum(z[k] for z in rows) for k in ("rides", "gross", "fee", "tax", "ins", "bonus", "clean")}
    return {"period": period, "rows": rows, "total": tot}


def drivers_fin_csv(period):
    f = drivers_fin(period)
    L = ["Айдоочу;Телефон;Номер;Сапар;Жалпы иштеген;Комиссия;Киреше салыгы;Камсыздандыруу төгүмү;Бонус;Таза киреше"]
    for r in f["rows"] + [dict(f["total"], name="ЖАЛПЫ", phone="", plate="")]:
        L.append(";".join(str(r[k]) for k in ("name", "phone", "plate", "rides", "gross", "fee", "tax", "ins", "bonus", "clean")))
    return "\ufeff" + "\n".join(L) + "\n"


def admin_finance():
    ps = period_starts()
    totals = {}
    for k, since in ps.items():
        n, gross = _ride_sum(since)
        totals[k] = {"rides": n, "gross": int(gross),
                     "commission": round(-_tx_sum("commission", since)),
                     "tax": round(-_tx_sum("tax", since), 2), "ins": round(-_tx_sum("ins", since), 2),
                     "topups": round(_tx_sum("topup", since))}
    # акыркы 6 ай (Бишкек убактысы менен)
    months = []
    lt = time.gmtime(now() + TZ)
    y, m = lt.tm_year, lt.tm_mon
    for _ in range(6):
        import calendar
        start = calendar.timegm((y, m, 1, 0, 0, 0)) - TZ
        ny, nm = (y + (m == 12), m % 12 + 1)
        end = calendar.timegm((ny, nm, 1, 0, 0, 0)) - TZ
        r = query("SELECT COUNT(*) AS n, COALESCE(SUM(price),0) AS s FROM rides WHERE status='completed' "
                  "AND completed_at>=? AND completed_at<?", (start, end), "one")
        c = {x["kind"]: float(x["s"] or 0) for x in query(
            "SELECT kind, COALESCE(SUM(-amount),0) AS s FROM balance_tx WHERE kind IN ('commission','tax','ins') "
            "AND status='done' AND at>=? AND at<? GROUP BY kind", (start, end), "all")}
        months.append({"month": "%d-%02d" % (y, m), "rides": int(r["n"]), "gross": int(r["s"] or 0),
                       "commission": round(c.get("commission", 0)), "tax": round(c.get("tax", 0), 2), "ins": round(c.get("ins", 0), 2)})
        y, m = (y - (m == 1), (m - 2) % 12 + 1)
    months.reverse()
    drivers = []
    for d in query("SELECT d.uid, d.balance, d.status, u.name, u.phone FROM drivers d "
                   "LEFT JOIN users u ON u.uid=d.uid WHERE d.status IN ('active','blocked')", (), "all"):
        n, gross = _ride_sum(ps["month"], d["uid"])
        drivers.append({"uid": d["uid"], "name": d["name"], "phone": d["phone"], "status": d["status"],
                        "balance": round(d["balance"] or 0), "rides": n, "gross": int(gross),
                        "commission": round(-_tx_sum("commission", ps["month"], d["uid"])),
                        "tax": round(-_tx_sum("tax", ps["month"], d["uid"]), 2), "ins": round(-_tx_sum("ins", ps["month"], d["uid"]), 2)})
    drivers.sort(key=lambda x: (-x["gross"], x["name"] or ""))
    return {"config": finance_config(), "mode": finance_mode_text(), "pct_now": commission_pct(),
            "totals": totals, "months": months, "drivers": drivers, "promos": list_promos()}


# ==================== Промокоддор ====================
# Жүргүнчүгө арзандатуу (сом). Айдоочу толук бааны алат: айырма анын балансына
# сапар бүткөндө кошулат (balance_tx kind='promo') — чыгым платформага.

def promo_norm(code):
    return "".join(c for c in (code or "").upper() if c.isalnum())[:20]


def check_promo(code, uid, price=None):
    """(арзандатуу_сом, None) же (0, 'себеби')."""
    code = promo_norm(code)
    p = query("SELECT * FROM promos WHERE code=?", (code,), "one") if code else None
    if not p or not p["active"]:
        return 0, "Мындай промокод жок"
    if p["expires"] and now() >= _date_ts(p["expires"]) + 86400:
        return 0, "Промокоддун мөөнөтү бүткөн"
    if query("SELECT id FROM rides WHERE promo=? AND passenger=? AND status<>'cancelled'",
             (code, uid), "one"):
        return 0, "Бул промокодду колдонуп койгонсуз"
    if p["max_uses"] and promo_uses(code) >= p["max_uses"]:
        return 0, "Промокоддун саны бүттү"
    if p["first_only"] and query("SELECT id FROM rides WHERE passenger=? AND status='completed'",
                                 (uid,), "one"):
        return 0, "Промокод биринчи сапар үчүн гана"
    amount = float(p["amount"])
    if price:
        amount = min(amount, max(0, price - 10))      # кеминде 10 сом төлөйт
    return amount, None


def promo_uses(code):
    return query("SELECT COUNT(*) AS n FROM rides WHERE promo=? AND status<>'cancelled'",
                 (code,), "one")["n"]


def list_promos():
    rows = query("SELECT * FROM promos ORDER BY created_at DESC", (), "all")
    for p in rows:
        p["uses"] = promo_uses(p["code"])
        p["spent"] = round(query("SELECT COALESCE(SUM(amount),0) AS s FROM balance_tx t JOIN rides r "
                                 "ON r.id=t.ride_id WHERE t.kind='promo' AND r.promo=?",
                                 (p["code"],), "one")["s"] or 0)
    return rows


def save_promo(code, amount, first_only=True, max_uses=0, expires=None, active=True):
    code = promo_norm(code)
    if len(code) < 3 or not (0 < amount <= 5000) or not (0 <= max_uses <= 100000):
        return False
    if expires:
        try:
            time.strptime(expires, "%Y-%m-%d")
        except ValueError:
            return False
    if query("SELECT code FROM promos WHERE code=?", (code,), "one"):
        query("UPDATE promos SET amount=?, first_only=?, max_uses=?, expires=?, active=? WHERE code=?",
              (amount, 1 if first_only else 0, max_uses, expires or None, 1 if active else 0, code))
    else:
        query("INSERT INTO promos (code, amount, first_only, max_uses, expires, active, created_at) "
              "VALUES (?, ?, ?, ?, ?, ?, ?)",
              (code, amount, 1 if first_only else 0, max_uses, expires or None, 1 if active else 0, now()))
    return True


# ==================== Кыргызча үн (админ жазган клиптер) ====================
# Ар бир сөз/сан WAV (16 кГц, моно) катары settings'те сакталат: "voice:<key>".
VOICE_KEYS = [
    ("new_order", "Жаңы заказ"), ("new_delivery", "Жеткирүү заказы"), ("som", "сом"),
    ("km", "километр"), ("point", "бүтүн"), ("tenth", "ондон"), ("goal", "Күндүк максат аткарылды"),
    ("voice_on", "Үн күйгүзүлдү"), ("next_order", "Кийинки заказ"), ("d_cancel", "Жүргүнчү заказды жокко чыгарды"),
    ("d_msg", "Жүргүнчүдөн билдирүү келди"), ("d_near", "Жүргүнчүгө жеттиңиз"), ("d_wait5", "Беш мүнөт өттү, жүргүнчү келбесе баскычты басыңыз"),
    ("d_done", "Сапар бүттү"), ("d_lowbal", "Балансыңыз аз, толуктаңыз"), ("d_missed", "Заказ башка айдоочуга өттү"),
    ("d_online", "Линиядасыз"), ("d_offline", "Линиядан чыктыңыз"), ("d_hot", "Бул жерде заказ көп"),
    ("r_found", "Айдоочу табылды"), ("r_arrived", "Айдоочу келди, чыгыңыз"), ("r_msg", "Айдоочудан билдирүү келди"),
    ("r_go", "Ак жол!"), ("r_end100", "Сапардын аякташына 100 метр калды, машинада буюмдарыңызды унутпаңыз"), ("d_out", "Аймактан чыгып кеттиңиз"), ("d_in", "Аймакка кирдиңиз, линияга чыгасызбы?"), ("n0", "нөл"), ("n1", "бир"),
    ("n2", "эки"), ("n3", "үч"), ("n4", "төрт"),
    ("n5", "беш"), ("n6", "алты"), ("n7", "жети"),
    ("n8", "сегиз"), ("n9", "тогуз"), ("n10", "он"),
    ("n20", "жыйырма"), ("n30", "отуз"), ("n40", "кырк"),
    ("n50", "элүү"), ("n60", "алтымыш"), ("n70", "жетимиш"),
    ("n80", "сексен"), ("n90", "токсон"), ("n100", "жүз"),
    ("n1000", "миң"),
]
VOICE_OK = {k for k, _ in VOICE_KEYS}
VOICE_MAX = 200 * 1024


VOICE_SETS = (1, 2, 3, 4)
VOICE_NAMES = {1: "Эркек 1", 2: "Эркек 2", 3: "Аял 1", 4: "Аял 2"}


def _vk(vs, key, base):
    """1-үн мурунку ачкычтарда калат (мурда жазылгандар сакталсын)."""
    return base + ("" if int(vs) == 1 else ":%d" % int(vs)) + (":" + key if key else "")


def _vset(vs):
    try:
        vs = int(vs or 1)
    except (TypeError, ValueError):
        return None
    return vs if vs in VOICE_SETS else None


def voice_names():
    n = get_setting("voice_names") or {}
    return {s: (n.get(str(s)) or VOICE_NAMES[s]) for s in VOICE_SETS}


def voice_set_name(vs, name):
    vs = _vset(vs)
    name = (name or "").strip()[:30]
    if not vs or not name:
        return False
    n = get_setting("voice_names") or {}
    n[str(vs)] = name
    set_setting("voice_names", n)
    set_setting("voice_ver", int(get_setting("voice_ver") or 0) + 1)
    return True


def voice_state(vs=1):
    vs = _vset(vs) or 1
    names, sets = voice_names(), []
    for s in VOICE_SETS:
        h = get_setting(_vk(s, "", "voice_have")) or {}
        sets.append({"id": s, "name": names[s], "have": sorted(k for k in h if _vok(k))})
    have = sets[vs - 1]["have"]
    tx, cus = voice_texts(vs), voice_custom()
    keys = [{"k": k, "t": tx.get(k) or t, "def": t, "edit": k not in VOICE_FIXED and not re.match(r"n\d", k),
             "own": bool(tx.get(k)), "have": k in have} for k, t in VOICE_KEYS]
    keys = [{"k": c["k"], "t": tx.get(c["k"]) or c["t"], "def": c["t"], "edit": True, "own": False, "custom": True,
             "ev": c.get("ev") or "", "have": c["k"] in have} for c in cus] + keys
    after = {}
    for c in cus:
        if c.get("ev"):
            after.setdefault(c["ev"], []).append(c["k"])
    return {"ver": int(get_setting("voice_ver") or 0), "set": vs, "sets": sets, "total": len(keys),
            "keys": keys, "have": have, "texts": {k["k"]: k["t"] for k in keys if k["own"] or k.get("custom")},
            "after": after, "tpl": voice_tpl(), "events": [{"k": k, "t": t} for k, t in VOICE_KEYS if k in VOICE_EVENTS]}


# Админдин өз тексти жана кошумча сөздөрү
VOICE_FIXED = {"som", "km", "point", "tenth"}
VOICE_EVENTS = [k for k, _ in VOICE_KEYS if not re.match(r"n\d", k) and k not in VOICE_FIXED and k != "voice_on"]


VOICE_TPL_KINDS = ("new_order", "new_delivery", "next_order", "d_done")


def _tpl_default(kind):
    return [kind, "{price}", "som"] if kind == "d_done" else [kind, "{price}", "som", "{km}", "km"]


def voice_tpl():
    t = get_setting("voice_tpl") or {}
    return {k: (t.get(k) if isinstance(t.get(k), list) and t.get(k) else _tpl_default(k)) for k in VOICE_TPL_KINDS}


def voice_set_tpl(kind, toks):
    """Заказ сүйлөмүнүн тартиби: сөз ачкычтары + {price}, {km}. Бош — баштапкы."""
    if kind not in VOICE_TPL_KINDS or not isinstance(toks, list) or len(toks) > 20:
        return False
    toks = [str(x)[:20] for x in toks]
    if any(x not in ("{price}", "{km}") and not _vok(x) for x in toks):
        return False
    t = get_setting("voice_tpl") or {}
    if toks and toks != _tpl_default(kind):
        t[kind] = toks
    else:
        t.pop(kind, None)
    set_setting("voice_tpl", t)
    _vbump()
    return True


def migrate_manas_1127():
    """Бир жолку (2026-11-27, Кайраттын уруксаты менен): Манас — Яндекстен ~10% арзан тариф;
    айдоочу алыс болгондо кошулуучу акы өчүрүлөт."""
    if get_setting("mig_manas_1127"):
        return
    set_setting("mig_manas_1127", 1)
    set_tariff("Манас", 34, 12, 3, 39, 1.5, 3)      # отуруу 34 → 10 сомго тегеректелип 39дан ашпайт
    f = far_cfg()
    set_far_cfg(False, f["free_km"], f["per_km"], f["max"])
    print("migrate: Манас тарифи мин 39, 12/км, 3/мүн, far_pickup өчтү", flush=True)


def migrate_manas_1127b():
    """Бир жолку: Манас — км баасы 12 → 11 (Яндекстин ⚡ баасынан ~10–15% арзан)."""
    if get_setting("mig_manas_1127b"):
        return
    set_setting("mig_manas_1127b", 1)
    t = get_tariff("Манас") or {}
    set_tariff("Манас", t.get("base", 34), 11, t.get("per_min", 3), t.get("min_price", 39), t.get("inc_km", 1.5), t.get("inc_min", 3))
    print("migrate: Манас 11 сом/км", flush=True)


def migrate_suzak_village_1130():
    """Бир жолку (2026-11-30, Кайраттын уруксаты): «Сузак айылы» тарифи — Яндекстин 24 сомунан ~10% арзан.
    Админ Аймак → «Тариф зонасын тартуу» менен айылды тартып, ушул тарифти тандайт."""
    if get_setting("mig_suzak_v_1130"):
        return
    set_setting("mig_suzak_v_1130", 1)
    set_tariff("Сузак айылы", 18, 9, 2, 22, 1.5, 3)     # отуруу 18 → 10го тегеректелип 22ден ашпайт
    zc = get_setting(ZONE_TARIFFS_KEY) or []
    if "Сузак айылы" not in zc:
        set_setting(ZONE_TARIFFS_KEY, zc + ["Сузак айылы"])
    print("migrate: «Сузак айылы» тарифи 22/9/2", flush=True)


def voice_migrate_thanks():
    """Бир жолку: «кызматыңыз / үчүн / чоң / рахмат!» өзүнчө сөздөрүн бир сөзгө бириктирип, «Сапар бүттү» сүйлөмүнө коёт."""
    if get_setting("mig_vthanks"):
        return
    set_setting("mig_vthanks", 1)
    words = ["кызматыңыз", "үчүн", "чоң", "рахмат!"]
    c = voice_custom()
    old = [x for x in c if x["t"].strip().lower() in words]
    if not old:
        return
    have = set()
    for vs in VOICE_SETS:
        have |= set(get_setting(_vk(vs, "", "voice_have")) or {})
    if any(x["k"] in have for x in old):            # жазылып калса — тийбейбиз
        return
    for x in old:
        voice_custom_del(x["k"])
    k = voice_custom_add("Кызматыңыз үчүн чоң рахмат!", "")
    if k:
        voice_set_tpl("d_done", ["d_done", "{price}", "som", k])
    print("voice: rahmat phrase merged ->", k, flush=True)


def voice_custom():
    c = get_setting("voice_custom") or []
    return [x for x in c if isinstance(x, dict) and x.get("k") and x.get("t")]


def _vok(key):
    return key in VOICE_OK or any(c["k"] == key for c in voice_custom())


def voice_texts(vs):
    return get_setting(_vk(vs, "", "voice_text")) or {}


def _vbump():
    set_setting("voice_ver", int(get_setting("voice_ver") or 0) + 1)


def voice_set_text(key, text, vs=1):
    """Сөздүн текстин өзгөртүү (бош — баштапкыга кайтат). Эски жазуу өчөт — жаңы текст кайра жаздырылат."""
    vs = _vset(vs)
    text = " ".join((text or "").split())[:120]
    if not vs or not _vok(key) or key in VOICE_FIXED or re.match(r"n\d", key):
        return False
    tk = _vk(vs, "", "voice_text")
    tx = get_setting(tk) or {}
    if tx.get(key, "") == text:
        return True
    if text:
        tx[key] = text
    else:
        tx.pop(key, None)
    set_setting(tk, tx)
    voice_delete(key, vs)
    _vbump()
    return True


def voice_custom_add(text, ev):
    text = " ".join((text or "").split())[:120]
    if not text or (ev and ev not in VOICE_EVENTS):
        return None
    c = voice_custom()
    if len(c) >= 30:
        return None
    n = max([int(x["k"][1:]) for x in c if x["k"][1:].isdigit()] + [0]) + 1
    k = "c%d" % n
    c.append({"k": k, "t": text, "ev": ev or ""})
    set_setting("voice_custom", c)
    _vbump()
    return k


def voice_custom_edit(key, ev):
    c = voice_custom()
    if ev and ev not in VOICE_EVENTS:
        return False
    for x in c:
        if x["k"] == key:
            x["ev"] = ev or ""
            set_setting("voice_custom", c)
            _vbump()
            return True
    return False


def voice_custom_del(key):
    c = voice_custom()
    if not any(x["k"] == key for x in c):
        return False
    for vs in VOICE_SETS:
        voice_delete(key, vs)
        tk = _vk(vs, "", "voice_text")
        tx = get_setting(tk) or {}
        if tx.pop(key, None) is not None:
            set_setting(tk, tx)
    set_setting("voice_custom", [x for x in c if x["k"] != key])
    _vbump()
    return True


def voice_clip(key, vs=1):
    vs = _vset(vs)
    if not _vok(key) or not vs:
        return None
    v = get_setting(_vk(vs, key, "voice"))
    if not v:
        return None
    try:
        return base64.b64decode(v)
    except Exception:
        return None


def voice_save(key, b64, vs=1):
    vs = _vset(vs)
    if not _vok(key) or not vs or not isinstance(b64, str):
        return False
    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception:
        return False
    if not (44 < len(raw) <= VOICE_MAX) or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        return False
    set_setting(_vk(vs, key, "voice"), b64)
    hk = _vk(vs, "", "voice_have")
    have = get_setting(hk) or {}
    have[key] = int(now())
    set_setting(hk, have)
    set_setting("voice_ver", int(get_setting("voice_ver") or 0) + 1)
    return True


def voice_delete(key, vs=1):
    vs = _vset(vs)
    if not _vok(key) or not vs:
        return False
    k = _vk(vs, key, "voice")
    query("DELETE FROM settings WHERE key=?", (k,))
    _settings_cache.pop(k, None)
    hk = _vk(vs, "", "voice_have")
    have = get_setting(hk) or {}
    have.pop(key, None)
    set_setting(hk, have)
    set_setting("voice_ver", int(get_setting("voice_ver") or 0) + 1)
    return True


# ==================== Айдоочунун диагностикасы (админ жана парк үчүн кыскача) ====================
def driver_diag(d, u=None):
    """[(lvl, text)] — lvl: bad (заказга тоскоол) | warn. Сервер билгендер + телефон акыркы жолу жибергендер."""
    if not d:
        return []
    u = u if u is not None else (get_user(d["uid"]) or {})
    out = []
    st = d.get("status")
    if st == "blocked":
        out.append(("bad", "Бөгөттөлгөн"))
    elif st == "pending":
        out.append(("bad", "Арызы текшерилүүдө"))
    elif st == "rejected":
        out.append(("bad", "Арызы четке кагылган"))
    mb = min_balance()
    if mb > 0 and float(d.get("balance") or 0) < mb:
        out.append(("bad", "Баланс аз: %d с" % int(d.get("balance") or 0)))
    left = lic_days_left(d)
    if not d.get("lic_until"):
        out.append(("warn", "Күбөлүктүн мөөнөтү жазылган эмес"))
    elif left is not None and left < 0:
        out.append(("bad", "Күбөлүктүн мөөнөтү бүткөн"))
    elif left is not None and left <= 30:
        out.append(("warn", "Күбөлүккө %d күн калды" % left))
    req = xdoc_required()
    for k, name in XDOCS.items():
        left = xdoc_left(d, k)
        lvl = "bad" if req[k] else "warn"
        if not d.get(k + "_photo"):
            if req[k]:
                out.append(("bad", name + " жүктөлгөн эмес"))
        elif left is not None and left < 0:
            out.append((lvl, name + ": мөөнөтү бүткөн"))
        elif d.get(k + "_st") == "rejected":
            out.append((lvl, name + " кабыл алынган жок"))
        elif left is not None and left <= 30:
            out.append(("warn", "%s: %d күн калды" % (name, left)))
    ph = photo_state(d)
    if ph["status"] == "rejected":
        out.append(("warn", "Фотоконтроль кабыл алынган жок"))
    elif ph["need"] and ph["status"] != "pending":
        out.append(("warn", "Фотоконтроль өтө элек"))
    if AREA_ON and d.get("lat") is not None and not in_area(d["lat"], d["lon"]):
        out.append(("bad", "Иштөө аймагынын сыртында"))
    if not u.get("tg_uid"):
        out.append(("warn", "Telegram туташкан эмес"))
    act = d.get("activity")
    if act is not None and act < 50:
        out.append(("warn", "Активдүүлүк төмөн: %d" % act))
    if d.get("online") and d.get("loc_at") and now() - d["loc_at"] > 300:
        out.append(("bad", "Линияда, бирок 5 мүнөттөн бери GPS келбей жатат"))
    try:
        dev = json.loads(d.get("diag_dev") or "[]") if (d.get("diag_at") or 0) > now() - 3 * 86400 else []
    except ValueError:
        dev = []
    for lvl, t in dev[:8]:
        if lvl in ("bad", "warn") and t and t not in [x[1] for x in out]:
            out.append((lvl, ("📱 " + str(t))[:90]))
    return out


def diag_brief(d, u=None):
    items = driver_diag(d, u)
    return {"bad": sum(1 for x in items if x[0] == "bad"), "warn": sum(1 for x in items if x[0] == "warn"), "items": items}


def set_diag_dev(uid, items):
    clean = []
    for it in (items or [])[:10]:
        if isinstance(it, (list, tuple)) and len(it) == 2 and it[0] in ("bad", "warn"):
            clean.append([it[0], str(it[1])[:80]])
    set_driver(uid, diag_dev=json.dumps(clean, ensure_ascii=False), diag_at=now())
