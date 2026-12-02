# -*- coding: utf-8 -*-
"""
Такси ТАП! сыноолору. Иштетүү: python -m unittest discover tests
"""
import base64
import http.cookiejar
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.parse
import urllib.request

_tmp = tempfile.mkdtemp()
os.environ.update(SQLITE_PATH=os.path.join(_tmp, "t.db"), DATA_DIR=_tmp, DATABASE_URL="",
                  ADMIN_IDS="900", ADMIN_PHONES="0700 111 000", COMMISSION_PCT="10",
                  WEB_DEV_LOGIN="1", SITE_URL="https://taxi.example.kg", SERVICE_AREA="off")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import addrbook  # noqa: E402
import bot       # noqa: E402
import core      # noqa: E402
import dispatch  # noqa: E402
import flow      # noqa: E402
import web       # noqa: E402
import ops       # noqa: E402

KARAKOL = (42.4907, 78.3936)
NEAR = (42.4950, 78.3990)       # ~0.6 км
FAR = (42.5300, 78.4500)        # ~6 км
DEST = (42.4700, 78.4100)
PNG = "data:image/png;base64," + base64.b64encode(
    bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                  "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")).decode()


def make_driver(phone, name, pos=None, balance=0):
    uid = core.phone_uid(phone)
    core.ensure_user(uid, name)
    core.set_user(uid, phone=uid[3:])
    flow.register_driver(uid, name, "Camry", "Ак", "01 123 ABC",
                         {"license": "a.jpg", "techpass": "b.jpg", "car": "c.jpg"})
    flow.admin_driver(uid, "approve")
    if balance:
        core.add_tx(uid, balance, "topup")
    if pos:
        core.driver_location(uid, *pos, live_period=3600)
    return uid


def rider(phone, name="Жүргүнчү"):
    uid = core.phone_uid(phone)
    core.ensure_user(uid, name)
    core.set_user(uid, phone=uid[3:])
    return uid


def order(uid, p=KARAKOL, d=DEST):
    q = core.quote(p[0], p[1], *(d or (None, None)))
    return core.create_ride(uid, q, p[0], p[1], *(d or (None, None)))


def offline_all():
    core.query("UPDATE drivers SET online=0, live_until=NULL, busy_ride=NULL")
    core.query("UPDATE rides SET status='cancelled' WHERE status IN "
               "('searching','accepted','arrived','in_trip')")


class Ride(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        core.init_db()

    def setUp(self):
        offline_all()

    def test_full_ride(self):
        d1 = make_driver("0700 000 001", "Асан", NEAR, 1000)
        make_driver("0700 000 002", "Үсөн", FAR)
        p = rider("0555 000 001", "Айгүл")
        rid = order(p)
        out = dispatch.tick()
        self.assertEqual(core.get_ride(rid)["offered_to"], d1)          # эң жакыны
        self.assertEqual([o["to"] for o in out], [d1])
        self.assertEqual(out[0]["path"], "/driver")
        self.assertIsNone(flow.driver_accept(core.phone_uid("0700 000 002"), rid))  # сунуш ага эмес
        out = flow.driver_accept(d1, rid)
        self.assertEqual(out[0]["to"], p)
        self.assertIn("01 123 ABC", out[0]["text"])
        self.assertIn("Айдоочу келди", flow.driver_step(d1, rid)[0]["text"])
        self.assertEqual(flow.driver_step(d1, rid), [])                 # сапар башталды
        self.assertIn("бүттү", flow.driver_step(d1, rid)[0]["text"])
        price = core.get_ride(rid)["price"]
        one = round(price * 0.01, 2)                                         # салык 1% + камсыздандыруу 1%
        self.assertAlmostEqual(core.get_driver(d1)["balance"], 1000 - int(price * 0.1 + 0.5) - 2 * one, places=2)
        self.assertTrue(core.rate(rid, p, 4))
        self.assertFalse(core.rate(rid, p, 1))
        self.assertEqual(core.get_driver(d1)["rating"], 4.0)

    def test_timeout_moves_to_next(self):
        a = make_driver("0700 000 011", "А", NEAR)
        b = make_driver("0700 000 012", "Б", (42.4920, 78.3950))
        rid = order(rider("0555 000 011"), d=None)
        dispatch.tick()
        first = core.get_ride(rid)["offered_to"]
        self.assertIn(first, (a, b))
        core.query("UPDATE rides SET offered_at=? WHERE id=?", (core.now() - 60, rid))
        dispatch.tick()
        self.assertEqual(core.get_ride(rid)["offered_to"], b if first == a else a)

    def test_no_driver(self):
        p = rider("0555 000 021")
        rid = order(p, p=(40.5283, 72.7985))
        core.query("UPDATE rides SET created_at=? WHERE id=?", (core.now() - 999, rid))
        out = dispatch.tick()
        self.assertEqual(core.get_ride(rid)["status"], "cancelled")
        self.assertEqual(out[0]["to"], p)

    def test_self_order_only_in_test_mode(self):
        d = make_driver("0700 000 051", "Өзү", NEAR)
        rid = order(d)
        dispatch.tick()
        self.assertIsNone(core.get_ride(rid)["offered_to"])
        core.TEST_SELF_ORDER = True
        try:
            dispatch.tick()
            self.assertEqual(core.get_ride(rid)["offered_to"], d)
        finally:
            core.TEST_SELF_ORDER = False

    def test_cancel_notifies_driver(self):
        d = make_driver("0700 000 031", "В", NEAR)
        p = rider("0555 000 031")
        rid = order(p)
        dispatch.tick()
        out = flow.passenger_cancel(p, rid)
        self.assertEqual(out[0]["to"], d)

    def test_bazar_korgon(self):
        self.assertEqual(core.city_of(41.0400, 72.7500), "Базар-Коргон")
        q = core.quote(41.0400, 72.7500, 41.0250, 72.7350)
        self.assertEqual(q["tariff"]["base"], 10)
        self.assertTrue(60 <= q["price"] <= 150)
        # Яндекс: 64 · 82 · 118 сом → биздики арзаныраак
        t = core.get_tariff("Базар-Коргон")
        self.assertEqual([core.price_of(t, 2.5, 9), core.price_of(t, 2.6, 11), core.price_of(t, 6, 12)],
                         [60, 70, 110])

    def test_quote(self):
        q = core.quote(*KARAKOL, *DEST)
        self.assertEqual(q["city"], "Каракол")
        self.assertEqual(q["price"] % 10, 0)
        self.assertIsNone(core.quote(41.0, 78.0)["city"])


class Area(unittest.TestCase):
    def setUp(self):
        core.AREA_ON = True
        core._area.update(geojson=None, source="bbox")

    def tearDown(self):
        core.AREA_ON = False

    def test_bbox_fallback(self):
        self.assertTrue(core.in_area(41.0377, 72.7470))           # Базар-Коргон
        self.assertTrue(core.in_area(41.33, 72.94))                # Арстанбап
        self.assertFalse(core.in_area(40.5283, 72.7985))           # Ош
        self.assertFalse(core.in_area(42.8746, 74.5698))           # Бишкек
        self.assertEqual(core.city_of(41.04, 72.75), "Базар-Коргон")
        self.assertIsNone(core.quote(42.8746, 74.5698, 42.88, 74.58)["city"])

    def test_polygon(self):
        core._area["geojson"] = {"type": "MultiPolygon", "coordinates": [
            [[[72.6, 41.0], [72.9, 41.0], [72.9, 41.1], [72.6, 41.1], [72.6, 41.0]]]]}
        self.assertTrue(core.in_area(41.05, 72.75))
        self.assertFalse(core.in_area(41.2, 72.75))
        info = core.area_info()
        self.assertEqual(info["bbox"], [41.0, 72.6, 41.1, 72.9])
        self.assertEqual(info["center"], list(core.CITIES["Базар-Коргон"]))
        self.assertEqual([t["city"] for t in core.all_tariffs()], ["Базар-Коргон"])
        self.assertIn("Манас", core.CITIES)
        self.assertNotIn("Жалал-Абад", core.CITIES)


class CustomArea(unittest.TestCase):
    def setUp(self):
        core.AREA_ON = True
        core._area.update(geojson=None, source="bbox")

    def tearDown(self):
        core.reset_area()
        core.AREA_ON = False

    def test_draw_and_reset(self):
        self.assertFalse(core.set_custom_area([[41.0, 72.7], [41.1, 72.8]]))        # 2 чекит аз
        self.assertFalse(core.set_custom_area([[55.0, 37.0], [55.1, 37.1], [55.2, 37.0]]))  # Москва
        self.assertTrue(core.set_custom_area([[41.10, 72.65], [41.10, 72.85], [40.98, 72.85], [40.98, 72.65]]))
        self.assertEqual(core.area_info()["source"], "custom")
        self.assertTrue(core.in_area(41.04, 72.75))
        self.assertFalse(core.in_area(41.33, 72.94))                                # Арстанбап сыртта
        core._area.update(geojson=None)
        core.load_area(fetch=False)                                                 # файлдан окуйт
        self.assertEqual(core.area_info()["source"], "custom")
        core.reset_area()
        self.assertNotEqual(core.area_info()["source"], "custom")


class Finance(unittest.TestCase):
    def setUp(self):
        core.init_db()
        offline_all()

    def tearDown(self):
        core.query("DELETE FROM settings")
        core._settings_cache.clear()

    def test_free_until_then_percent(self):
        self.assertFalse(core.set_finance_config(50))                     # 30%дан ашык болбойт
        self.assertFalse(core.set_finance_config(5, "31.12.2026"))         # туура эмес күн
        self.assertTrue(core.set_finance_config(5, "2099-01-01"))
        self.assertEqual(core.commission_pct(), 0)
        self.assertIn("Бекер", core.finance_mode_text())
        core.set_finance_config(5, "2020-01-01")                          # мөөнөт өткөн
        self.assertEqual(core.commission_pct(), 5)
        self.assertEqual(core.finance_mode_text(), "Ар бир сапардан 5%")

    def test_income_and_cabinet(self):
        core.set_finance_config(7)
        d = make_driver("0700 000 061", "Каржы", NEAR, 1000)
        rid = order(rider("0555 000 061"))
        dispatch.tick()
        flow.driver_accept(d, rid)
        for _ in range(3):
            flow.driver_step(d, rid)
        price = core.get_ride(rid)["price"]
        me = core.driver_finance(d)
        self.assertEqual(me["today"]["rides"], 1)
        self.assertEqual(me["month"]["gross"], int(price))
        self.assertEqual(me["today"]["fee"], int(price * 0.07 + 0.5))
        a = core.admin_finance()
        self.assertGreaterEqual(a["totals"]["today"]["commission"], int(price * 0.07 + 0.5))
        self.assertEqual(len(a["months"]), 6)
        self.assertIn(d, [x["uid"] for x in a["drivers"]])

    def test_low_balance_notice(self):
        core.set_finance_config(10, None, 50)
        d = make_driver("0700 000 062", "Аз", NEAR, 55)
        rid = order(rider("0555 000 062"))
        dispatch.tick()
        flow.driver_accept(d, rid)
        flow.driver_step(d, rid); flow.driver_step(d, rid)
        out = flow.driver_step(d, rid)
        self.assertIn(d, [o["to"] for o in out])                          # «баланс аз» кабары
        self.assertFalse(core.is_available(core.get_driver(d)))


class Ops(unittest.TestCase):
    def test_backup_restore(self):
        core.init_db()
        make_driver("0700 000 081", "Көчүрмө", NEAR, 300)
        path = ops.backup()
        self.assertTrue(path.endswith(".json.gz"))
        import gzip as _gz
        data = json.load(_gz.open(path, "rt", encoding="utf-8"))
        self.assertNotIn("web_sessions", data["tables"])                      # токендер кирбейт
        self.assertTrue(any(d["uid"] == "ph:+996700000081" for d in data["tables"]["drivers"]))
        # бош базага кайтаруу
        old = core.SQLITE_PATH
        core.SQLITE_PATH = os.path.join(_tmp, "restore.db"); core._drop()
        try:
            ops.restore(path)
            self.assertEqual(core.get_driver("ph:+996700000081")["balance"], 300)
        finally:
            core._drop(); core.SQLITE_PATH = old

    def test_error_alert_rate_limited(self):
        sent = []
        ops.send_text = lambda tg, text: sent.append((tg, text))
        try:
            for _ in range(3):
                try:
                    1 / 0
                except ZeroDivisionError:
                    ops.report_error("сыноо")
            self.assertEqual(len(sent), len(core.admins()))                    # бир жолу гана
            self.assertIn("ZeroDivisionError", sent[0][1])
        finally:
            ops.send_text = None


class Features(unittest.TestCase):
    def setUp(self):
        core.init_db(); offline_all()
        core.query("DELETE FROM settings"); core._settings_cache.clear()

    def tearDown(self):
        core.query("DELETE FROM settings"); core._settings_cache.clear()

    def test_classes_price_and_dispatch(self):
        q = core.quote(*KARAKOL, *DEST)
        self.assertEqual(q["cls"], "econom")
        self.assertNotIn("comfort", q["prices"])                         # демейки өчүк
        self.assertEqual(core.quote(*KARAKOL, *DEST, cls="comfort")["cls"], "econom")
        self.assertTrue(core.set_class_config({"comfort": {"k": 1.3, "on": True}}))
        core._settings_cache.clear()
        q = core.quote(*KARAKOL, *DEST)
        self.assertGreater(q["prices"]["comfort"], q["prices"]["econom"])
        self.assertNotIn("minivan", q["prices"])
        off = {c: {"k": 1, "on": False} for c in core.CLASSES}
        self.assertFalse(core.set_class_config(off))                       # баары өчпөйт
        self.assertTrue(core.set_class_config(dict(off, delivery={"k": 1, "on": True})))
        core._settings_cache.clear()
        self.assertEqual(core.quote(*KARAKOL, *DEST)["cls"], "delivery")     # эконом өчүк
        core.set_class_config({"comfort": {"k": 1.3, "on": True}}); core._settings_cache.clear()
        p = rider("0555 000 071")
        e = make_driver("0700 000 071", "Эконом", NEAR, 0)
        c = make_driver("0700 000 072", "Комфорт", (42.4975, 78.4020), 0)
        core.set_driver(c, classes="econom,comfort")
        qc = core.quote(*KARAKOL, *DEST, cls="comfort")
        rid = core.create_ride(p, qc, *KARAKOL, *DEST)
        self.assertEqual(core.get_ride(rid)["cls"], "comfort")
        dispatch.tick()
        self.assertEqual(core.get_ride(rid)["offered_to"], c)          # эконом айдоочуга барбайт
        core.cancel(rid, p)
        rid2 = order(p)                                                  # эконом: жакыны
        dispatch.tick()
        self.assertEqual(core.get_ride(rid2)["offered_to"], e)
        core.cancel(rid2, p)

    def test_wait_fee_chat_rating(self):
        p = rider("0555 000 073")
        d = make_driver("0700 000 073", "Күтүү", NEAR, 0)
        rid = order(p)
        dispatch.tick(); flow.driver_accept(d, rid); flow.driver_step(d, rid)       # келди
        price0 = core.get_ride(rid)["price"]
        core.query("UPDATE rides SET arrived_at=? WHERE id=?", (core.now() - 5 * 60 - 10, rid))
        self.assertEqual(core.wait_fee_for(core.get_ride(rid)), 9)                # 3 акысыз, 3 мүн × 3 с
        outs = flow.send_message(p, rid, "<b>Чыгып жатам</b>")
        self.assertEqual(outs[0]["to"], d)
        self.assertIn("&lt;b&gt;", outs[0]["text"])
        self.assertEqual(len(web.driver_state(d)["ride"]["msgs"]), 1)
        self.assertIsNone(flow.send_message(rider("0555 000 074"), rid, "бөтөн"))
        flow.driver_step(d, rid)                                                    # жолго
        r = core.get_ride(rid)
        self.assertEqual((r["wait_fee"], r["price"]), (9, price0 + 9))
        flow.driver_step(d, rid)
        self.assertTrue(core.rate_passenger(rid, d, 4))
        self.assertFalse(core.rate_passenger(rid, d, 5))
        self.assertEqual(core.get_user(p)["p_rating"], 4)
        self.assertIsNone(flow.send_message(p, rid, "бүттү"))

    def test_chain_order(self):
        p1, p2 = rider("0555 000 075"), rider("0555 000 076")
        d = make_driver("0700 000 075", "Чынжыр", NEAR, 0)
        rid = order(p1, KARAKOL, DEST)
        dispatch.tick(); flow.driver_accept(d, rid)
        flow.driver_step(d, rid); flow.driver_step(d, rid)                          # сапарда
        core.driver_location(d, DEST[0] + 0.005, DEST[1], live_period=3600)          # аягына жакын
        rid2 = order(p2, (DEST[0] + 0.004, DEST[1] + 0.004), KARAKOL)
        dispatch.tick()
        self.assertEqual(core.get_ride(rid2)["offered_to"], d)
        self.assertTrue(web.driver_state(d)["offer"]["chained"])
        flow.driver_accept(d, rid2)
        dr = core.get_driver(d)
        self.assertEqual((dr["busy_ride"], dr["next_ride"]), (rid, rid2))
        self.assertTrue(web.ride_view(core.get_ride(rid2))["chained"])
        self.assertIsNone(flow.driver_step(d, rid2))                                  # азырынча болбойт
        flow.driver_step(d, rid)                                                     # биринчиси бүттү
        dr = core.get_driver(d)
        self.assertEqual((dr["busy_ride"], dr["next_ride"]), (rid2, None))
        self.assertEqual(flow.driver_step(d, rid2)[0]["to"], p2)                     # келди

    def test_away_reminder(self):
        p = rider("0555 000 079")
        d = make_driver("0700 000 079", "Качкын", NEAR, 0)
        rid = order(p, KARAKOL, DEST)
        dispatch.tick(); flow.driver_accept(d, rid)
        core.driver_seen(d)
        self.assertEqual(core.away_drivers(), [])
        core.query("UPDATE drivers SET seen_at=? WHERE uid=?", (core.now() - 90, d))
        outs = [o for o in dispatch.tick() if o["to"] == d]
        self.assertEqual(len(outs), 1)
        self.assertIn("кайтыңыз", outs[0]["text"])
        self.assertFalse([o for o in dispatch.tick() if o["to"] == d])          # бир гана жолу
        self.assertGreaterEqual(core.away_min(d), 1)
        flow.driver_step(d, rid)                                                  # келди → жаңы этап
        self.assertEqual(len([o for o in dispatch.tick() if o["to"] == d]), 1)
        flow.driver_step(d, rid)                                                  # сапарда — эскертпейт
        core.query("UPDATE drivers SET away_note=NULL WHERE uid=?", (d,))
        self.assertFalse([o for o in dispatch.tick() if o["to"] == d])
        flow.driver_step(d, rid)

    def test_home_mode_places_share(self):
        p = rider("0555 000 077")
        d = make_driver("0700 000 077", "Үй", NEAR, 0)
        self.assertFalse(core.set_home_mode(d, True))                               # үй белгиленген эмес
        core.set_driver(d, home_lat=DEST[0], home_lon=DEST[1])
        self.assertTrue(core.set_home_mode(d, True))
        rid = order(p, KARAKOL, FAR)                                                 # үйдөн тескери
        dispatch.tick()
        self.assertIsNone(core.get_ride(rid)["offered_to"])
        core.cancel(rid, p)
        rid = order(p, KARAKOL, DEST)                                                # үйгө карай
        dispatch.tick()
        self.assertEqual(core.get_ride(rid)["offered_to"], d)
        flow.driver_accept(d, rid)
        tok = core.share_token(rid)
        self.assertEqual(core.share_token(rid), tok)
        tv = web.track_view(core.ride_by_share(tok))
        self.assertNotIn("phone", json.dumps(tv))
        for _ in range(3):
            flow.driver_step(d, rid)
        self.assertFalse(core.get_driver(d)["home_on"])                              # үйгө жетти
        self.assertTrue(core.set_home_mode(d, True))
        self.assertFalse(core.set_home_mode(d, True))                                # күнүнө 2 жолу
        core.set_driver(d, home_on=0)
        core.set_place(p, "home", 42.49, 78.39, "Үй")
        core.query("UPDATE rides SET d_addr='Базар' WHERE id=?", (rid,))
        pl = core.get_places(p)
        self.assertEqual(pl["home"]["name"], "Үй")
        self.assertEqual(pl["recent"][0]["name"], "Базар")
        core.set_place(p, "home")
        self.assertIsNone(core.get_places(p)["home"])


class AddrBook(unittest.TestCase):
    def setUp(self):
        core.init_db()
        core.query("DELETE FROM addresses"); addrbook._reset()

    def test_parse_merge_search(self):
        data = {"elements": [
            {"type": "node", "id": 1, "lat": 42.49, "lon": 78.39, "tags": {"place": "town", "name": "Каракол"}},
            {"type": "node", "id": 2, "lat": 42.53, "lon": 78.45, "tags": {"place": "village", "name": "Ак-Суу"}},
            {"type": "way", "id": 10, "center": {"lat": 42.490, "lon": 78.390}, "tags": {"highway": "residential", "name": "Юбилейная улица"}},
            {"type": "way", "id": 11, "center": {"lat": 42.492, "lon": 78.392}, "tags": {"highway": "residential", "name": "Юбилейная улица"}},
            {"type": "way", "id": 12, "center": {"lat": 42.530, "lon": 78.450}, "tags": {"highway": "residential", "name": "Юбилейная улица"}},
            {"type": "way", "id": 13, "center": {"lat": 42.495, "lon": 78.395}, "tags": {"amenity": "marketplace", "name": "Борбордук базар"}},
            {"type": "node", "id": 14, "lat": 42.494, "lon": 78.396, "tags": {"amenity": "school", "name": "№1 мектеп"}},
            {"type": "node", "id": 15, "lat": 42.494, "lon": 78.396, "tags": {"amenity": "bench"}},
        ]}
        items = addrbook.parse_overpass(data)
        streets = [x for x in items if x["kind"] == "street"]
        self.assertEqual(len(streets), 2)                          # бир шаарда бириктирилди, Ак-Суудагысы өзүнчө
        self.assertEqual(streets[0]["name"], "Юбилейная көчөсү")
        self.assertEqual({x["area"] for x in streets}, {"Каракол", "Ак-Суу"})
        self.assertEqual(addrbook.merge(items), len(items))
        self.assertEqual(addrbook.merge(items), 0)                  # кайталанбайт
        r = addrbook.search("баз")
        self.assertEqual(r[0]["name"], "Борбордук базар"); self.assertEqual(r[0]["icon"], "🛒")
        self.assertEqual(addrbook.search("юбилейн")[0]["kind"], "street")
        near = addrbook.search("юбилейная", near=(42.53, 78.45))
        self.assertEqual(near[0]["area"], "Ак-Суу")                  # жакыны биринчи
        self.assertTrue(addrbook.search("мектеп"))
        self.assertEqual(addrbook.search("кочосу"), [])             # «көчөсү» өзү издөөгө кирбейт
        # админ: кошуу, башка аты, жашыруу
        aid = addrbook.save("Нурбек ресторан", "food", 42.491, 78.391, aliases="нурбек, той кана")
        self.assertEqual(addrbook.search("той")[0]["id"], aid)
        addrbook.set_hidden(aid, True)
        self.assertEqual(addrbook.search("нурбек"), [])
        self.assertIsNone(addrbook.save("", "food", 42.49, 78.39))
        self.assertEqual(addrbook.count()["hidden"], 1)

    def test_dgis_parse(self):
        data = {"meta": {"code": 200}, "result": {"items": [
            {"name": "Нурбек", "address_name": "Текебаева, 21", "full_name": "Базар-Коргон, Нурбек", "point": {"lat": 42.49, "lon": 78.39}},
            {"name": "Жок жер"}]}}
        r = addrbook._dgis_parse(data)
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["area"], "Текебаева, 21 · 2ГИС")
        self.assertEqual(addrbook.dgis_search("нурбек"), [])          # ачкыч жок — сурабайт

    def test_reverse_and_popular(self):
        old = addrbook.DGIS_KEY; addrbook.DGIS_KEY = ""
        try:
            addrbook.save("Борбордук базар", "market", 41.0400, 72.7460)
            addrbook.save("Райондук оорукана", "health", 41.0500, 72.7600)
            addrbook._rev_cache.clear()
            r = addrbook.reverse(41.0405, 72.7462)                  # ~60 м
            self.assertEqual(r["near"], "Борбордук базар")
            self.assertIsNone(addrbook.reverse(41.0700, 72.7900)["near"])
            addrbook._pop_cache["t"] = 0
            names = [x["name"] for x in addrbook.popular()]
            self.assertEqual(names[:2], ["Борбордук базар", "Райондук оорукана"])
        finally:
            addrbook.DGIS_KEY = old

    def test_suggest_and_seed(self):
        # жүргүнчү сунуштады — азырынча көрүнбөйт
        a1 = addrbook.suggest("Нурбек той-кана", 42.4910, 78.3910, by="ph:1", weight=1)
        self.assertEqual(addrbook.search("нурбек"), [])
        self.assertEqual(addrbook.suggest("нурбек той кана", 42.4911, 78.3911, by="ph:1"), a1)   # ошол эле адам
        self.assertEqual(addrbook.count()["pending"], 1)
        addrbook.suggest("Нурбек той-кана", 42.4912, 78.3912, by="dr:2", weight=2)               # айдоочу: 1+2=3
        self.assertEqual(addrbook.search("нурбек")[0]["id"], a1)
        # админ ырастайт
        a2 = addrbook.suggest("Ак-Тилек дүкөнү", 42.4920, 78.3920, by="ph:3")
        addrbook.approve(a2)
        self.assertTrue(addrbook.search("тилек"))
        # интернеттен аттар: жери болжолдуу, кайталанбайт
        n = addrbook.seed_web()
        self.assertGreater(n, 10)
        self.assertEqual(addrbook.seed_web(), 0)
        r = addrbook.search("текебаев")
        self.assertTrue(any(x["approx"] for x in r))
        self.assertGreater(addrbook.count()["approx"], 10)
        # жүргүнчү ошол аттуу жерди картадан белгилесе — жери такталат
        cid = addrbook.suggest("Борбордук базар", 42.4950, 78.3950, by="ph:5")
        row = core.query("SELECT * FROM addresses WHERE id=?", (cid,), "one")
        self.assertEqual((row["approx"], round(row["lat"], 3)), (0, 42.495))


class DestOut(unittest.TestCase):
    def test_intercity_refused(self):
        core.init_db()
        old = core.AREA_ON
        core.AREA_ON = True
        try:
            core.set_custom_area([[41.10, 72.65], [41.10, 72.85], [40.95, 72.85], [40.95, 72.65]])
            bk = (41.0377, 72.7470)
            self.assertTrue(core.quote(*bk, 40.5283, 72.7985).get("dest_out"))   # Ош
            q = core.quote(*bk, 41.03, 72.74)
            self.assertFalse(q.get("dest_out")); self.assertTrue(q["price"])
            # айдоочу аймактан сырткары (Манас) — заказ берилбейт, сайтта эскертүү
            offline_all()
            d = make_driver("0700 000 091", "Манаста", (40.9333, 73.0000), 0)
            self.assertFalse(web.driver_state(d)["in_area"])
            p = rider("0555 000 091")
            rid = core.create_ride(p, q, *bk, 41.03, 72.74)
            r = core.get_ride(rid)
            self.assertEqual(dispatch.candidates(r, 100), [])
            core.driver_location(d, 41.036, 72.746, live_period=3600)
            self.assertTrue(web.driver_state(d)["in_area"])
            self.assertEqual(len(dispatch.candidates(core.get_ride(rid), 100)), 1)
            core.cancel(rid, p)
            # сыртта 1 сааттан ашык линияда турса — өзү офлайн болот
            core.driver_location(d, 40.9333, 73.0000, live_period=60)
            self.assertTrue(core.get_driver(d)["out_since"])
            self.assertEqual(core.auto_offline_out(), [])
            core.set_driver(d, out_since=core.now() - core.OUT_MAX_SEC - 5)
            self.assertEqual(core.auto_offline_out(), [d])
            self.assertFalse(core.get_driver(d)["online"])
            core.driver_location(d, 41.036, 72.746, live_period=60)
            self.assertIsNone(core.get_driver(d)["out_since"])
        finally:
            core.reset_area(); core.AREA_ON = old

class Promo(unittest.TestCase):
    def setUp(self):
        core.init_db(); offline_all()
        core.query("DELETE FROM promos")

    def test_first_ride_discount_paid_to_driver(self):
        self.assertFalse(core.save_promo("AB", 50))                        # кыска
        self.assertTrue(core.save_promo("тап50", 50, first_only=True, max_uses=2, expires="2099-01-01"))
        p = rider("0555 000 091")
        self.assertEqual(core.check_promo("ТАП50", p, 150), (50.0, None))
        self.assertEqual(core.check_promo("tap50", p, 150)[1], "Мындай промокод жок")
        self.assertEqual(core.check_promo("ТАП50", p, 40)[0], 30)           # кеминде 10 сом төлөйт
        d = make_driver("0700 000 091", "Промо", NEAR, 0)
        q = core.quote(*KARAKOL, *DEST)
        rid = core.create_ride(p, q, *KARAKOL, *DEST, promo="ТАП50", discount=50)
        self.assertEqual(core.check_promo("ТАП50", p)[1], "Бул промокодду колдонуп койгонсуз")
        dispatch.tick(); flow.driver_accept(d, rid)
        for _ in range(3):
            flow.driver_step(d, rid)
        fee = int(q["price"] * 0.10 + 0.5)                                    # COMMISSION_PCT=10
        one = round(q["price"] * 0.01, 2)                                      # салык 1% + камсыздандыруу 1%
        self.assertAlmostEqual(core.get_driver(d)["balance"], 50 - fee - 2 * one, places=2)  # +50 промо, −комиссия, −салык, −камсыздандыруу
        self.assertEqual(web.ride_view(core.get_ride(rid))["pay"], q["price"] - 50)
        p2 = rider("0555 000 092")
        self.assertIsNone(core.check_promo("ТАП50", p2)[1])
        p3 = rider("0555 000 093")
        core.create_ride(p2, q, *KARAKOL, *DEST, promo="ТАП50", discount=50)
        self.assertEqual(core.check_promo("ТАП50", p3)[1], "Промокоддун саны бүттү")
        self.assertEqual(core.check_promo("ТАП50", p, 150)[1], "Бул промокодду колдонуп койгонсуз")
        self.assertEqual(core.list_promos()[0]["spent"], 50)


class Scheduled(unittest.TestCase):
    def setUp(self):
        core.init_db(); offline_all()

    def test_scheduled_then_activates(self):
        p = rider("0555 000 081")
        d = make_driver("0700 000 081", "Алдын", NEAR, 0)
        q = core.quote(*KARAKOL, *DEST)
        rid = core.create_ride(p, q, *KARAKOL, *DEST, scheduled_at=core.now() + 3600)
        self.assertEqual(core.get_ride(rid)["status"], "scheduled")
        self.assertEqual(core.active_ride_of(p)["id"], rid)
        dispatch.tick()
        self.assertEqual(core.get_ride(rid)["status"], "scheduled")       # азырынча эрте
        core.query("UPDATE rides SET scheduled_at=? WHERE id=?", (core.now() + 300, rid))
        out = dispatch.tick()
        self.assertEqual(core.get_ride(rid)["status"], "searching")
        self.assertTrue(any(o["to"] == p for o in out))
        self.assertEqual(core.get_ride(rid)["offered_to"], d)

    def test_cancel_scheduled_and_lost(self):
        p = rider("0555 000 082")
        q = core.quote(*KARAKOL, *DEST)
        rid = core.create_ride(p, q, *KARAKOL, *DEST, scheduled_at=core.now() + 7200)
        self.assertTrue(core.cancel(rid, "passenger"))
        self.assertEqual(core.get_ride(rid)["status"], "cancelled")
        rid2 = core.create_ride(p, q, *KARAKOL, *DEST)
        core.query("UPDATE rides SET status='cancelled', cancel_by='system' WHERE id=?", (rid2,))
        self.assertIn(rid2, [x["id"] for x in core.lost_orders(7)])
        self.assertNotIn(rid, [x["id"] for x in core.lost_orders(7)])


class Accounts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        core.init_db()

    def test_phone_uid(self):
        self.assertEqual(core.phone_uid("0555 111 222"), "ph:+996555111222")
        self.assertEqual(core.phone_uid("+996 555 111 222"), "ph:+996555111222")
        self.assertIsNone(core.phone_uid("123"))

    def test_verify_links_telegram(self):
        tok = core.web_session_new("0700 999 888", "Жаңыл")
        self.assertIsNone(core.web_session_verify(tok, "+996700000000", "tg:5"))
        uid = core.web_session_verify(tok, "996700999888", "tg:5")
        self.assertEqual(uid, "ph:+996700999888")
        self.assertEqual(core.tg_of(uid), "tg:5")
        core.set_user(uid, notify=0)
        self.assertIsNone(core.tg_of(uid))

    def test_admin_gate(self):
        tok = core.web_session_new("0700 222 333", "", "admin")
        self.assertIsNone(core.web_session_verify(tok, None, "tg:6"))      # админ эмес
        tok = core.web_session_new("0700 222 333", "", "admin")
        self.assertEqual(core.web_session_verify(tok, None, "tg:900"), "ph:+996700222333")  # ADMIN_IDS
        tok = core.web_session_new("0700 111 000", "", "admin")
        self.assertTrue(core.is_admin(core.web_session_verify(tok)))        # ADMIN_PHONES

    def test_topup_once(self):
        d = make_driver("0700 000 041", "Г")
        before = core.get_driver(d)["balance"]
        outs = flow.request_topup(d, 500, "x.jpg")
        self.assertTrue(all(o["path"] == "/admin" for o in outs))
        tx = core.query("SELECT id FROM balance_tx WHERE driver=? AND status='pending'", (d,), "one")["id"]
        self.assertEqual(flow.admin_topup("ph:+996700111000", tx, 500)[0]["to"], d)
        self.assertIsNone(flow.admin_topup("ph:+996700111000", tx, 500))
        self.assertEqual(core.get_driver(d)["balance"], before + 500)

    def test_upload_safe(self):
        name = core.save_upload(PNG)
        self.assertTrue(core.upload_path(name))
        self.assertIsNone(core.upload_path("../t.db"))
        self.assertIsNone(core.save_upload("data:text/html;base64,PGI+"))


class Bot(unittest.TestCase):
    def setUp(self):
        core.init_db()
        self.sent = []
        bot.API = "x"
        bot.api = lambda m, **p: self.sent.append((m, p)) or {"ok": True}

    def test_verify_and_notify(self):
        tok = core.web_session_new("0555 777 000", "Бакыт")
        bot.handle_update({"message": {"chat": {"id": 70, "type": "private"}, "from": {"id": 70},
                                       "text": "/start web_" + tok}})
        self.assertTrue(self.sent[-1][1]["reply_markup"]["keyboard"][0][0]["request_contact"])
        bot.handle_update({"message": {"chat": {"id": 70, "type": "private"}, "from": {"id": 70},
                                       "contact": {"user_id": 70, "phone_number": "996555777000"}}})
        texts = [x[1].get("text", "") for x in self.sent]
        self.assertTrue(any("ырасталды" in t for t in texts))
        back = [x[1] for x in self.sent if "Сайтка кайтуу" in x[1].get("text", "")]
        if (core.SITE_URL or "").startswith("https://"):
            self.assertEqual(back[0]["reply_markup"]["inline_keyboard"][0][0]["url"], core.SITE_URL + "/")
        uid = "ph:+996555777000"
        self.assertEqual(core.get_user(uid)["tg_uid"], "tg:70")
        self.sent.clear()
        bot.deliver([{"to": uid, "text": "салам", "path": "/"}])
        self.assertEqual(self.sent[0][1]["chat_id"], "70")
        self.assertEqual(self.sent[0][1]["reply_markup"]["inline_keyboard"][0][0]["url"],
                         "https://taxi.example.kg/")
        bot.handle_update({"callback_query": {"id": "c", "from": {"id": 70}, "data": "notify:0",
                                              "message": {"chat": {"id": 70}, "message_id": 1}}})
        self.sent.clear()
        bot.deliver([{"to": uid, "text": "салам"}])
        self.assertEqual(self.sent, [])

    def test_foreign_contact_rejected(self):
        tok = core.web_session_new("0555 777 111", "")
        bot.handle_update({"message": {"chat": {"id": 71, "type": "private"}, "from": {"id": 71},
                                       "text": "/start web_" + tok}})
        bot.handle_update({"message": {"chat": {"id": 71, "type": "private"}, "from": {"id": 71},
                                       "contact": {"user_id": 99, "phone_number": "996555777111"}}})
        self.assertFalse(core.web_session(tok)["verified"])


class Http(unittest.TestCase):
    """Сайттын API'си чыныгы HTTP аркылуу: каттоо → ырастоо → линия → заказ."""

    @classmethod
    def setUpClass(cls):
        core.init_db()
        offline_all()
        cls.srv = web.start(0)
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def client(self):
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

        def call(path, body=None):
            req = urllib.request.Request(self.base + path, data=None if body is None else
                                         json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                return json.loads(op.open(req).read())
            except urllib.error.HTTPError as e:
                return json.loads(e.read())
        call.raw = lambda path: op.open(self.base + path)
        return call

    def test_driver_journey(self):
        offline_all()
        drv, adm, pas = self.client(), self.client(), self.client()
        self.assertEqual(drv("/api/login", {"phone": "0700 444 555", "kind": "driver"})["error"], "terms")
        self.assertTrue(drv("/api/login", {"phone": "0700 444 555", "name": "Нурбек", "kind": "driver", "agree": True})["auth"])
        self.assertTrue(core.get_user("ph:+996700444555")["terms_at"])
        st = drv("/api/d/state")
        self.assertIsNone(st["status"])
        self.assertEqual(drv("/api/d/register", {"name": "Нурбек", "model": "Fit", "color": "Боз",
                                                 "plate": "01 777 kga", "license": PNG})["error"], "doc_techpass")
        reg = {"name": "Нурбек", "model": "Fit", "color": "Боз", "plate": "01 777 kga",
               "license": PNG, "techpass": PNG, "car": PNG}
        self.assertEqual(drv("/api/d/register", reg)["error"], "doc_selfie")
        reg["selfie"] = PNG
        self.assertEqual(drv("/api/d/register", reg)["error"], "lic_date")
        self.assertEqual(drv("/api/d/register", dict(reg, lic_until="2020-01-01"))["error"], "lic_expired")
        st = drv("/api/d/register", dict(reg, lic_until="2035-05-01"))
        self.assertEqual(st["lic_until"], "2035-05-01")
        self.assertEqual(st["status"], "pending")
        self.assertEqual(drv("/api/d/online", {"on": True, "p": list(NEAR)})["error"], "not_active")
        # админ
        self.assertEqual(adm("/api/login", {"phone": "0700 123 123", "kind": "admin"})["error"], "not_admin")
        self.assertTrue(adm("/api/login", {"phone": "0700 111 000", "kind": "admin"})["auth"])
        ov = adm("/api/a/overview")
        pend = [d for d in ov["pending_drivers"] if d["name"] == "Нурбек"][0]
        ds = [d for d in adm("/api/a/drivers")["drivers"] if d["uid"] == pend["uid"]][0]
        with self.assertRaises(urllib.error.HTTPError):                    # кирбеген адам көрбөйт
            urllib.request.urlopen(self.base + "/api/a/file?n=" + ds["doc_license"])
        self.assertEqual(adm.raw("/api/a/file?n=" + ds["doc_license"]).headers["Content-Type"],
                         "image/png")
        self.assertEqual(drv("/api/a/overview")["error"], "auth")          # айдоочу админ эмес
        adm("/api/a/driver", {"uid": pend["uid"], "action": "approve"})
        # аймак: админ тартат, айдоочу тарта албайт
        pts = [[41.10, 72.65], [41.10, 72.85], [40.98, 72.85], [40.98, 72.65]]
        self.assertEqual(drv("/api/a/area", {"points": pts})["error"], "auth")
        self.assertEqual(adm("/api/a/area", {"points": pts})["source"], "custom")
        self.assertEqual(adm("/api/a/area", {"points": pts[:2]})["error"], "bad_points")
        adm("/api/a/area", {"reset": True})
        # диспетчер: телефон заказ
        r = adm("/api/a/order", {"phone": "0555 999 000", "name": "Чалган эже", "note": "базардын жанында",
                                 "p": list(KARAKOL), "d": list(DEST)})
        self.assertEqual(r["ride"]["status"], "searching")
        self.assertEqual(adm("/api/a/order", {"phone": "0555 999 002", "p": list(KARAKOL)})["error"], "need_dest")
        self.assertEqual(adm("/api/a/order", {"phone": "0555 999 000", "p": list(KARAKOL), "d": list(DEST)})["error"], "have_active")
        self.assertEqual(drv("/api/a/order", {"phone": "0555 999 001", "p": list(KARAKOL)})["error"], "auth")
        ov = adm("/api/a/overview")
        self.assertTrue(any(x["source"] == "phone" and x["note"] == "базардын жанында" for x in ov["rides"]))
        dispatch.tick()
        st = drv("/api/d/state")
        if st["offer"]:
            self.assertEqual(st["offer"]["note"], "базардын жанында")
        adm("/api/a/cancel", {"id": r["ride"]["id"]})
        # каржы: админ гана өзгөртөт
        self.assertEqual(drv("/api/a/finance", {"percent": 1})["error"], "auth")
        self.assertEqual(adm("/api/a/finance", {"percent": 5, "free_until": "2099-01-01"})["pct_now"], 0)
        self.assertIn("Бекер", drv("/api/d/state")["tariff"])
        adm("/api/a/finance", {"percent": 10})
        # линия, заказ
        self.assertTrue(drv("/api/d/online", {"on": True, "p": list(NEAR)})["online"])
        pas("/api/login", {"phone": "0555 444 555", "name": "Айгүл", "agree": True})
        self.assertEqual(pas("/api/order", {"p": list(KARAKOL)}).get("error"), "need_dest")    # багытсыз болбойт
        addrbook.save("Борбордук базар", "market", 42.495, 78.395)
        self.assertEqual(pas("/api/addr?q=" + urllib.parse.quote("базар"))["items"][0]["name"], "Борбордук базар")
        self.assertEqual(pas("/api/order", {"p": list(KARAKOL), "d": list(DEST)})["ride"]["status"], "searching")
        dispatch.tick()
        st = drv("/api/d/state")
        self.assertTrue(st["offer"])
        st = drv("/api/d/accept", {"id": st["offer"]["id"]})
        self.assertEqual(st["ride"]["status"], "accepted")
        self.assertEqual(pas("/api/ride")["ride"]["driver"]["plate"], "01KG777KGA")
        for _ in range(3):
            st = drv("/api/d/step", {"id": st["ride"]["id"]})
        self.assertIsNone(st["ride"])
        self.assertEqual(st["today"]["rides"], 1)
        # толуктоо
        st = drv("/api/d/topup", {"amount": 300, "proof": PNG})
        self.assertTrue(st["pending_topup"])
        tx = adm("/api/a/overview")["pending_topups"][0]
        self.assertEqual(tx["claimed"], 300)
        adm("/api/a/topup", {"id": tx["id"], "amount": 300})
        self.assertFalse(drv("/api/d/state")["pending_topup"])


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)


class Routing(unittest.TestCase):
    def test_osrm_parsed_and_cached(self):
        calls = []

        class R:
            def __init__(self, b): self.b = b
            def read(self): return self.b
            def __enter__(self): return self
            def __exit__(self, *a): pass
        body = json.dumps({"routes": [{"distance": 4200, "duration": 600,
                                       "geometry": {"coordinates": [[78.39, 42.49], [78.40, 42.48], [78.41, 42.47]]}}]}).encode()
        orig = urllib.request.urlopen
        urllib.request.urlopen = lambda url, timeout=0: calls.append(url) or R(body)
        try:
            rt = core.route(42.49, 78.39, 42.47, 78.41)
            core.route(42.49, 78.39, 42.47, 78.41)
        finally:
            urllib.request.urlopen = orig
        self.assertTrue(rt["real"])
        self.assertEqual(rt["km"], 4.2)
        self.assertEqual(rt["min"], round(10 * core.TRAFFIC_FACTOR, 1))
        self.assertEqual(rt["coords"][0], [42.49, 78.39])
        self.assertEqual(len(calls), 1)                      # экинчиси кэштен

    def test_fallback_without_network(self):
        orig = urllib.request.urlopen

        def boom(*a, **k):
            raise OSError("no network")
        urllib.request.urlopen = boom
        try:
            rt = core.route(42.40, 78.30, 42.41, 78.31)
        finally:
            urllib.request.urlopen = orig
        self.assertFalse(rt["real"])
        self.assertEqual(len(rt["coords"]), 2)
        q = core.quote(42.40, 78.30, 42.41, 78.31)
        self.assertIn("minutes", q)


class ProFeatures(unittest.TestCase):
    def test_activity_heat_sos_daily(self):
        core.init_db(); offline_all()
        d = make_driver("0700 000 121", "Про", (41.0380, 72.7470), 0)
        p = rider("0555 000 121")
        q = core.quote(41.0377, 72.7470, 41.0300, 72.7560)
        rid = core.create_ride(p, q, 41.0377, 72.7470, 41.0300, 72.7560)
        core.offer(rid, d); flow.driver_decline(d, rid)
        self.assertEqual(core.get_driver(d)["activity"], 97)                 # −3
        self.assertTrue(any(c["n"] >= 1 for c in core.demand_heat()))
        outs = flow.driver_sos(d, (41.04, 72.75))
        self.assertTrue(all("🆘" in o["text"] for o in outs))
        self.assertEqual(len(core.driver_daily(d)), 7)
        core.cancel(rid, p)


class AreaList(unittest.TestCase):
    def test_select_units(self):
        old_on, old_fetch = core.AREA_ON, core._fetch_unit_poly
        core.AREA_ON = True
        sq = lambda la, lo, d: {"type": "Polygon", "coordinates": [[[lo - d, la - d], [lo + d, la - d], [lo + d, la + d], [lo - d, la + d], [lo - d, la - d]]]}
        core._fetch_unit_poly = lambda u: (sq(41.04, 72.75, .2), False) if "район" in u["ru"] else (sq(40.93, 73.0, .05), True)
        try:
            self.assertIsNotNone(core.geo_find("Базар-Коргон району", "Жалал-Абад облусу"))
            self.assertIsNotNone(core.geo_find("Базар-Коргон шаары", None))                   # райондук шаар
            r = core.set_area_units([{"name": "Базар-Коргон району", "ob": "Жалал-Абад облусу"},
                                     {"name": "Манас шаары", "ob": "Жалал-Абад облусу"}])
            self.assertTrue(r.get("ok"), r)
            self.assertEqual(core.city_of(41.04, 72.75), "Базар-Коргон")
            self.assertEqual(core.city_of(40.93, 73.0), "Манас")
            self.assertIsNone(core.city_of(42.87, 74.59))
            self.assertEqual([t["city"] for t in core.all_tariffs()], ["Базар-Коргон", "Манас"])
            self.assertEqual(core.area_gen(), "иштөө аймагынын")
            core.set_area_units([{"name": "Базар-Коргон району", "ob": "Жалал-Абад облусу"}])
            self.assertEqual(core.area_gen(), "Базар-Коргон районунун")
            core._area.update(units=[], geojson=None); core.load_area(fetch=False)
            self.assertEqual(core.AREA_NAME, "Базар-Коргон району")
            self.assertEqual(core.set_area_units([{"name": "Жок район"}]).get("error"), "unknown")
        finally:
            core._fetch_unit_poly = old_fetch
            try:
                os.remove(core._sel_path())
            except OSError:
                pass
            core.reset_area(); core.AREA_ON = old_on


class RatingTags(unittest.TestCase):
    def test_tags_comment_praise(self):
        core.init_db(); offline_all()
        d = make_driver("0700 000 131", "Мактоо", (41.0380, 72.7470), 0)
        p = rider("0555 000 131")
        q = core.quote(41.0377, 72.7470, 41.0300, 72.7560)
        rid = core.create_ride(p, q, 41.0377, 72.7470, 41.0300, 72.7560)
        core.offer(rid, d); core.accept(rid, d)
        core.advance(rid, d); core.advance(rid, d); core.advance(rid, d)
        self.assertEqual(core.get_ride(rid)["status"], "completed")
        self.assertTrue(core.rate(rid, p, 5, tags=["polite", "clean", "hack"], comment="Рахмат", car_ok=True))
        pr = core.driver_praise(d)
        self.assertEqual(dict(pr["good"]), {"Сылык мамиле": 1, "Салон таза": 1})
        self.assertEqual(pr["car_ok"], 1)
        self.assertTrue(core.rate(rid, p, 1, tags=["rude"]))      # кайра — рейтинг өзгөрбөйт, тег жаңырат
        self.assertEqual(core.get_driver(d)["rating"], 5.0)


class Avatar(unittest.TestCase):
    def test_set_and_remove(self):
        core.init_db()
        u = rider("0555 000 141")
        png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        n = core.set_avatar(u, png)
        self.assertTrue(n and os.path.isfile(core.upload_path(n)))
        self.assertEqual(core.avatar_url(core.get_user(u)), "/av/" + n)
        self.assertIsNone(core.set_avatar(u, "data:text/plain;base64,aGk="))
        self.assertEqual(core.set_avatar(u, None), "")
        self.assertFalse(os.path.isfile(core.upload_path(n) or "/nope"))


class LocalSurge(unittest.TestCase):
    def test_cells_and_quote(self):
        core.init_db(); offline_all()
        p0 = (41.0500, 72.7700)
        for i in range(4):
            u = rider("0555 000 15%d" % i)
            q = core.quote(p0[0], p0[1], 41.03, 72.756)
            rid = core.create_ride(u, q, p0[0], p0[1], 41.03, 72.756)
        cells = core.surge_cells()
        k = cells[core.hex_of(*p0)]["k"]
        self.assertGreater(k, 1.0); self.assertLessEqual(k, core.SURGE_MAX)
        self.assertEqual(core.quote(p0[0], p0[1], 41.03, 72.756)["surge"], max(k, core.surge_k(core.city_of(*p0))))
        lat, lon = core.hex_center(*core.hex_of(*p0))
        self.assertLess(core.haversine_km(lat, lon, *p0), 0.5)
        for r in core.query("SELECT id, passenger FROM rides WHERE status='searching'", (), "all"):
            core.cancel(r["id"], r["passenger"])


class Parks(unittest.TestCase):
    def test_park_flow(self):
        import parks
        core.init_db(); offline_all()
        old = core.commission_pct
        core.commission_pct = lambda: 10.0
        try:
            pid = parks.save("Нур-Такси", "0700 777 001", share=30, ref_bonus=20, promo="NUR50", promo_amount=50)
            self.assertTrue(pid)
            self.assertEqual(parks.by_owner(core.phone_uid("0700 777 001"))["name"], "Нур-Такси")
            d = make_driver("0700 000 161", "Парктын", (41.0380, 72.7470), 0)
            self.assertEqual(parks.attach_driver("0700 000 161", pid, by_park=pid), "ok")
            p = rider("0555 000 161")
            self.assertTrue(parks.set_ref(p, "nur50"))
            self.assertFalse(parks.set_ref(p, "NUR50"))                 # бир жолу гана
            q = core.quote(41.0377, 72.7470, 41.0300, 72.7560)
            rid = core.create_ride(p, q, 41.0377, 72.7470, 41.0300, 72.7560)
            core.offer(rid, d); core.accept(rid, d)
            core.advance(rid, d); core.advance(rid, d); core.advance(rid, d)
            st = parks.stats(pid)["periods"]["today"]
            price = core.get_ride(rid)["price"]
            fee = int(price * 10 / 100.0 + 0.5)
            self.assertEqual(st["rides"], 1)
            self.assertEqual(st["fee"], fee)
            self.assertEqual(st["share"], round(fee * 0.3))
            self.assertEqual(st["refs_active"], 1)
            self.assertEqual(st["earned"], round(fee * 0.3) + 20)
            self.assertTrue(parks.add_payout(pid, 10))
            self.assertEqual(parks.stats(pid)["balance"], st["earned"] - 10)
            self.assertEqual(parks.park_name_of_driver(d), "Нур-Такси")
            self.assertEqual(parks.attach_driver("0700 000 161", None, by_park=pid + 99), "not_yours")
            self.assertEqual(len(parks.admin_list()), 1)
        finally:
            core.commission_pct = old


class LicenseCheck(unittest.TestCase):
    def test_license_expiry(self):
        import datetime, dispatch
        core.init_db(); offline_all()
        d = make_driver("0700 000 171", "Мөөнөт", NEAR, 500)
        today = datetime.date.fromtimestamp(core.now())
        self.assertIsNone(core.lic_days_left(core.get_driver(d)))
        core.set_driver(d, lic_until=(today + datetime.timedelta(days=7)).isoformat())
        core.set_setting("lic_day", "")
        self.assertIn((d, "soon", 7), [x[:3] for x in core.lic_daily()])
        self.assertEqual(core.lic_daily(), [])                           # күнүнө бир жолу
        core.set_driver(d, lic_until=(today - datetime.timedelta(days=1)).isoformat(), online=1)
        core.set_setting("lic_day", "")
        self.assertIn((d, "expired", -1), [x[:3] for x in core.lic_daily()])
        self.assertFalse(core.get_driver(d)["online"])                   # линиядан чыгарылды
        core.set_setting("lic_day", today.isoformat())
        self.assertIsInstance(dispatch.tick(), list)


class ParkWeekly(unittest.TestCase):
    def test_weekly_due_and_reminder(self):
        import parks
        core.init_db()
        pid = parks.save("Апта-Парк", "0700 000 991", share=100, ref_bonus=20, promo="WEEK1")
        s = parks.stats(pid)
        self.assertIn("due", s); self.assertIn("next_pay", s)
        self.assertGreater(s["next_pay"], core.now())
        self.assertRegex(parks.week_label(), r"^\d\d\.\d\d–\d\d\.\d\d$")
        core.set_setting("park_pay_week", "")
        per = core.period_starts()
        rows = parks.weekly_reminder()
        if core.now() - per["week"] <= 2 * 86400:
            self.assertEqual(parks.weekly_reminder(), [])          # аптасына бир жолу
        self.assertIsInstance(rows, list)
        self.assertTrue(parks.add_payout(pid, 50, "апта " + parks.week_label()))
        self.assertEqual(parks.stats(pid)["paid"], 50)
        core.query("DELETE FROM park_payouts WHERE park_id=?", (pid,))
        core.query("DELETE FROM parks WHERE id=?", (pid,))


class IncludedKm(unittest.TestCase):
    def test_price_with_included(self):
        t = {"base": 70, "per_km": 14, "per_min": 3, "min_price": 70, "inc_km": 2, "inc_min": 4}
        self.assertEqual(core.price_of(t, 1.5, 3), 70)                     # толук кирди
        self.assertEqual(core.price_of(t, 4.2, 8), 70 + 31 + 12 and 110)   # 70+2.2×14+4×3=112.8 → 110
        self.assertEqual(core.price_of(dict(t, inc_km=0, inc_min=0), 4.2, 8), 150)   # мурункудай: 70+58.8+24=152.8
        core.init_db()
        core.set_tariff("ТестТ", 70, 14, 3, 70, inc_km=2, inc_min=4)
        self.assertEqual(core.get_tariff("ТестТ")["inc_km"], 2)
        core.query("DELETE FROM tariffs WHERE city='ТестТ'")


class CancelRules(unittest.TestCase):
    def test_driver_requeue_noshow_block(self):
        core.init_db(); offline_all()
        p = rider("0555 000 451")
        d = make_driver("0700 000 451", "Жокко", NEAR, 500)
        rid = order(p, KARAKOL, DEST)
        dispatch.tick(); flow.driver_accept(d, rid)
        self.assertIsNotNone(core.get_ride(rid)["accept_km"])
        outs = flow.driver_cancel(d, rid, "broken")
        r = core.get_ride(rid)
        self.assertEqual(r["status"], "searching"); self.assertIsNone(r["driver"]); self.assertEqual(r["requeued"], 1)
        self.assertIn(d, json.loads(r["tried"]))
        self.assertTrue(any(o["to"] == p for o in outs))
        self.assertFalse(core.get_driver(d)["busy_ride"])
        # жүргүнчү келбеди: 5 мүнөт күтпөй басса — болбойт
        rid2 = order(rider("0555 000 452"), KARAKOL, DEST)
        core.query("UPDATE rides SET status='cancelled' WHERE id=?", (rid,))
        dispatch.tick(); flow.driver_accept(d, rid2); flow.driver_step(d, rid2)
        self.assertIsNone(flow.driver_cancel(d, rid2, "noshow"))
        core.query("UPDATE rides SET arrived_at=? WHERE id=?", (core.now() - 400, rid2))
        act = core.get_driver(d)["activity"]
        self.assertIsNotNone(flow.driver_cancel(d, rid2, "noshow"))
        self.assertEqual(core.get_ride(rid2)["cancel_reason"], "noshow")
        self.assertEqual(core.get_driver(d)["activity"], act)              # жаза жок
        # күнүнө 3төн көп — блок
        for i in range(3):
            core.query("INSERT INTO ride_events (ride_id, status, actor, at) VALUES (0, 'drv_cancel:other', ?, ?)", (d, core.now()))
        rid3 = order(rider("0555 000 453"), KARAKOL, DEST)
        dispatch.tick(); flow.driver_accept(d, rid3)
        outs = flow.driver_cancel(d, rid3, "other")
        self.assertGreater(core.get_driver(d)["cancel_block"], core.now())
        self.assertFalse(core.is_available(core.get_driver(d)))
        core.query("UPDATE rides SET status='cancelled' WHERE id=?", (rid3,))
        core.set_driver(d, cancel_block=None, online=0)

    def test_passenger_cancel_count(self):
        core.init_db(); offline_all()
        p = rider("0555 000 461")
        d = make_driver("0700 000 461", "Санак", NEAR, 500)
        for i in range(3):
            rid = order(p, KARAKOL, DEST)
            dispatch.tick(); flow.driver_accept(d, rid)
            flow.passenger_cancel(p, rid, "plans")
        self.assertEqual(core.passenger_cancels(p), 3)
        self.assertEqual(core.get_ride(rid)["cancel_reason"], "plans")
        st = core.cancel_stats()
        self.assertTrue(any(x["uid"] == p and x["n"] == 3 for x in st["passengers"]))
        core.set_driver(d, online=0)


class FarPickup(unittest.TestCase):
    def test_far_fee(self):
        core.init_db(); offline_all()
        core.set_setting("far_pickup", None)
        self.assertEqual(core.far_fee(*KARAKOL)[0], 0)                       # айдоочу жок
        d = make_driver("0700 000 661", "Алыс", (KARAKOL[0] + 0.045, KARAKOL[1]), 500)   # ~5 км түз → ~6.5 км жол
        fee, km = core.far_fee(*KARAKOL)
        self.assertGreater(km, 6); self.assertEqual(fee, 60)                # (6.5−1)×10 ≈ 55 → 60
        q = core.quote(KARAKOL[0], KARAKOL[1], *DEST)
        if q.get("price"):
            self.assertEqual(q.get("far_fee"), 60)
        self.assertTrue(core.set_far_cfg(True, 3, 10, 20))
        self.assertEqual(core.far_fee(*KARAKOL)[0], 20)                     # эң көп
        self.assertTrue(core.set_far_cfg(False, 3, 10, 80))
        self.assertEqual(core.far_fee(*KARAKOL)[0], 0)
        self.assertFalse(core.set_far_cfg(True, 0, 10, 80))
        core.set_setting("far_pickup", None)
        core.set_driver(d, online=0)


class AutoPrice(unittest.TestCase):
    def test_traffic_and_tune(self):
        core.init_db()
        for k in ("traffic_model", "auto_k", "autoprice", "auto_hist"):
            core.set_setting(k, None)
        C = "ТестШаар"
        h0 = core.now() - core.now() % 86400 - core.TZ + 8 * 3600 - 86400      # кечээ 08:00 Бишкек
        for i in range(10):
            rid = core.query("INSERT INTO rides (passenger, city, status, est_min, started_at, completed_at, created_at) "
                             "VALUES ('x', ?, 'completed', 10, ?, ?, ?)", (C, h0 + i * 60, h0 + i * 60 + 13 * 60, h0), "id")
        m = core.build_traffic_model()
        self.assertEqual(m[C]["8"], 1.3)
        self.assertEqual(core.traffic_k(C, h0 + 300), 1.3)
        self.assertIsNone(core.traffic_k(C, h0 + 5 * 3600))
        # жүргүнчүлөр көп кетет, айдоочулар алат → арзандатуу
        for i in range(40):
            core.query("INSERT INTO quote_log (uid, city, price, at, ordered) VALUES (?, ?, 100, ?, ?)",
                       ("u%d" % i, C, core.now() - 3600, 1 if i < 8 else 0))
        for i in range(25):
            core.query("INSERT INTO offer_log (ride_id, driver, city, result, at) VALUES (1, 'd', ?, ?, ?)",
                       (C, "accept" if i < 22 else "miss", core.now() - 3600))
        rows = [x for x in core.auto_tune(force=True) if x["city"] == C]
        self.assertEqual(rows[0]["new"], 0.97)
        self.assertEqual(core.auto_k(C), 0.97)
        core.set_auto_cfg(True, 0.98, 1.1)
        self.assertEqual(core.auto_k(C), 0.98)                 # чектен төмөн түшпөйт
        self.assertFalse(core.set_auto_cfg(True, 1.2, 1.1))
        core.set_auto_cfg(False, 0.85, 1.15)
        self.assertEqual(core.auto_k(C), 1.0)
        self.assertIsNone(core.traffic_k(C, h0 + 300))
        for q in ("DELETE FROM rides WHERE city=?", "DELETE FROM quote_log WHERE city=?", "DELETE FROM offer_log WHERE city=?"):
            core.query(q, (C,))
        for k in ("traffic_model", "auto_k", "autoprice", "auto_hist"):
            core.set_setting(k, None)


class ParkActs(unittest.TestCase):
    def test_monthly_act(self):
        import parks
        core.init_db()
        pid = parks.save("Акт-Парк", "0700 000 771", share=80, share_months=6, share_after=50, ref_bonus=10)
        core.query("UPDATE parks SET created_at=? WHERE id=?", (core.now() - 400 * 86400, pid))
        d = "tg:9900772"
        core.ensure_user(d, "Акт-Айдоочу")
        core.query("INSERT INTO drivers (uid, status, car_plate) VALUES (?, 'active', '01KG111AAA')", (d,))
        core.set_driver(d, park_id=pid)
        a, b = parks.month_bounds("2026-10")
        self.assertEqual(b - a, 31 * 86400)
        self.assertEqual(parks.month_bounds("2026-12")[1] - parks.month_bounds("2026-12")[0], 31 * 86400)
        for amt, at in ((-100, a - 100), (-200, a + 100)):            # сентябрь, октябрь
            core.query("INSERT INTO balance_tx (driver, amount, kind, status, at) VALUES (?, ?, 'commission', 'done', ?)", (d, amt, at))
        core.query("INSERT INTO park_payouts (park_id, amount, note, at) VALUES (?, 30, 'x', ?)", (pid, a - 50))
        core.query("INSERT INTO park_payouts (park_id, amount, note, at) VALUES (?, 120, 'y', ?)", (pid, a + 500))
        aid, new = parks.act_make(pid, "2026-10")
        self.assertTrue(new)
        x = parks.act_get(aid)["data"]
        # мөөнөт (6 ай) өтүп кеткен — 50%
        self.assertEqual(x["opening"], 50 - 30)
        self.assertEqual(x["fee"], 200); self.assertEqual(x["share"], 100)
        self.assertEqual(x["paid"], 120); self.assertEqual(x["closing"], 20 + 100 - 120)
        self.assertEqual(parks.act_make(pid, "2026-10"), (aid, False))     # кайталанбайт
        self.assertTrue(parks.act_answer(pid, aid, False, "2 сапар жок"))
        self.assertEqual(parks.act_get(aid)["status"], "dispute")
        self.assertEqual(parks.act_make(pid, "2026-10", force=True), (aid, True))
        self.assertEqual(parks.act_get(aid)["status"], "sent")
        self.assertTrue(parks.act_answer(pid, aid, True))
        self.assertFalse(parks.act_answer(pid, aid, False, "кеч"))          # ырасталган — жабык
        self.assertEqual(parks.act_make(pid, "2026-10", force=True), (aid, False))
        self.assertEqual(parks.period_label("2026-10"), "Октябрь 2026")
        self.assertRegex(parks.prev_period(), r"^20\d\d-\d\d$")
        import web
        self.assertIn("Акт салыштыруу", web.act_html(parks.act_get(aid)))
        for q in ("DELETE FROM balance_tx WHERE driver=?", "DELETE FROM drivers WHERE uid=?"):
            core.query(q, (d,))
        for q in ("DELETE FROM park_acts WHERE park_id=?", "DELETE FROM park_payouts WHERE park_id=?", "DELETE FROM parks WHERE id=?"):
            core.query(q, (pid,))


class ParkDriverStats(unittest.TestCase):
    def test_stats_map_detail_online(self):
        import parks
        core.init_db()
        pid = parks.save("Стат-Парк", "0700 000 661", share=80, ref_bonus=10)
        a, b = "tg:9900661", "tg:9900662"
        for u, nm in ((a, "Азамат"), (b, "Бакыт")):
            core.ensure_user(u, nm)
            core.query("INSERT INTO drivers (uid, status, car_plate) VALUES (?, 'active', '01KG661AAA')", (u,))
            core.set_driver(u, park_id=pid)
        t = core.now()
        core.set_driver(a, online=1, lat=40.93456, lon=73.00123, loc_at=t, live_until=t + 600)
        core.set_driver(b, online=0, lat=41.0345, lon=72.95678, loc_at=t - 5 * 86400)
        core.query("INSERT INTO rides (passenger, driver, status, price, completed_at, p_addr, d_addr) "
                   "VALUES ('tg:1', ?, 'completed', 150, ?, 'Манас, борбор', 'Казарман')", (a, t - 60))
        core.query("INSERT INTO offer_log (ride_id, driver, city, result, at) VALUES (1, ?, 'x', 'accept', ?)", (a, t))
        core.query("INSERT INTO offer_log (ride_id, driver, city, result, at) VALUES (2, ?, 'x', 'miss', ?)", (a, t))
        core.query("INSERT INTO ride_events (ride_id, actor, status, at) VALUES (3, ?, 'drv_cancel:late', ?)", (a, t))
        s = parks.driver_stats(pid, "today")
        ra = next(r for r in s["rows"] if r["uid"] == a)
        rb = next(r for r in s["rows"] if r["uid"] == b)
        self.assertEqual((ra["rides"], ra["gross"], ra["accepted"], ra["offers"], ra["cancels"]), (1, 150, 1, 2, 1))
        self.assertTrue(ra.get("best")); self.assertGreaterEqual(rb["idle_days"], 3)
        core._online_tick["at"] = 0
        self.assertGreaterEqual(core.online_tick(), 1)
        self.assertEqual(core.online_tick(), 0)                       # мүнөткө бир жолу
        self.assertEqual(core.online_sec(a, core.period_starts()["today"]), 60)
        m = parks.map_state(pid)
        ma = next(x for x in m["drivers"] if x["uid"] == a)
        mb = next(x for x in m["drivers"] if x["uid"] == b)
        self.assertEqual(ma["st"], "free"); self.assertEqual(mb["st"], "off")
        self.assertEqual((mb["lat"], mb["lon"]), (41.03, 72.96))      # эс алуудагынын жери болжолдуу
        self.assertEqual(ma["today"], 1)
        d = parks.driver_detail(pid, a)
        self.assertEqual(len(d["days"]), 7); self.assertEqual(d["days"][-1]["gross"], 150)
        self.assertEqual(d["recent"][0]["to"], "Казарман")
        self.assertIsNone(parks.driver_detail(pid + 999, a))
        self.assertIn("Азамат", parks.stats_csv(pid, "all"))
        for q in ("DELETE FROM rides WHERE driver=?", "DELETE FROM offer_log WHERE driver=?", "DELETE FROM ride_events WHERE actor=?",
                  "DELETE FROM driver_online WHERE uid=?", "DELETE FROM drivers WHERE uid=?"):
            core.query(q, (a,)); core.query(q, (b,))
        core.query("DELETE FROM parks WHERE id=?", (pid,))


class ParkQR(unittest.TestCase):
    def test_auto_code_scan_and_driver_ref(self):
        import parks
        core.init_db(); offline_all()
        pid = parks.save("Драйв Базар-Коргон", "0700 000 881", share=30, ref_bonus=20)
        p = parks.ensure_code(parks.get(pid))
        self.assertTrue(p["code"].startswith("DRV"))
        self.assertEqual(parks.by_code(p["code"].lower())["id"], pid)
        d = make_driver("0700 000 882", "QR-Айдоочу", NEAR, 500)
        core.set_driver(d, park_id=pid)
        tag = parks.drv_tag(d)
        pk, du = parks.scan(p["code"] + "-" + tag)
        self.assertEqual((pk["id"], du), (pid, d))
        parks.scan(p["code"])
        self.assertEqual(parks.qr_stats(pid)["scans"], 2)
        u = core.phone_uid("0700 000 883"); core.ensure_user(u, "Жаңы")
        self.assertTrue(parks.set_ref(u, p["code"] + "-" + tag))
        self.assertEqual(core.get_user(u)["park_ref_drv"], d)
        st = parks.qr_stats(pid, driver=d)
        self.assertEqual((st["scans"], st["joined"], st["rode"]), (1, 1, 0))
        self.assertEqual(parks.state(pid)["park"]["code"], p["code"])
        core.query("UPDATE users SET park_ref=NULL, park_ref_drv=NULL WHERE uid=?", (u,))
        core.set_driver(d, park_id=None)
        core.query("DELETE FROM parks WHERE id=?", (pid,))


class AreaTitle(unittest.TestCase):
    def test_title(self):
        core.init_db()
        core.set_setting("area_title", "Базар-Коргон жана Сузак")
        self.assertEqual(core.area_title(), "Базар-Коргон жана Сузак")
        self.assertEqual(core.area_label(), "Базар-Коргон жана Сузак")
        if core.AREA_ON:
            self.assertEqual(core.area_gen(), "Базар-Коргон жана Сузак аймагынын")
        core.set_setting("area_title", "")
        self.assertIsNone(core.area_title())


class AreaMerge(unittest.TestCase):
    def test_custom_adds_to_list(self):
        if not core.AREA_ON:
            return
        before = len(core._rings(core.area_geojson()))
        ok = core.set_custom_area([[41.10, 72.80], [41.11, 72.80], [41.11, 72.81]])
        self.assertTrue(ok)
        self.assertEqual(len(core._rings(core.area_geojson())), before + (0 if core._area["source"] == "custom" else 1))
        self.assertTrue(core.in_area(41.105, 72.802))
        core.reset_area()


class ParkPayTime(unittest.TestCase):
    def test_pay_time(self):
        import parks
        core.init_db()
        self.assertEqual(parks.pay_time(), {"from": "10:00", "to": "18:00"})
        self.assertFalse(parks.set_pay_time("18:00", "10:00"))
        self.assertFalse(parks.set_pay_time("25:00", "26:00"))
        self.assertTrue(parks.set_pay_time("09:30", "17:00"))
        self.assertEqual(parks.pay_time()["from"], "09:30")
        core.set_setting("park_pay_time", {})


class ParkShareTerm(unittest.TestCase):
    def test_share_drops_after_term(self):
        import parks
        core.init_db()
        pid = parks.save("Мөөнөт-Парк", "0700 000 771", share=80, share_months=6, share_after=50)
        self.assertIsNotNone(pid)
        d = "tg:9900771"
        core.ensure_user(d, "Т")
        core.query("INSERT INTO drivers (uid, status) VALUES (?, 'active')", (d,))
        core.set_driver(d, park_id=pid)
        until = parks.share_until(parks.get(pid))
        self.assertAlmostEqual(until - parks.get(pid)["created_at"], 6 * parks.MONTH, delta=1)
        self.assertEqual(parks.share_now(parks.get(pid)), 80)
        for amt, at in ((-100, until - 100), (-100, until + 100)):
            core.query("INSERT INTO balance_tx (driver, amount, kind, status, at) VALUES (?, ?, 'commission', 'done', ?)",
                       (d, amt, at))
        st = parks.stats(pid)["periods"]["all"]
        self.assertEqual(st["fee"], 200)
        self.assertEqual(st["share"], 130)      # 80 + 50
        core.query("UPDATE parks SET created_at=? WHERE id=?", (core.now() - 7 * parks.MONTH, pid))
        self.assertEqual(parks.share_now(parks.get(pid)), 50)
        self.assertIsNone(parks.save("X", "0700 000 772", share=80, share_after=150))
        core.query("DELETE FROM balance_tx WHERE driver=?", (d,))
        core.set_driver(d, park_id=None)
        core.query("DELETE FROM drivers WHERE uid=?", (d,))
        core.query("DELETE FROM parks WHERE id=?", (pid,))


class ActivityKm(unittest.TestCase):
    def test_setting(self):
        core.init_db()
        self.assertEqual(core.activity_km(), 0.8)
        self.assertFalse(core.set_activity_km(9))
        self.assertTrue(core.set_activity_km(1.5))
        self.assertEqual(core.activity_km(), 1.5)
        core.set_setting("activity_km", None)
        self.assertEqual(core.activity_km(), 0.8)


class EnclaveCity(unittest.TestCase):
    def test_city_inside_district_hole(self):
        sq = lambda a, b, c, d: [[b, a], [d, a], [d, c], [b, c], [b, a]]       # lat a..c, lon b..d
        dist = {"type": "Polygon", "coordinates": [sq(40.0, 72.0, 41.0, 73.0), sq(40.4, 72.4, 40.6, 72.6)]}
        city = {"type": "Polygon", "coordinates": [sq(40.4, 72.4, 40.6, 72.6)]}
        old, on = dict(core._area), core.AREA_ON
        core.AREA_ON = True
        try:
            core._area["units"] = [{"name": "Сузак району", "city": "Сузак", "gj": dist},
                                   {"name": "Манас шаары", "city": "Манас", "gj": city}]
            self.assertEqual(core.city_of(40.5, 72.5), "Манас")
            self.assertEqual(core.city_of(40.2, 72.2), "Сузак")
            core._area["units"] = core._area["units"][:1]                       # шаар тандалбаса — район
            self.assertEqual(core.city_of(40.5, 72.5), "Сузак")
        finally:
            core._area.clear(); core._area.update(old); core.AREA_ON = on


class Peers(unittest.TestCase):
    def test_peers_nearby(self):
        core.init_db()
        me = make_driver("0700 000 891", "Мен", NEAR, 0)
        near = make_driver("0700 000 892", "Жакын", (NEAR[0] + 0.005, NEAR[1]), 0)
        far = make_driver("0700 000 893", "Алыс", (NEAR[0] + 0.2, NEAR[1]), 0)
        ps = core.peers(me)
        self.assertEqual(len([p for p in ps if p["lat"] == round(NEAR[0] + 0.005, 3)]), 1)
        self.assertFalse([p for p in ps if p["lat"] == round(NEAR[0] + 0.2, 3)])
        self.assertTrue(all(set(p) == {"lat", "lon", "busy"} for p in ps))     # аты/номери жок
        for u in (me, near, far):
            core.set_driver(u, online=0)


class NoPercentInSQL(unittest.TestCase):
    def test_no_literal_percent(self):
        """Postgres'те ?→%s алмаштырылат — SQL текстинде % болбосун (IndexError берет)."""
        import re, glob
        bad = []
        for f in glob.glob(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "*.py")):
            for i, line in enumerate(open(f, encoding="utf-8"), 1):
                if re.search(r"LIKE\s+'[^']*%", line):
                    bad.append("%s:%d" % (os.path.basename(f), i))
        self.assertEqual(bad, [])

    def test_set_setting_twice(self):
        core.init_db()
        core.set_setting("x_test", 1); core.set_setting("x_test", 2)
        self.assertEqual(core.get_setting("x_test"), 2)
        core.set_setting("x_test", None)


class TariffZone(unittest.TestCase):
    def test_zone_overrides_unit(self):
        sq = lambda a, b, c, d: [[b, a], [d, a], [d, c], [b, c], [b, a]]
        old, on = dict(core._area), core.AREA_ON
        core.AREA_ON = True
        try:
            core._area["units"] = [{"name": "Сузак району", "city": "Сузак", "gj": {"type": "Polygon", "coordinates": [sq(40.0, 72.0, 41.0, 73.0)]}}]
            core._area["geojson"] = {"type": "Polygon", "coordinates": [sq(40.0, 72.0, 41.0, 73.0)]}
            self.assertEqual(core.city_of(40.5, 72.5), "Сузак")
            self.assertTrue(core.set_tariff_zone("Манас", [[40.4, 72.4], [40.4, 72.6], [40.6, 72.6], [40.6, 72.4]]))
            self.assertEqual(core.city_of(40.5, 72.5), "Манас")
            self.assertEqual(core.city_of(40.2, 72.2), "Сузак")
            zid = core.tariff_zones()[0]["id"]
            self.assertTrue(core.set_tariff_zone(None, None, zid, delete=True))
            self.assertEqual(core.city_of(40.5, 72.5), "Сузак")
            self.assertFalse(core.set_tariff_zone("Манас", [[1, 2], [3, 4]]))
        finally:
            core._area.clear(); core._area.update(old); core.AREA_ON = on
            core.set_setting("tariff_zones", None)


class CarPlate(unittest.TestCase):
    def test_norm_plate(self):
        self.assertEqual(core.norm_plate("04 KG 338 APG"), "04KG338APG")
        self.assertEqual(core.norm_plate("04338арг"), "04KG338APG")
        self.assertEqual(core.norm_plate("01 777 kga"), "01KG777KGA")
        self.assertIsNone(core.norm_plate("12 345"))
        self.assertIsNone(core.norm_plate("10KG123AB"))
        self.assertEqual(core.car_text("Асфальт", "Хюндай Солярис"), "Асфальт түстө Хюндай Солярис")


class FixedRoutes(unittest.TestCase):
    def test_fixed_price(self):
        core.init_db()
        a = {"name": "Борбор", "lat": 41.0377, "lon": 72.7470}
        b = {"name": "Арал", "lat": 41.0600, "lon": 72.7800}
        self.assertFalse(core.set_fixed_routes([{"a": a, "b": b, "price": 5}]))
        self.assertTrue(core.set_fixed_routes([{"a": a, "b": b, "price": 150}]))
        m = core.fixed_match(41.0380, 72.7472, 41.0601, 72.7801)
        self.assertEqual(m["label"], "Борбор → Арал")
        self.assertEqual(core.fixed_match(41.0601, 72.7801, 41.0380, 72.7472)["label"], "Арал → Борбор")
        self.assertIsNone(core.fixed_match(41.0380, 72.7472, 41.20, 72.90))
        q = core.quote(41.0380, 72.7472, 41.0601, 72.7801)
        if q.get("city") and not q.get("dest_out"):
            self.assertEqual(q["price"], 150); self.assertEqual(q["fixed"], "Борбор → Арал")
        core.set_fixed_routes([])


class Dispatcher(unittest.TestCase):
    def test_client_and_phone_rides(self):
        core.init_db()
        uid = core.phone_uid("0700 000 771"); core.ensure_user(uid, "Айгүл эже")
        q = core.quote(41.0380, 72.7472, 41.0420, 72.7520)
        rid = core.create_ride(uid, q, 41.0380, 72.7472, 41.0420, 72.7520, source="phone", p_addr="Базар", d_addr="Аптека")
        c = core.client_card(uid)
        self.assertEqual(c["name"], "Айгүл эже"); self.assertEqual(c["active"], rid)
        self.assertIn("Базар", [x["name"] for x in c["places"]])
        pr = [x for x in core.phone_rides() if x["id"] == rid][0]
        self.assertEqual((pr["p_addr"], pr["status"]), ("Базар", "searching"))
        core.query("UPDATE rides SET status='cancelled' WHERE id=?", (rid,))


class MapTiles2GIS(unittest.TestCase):
    def test_limit_count_fallback(self):
        import maptiles
        core.init_db()
        core.set_setting("dgis_tiles", {})
        old = (maptiles.KEY, maptiles.LIMIT)
        try:
            maptiles.KEY = ""
            self.assertEqual(maptiles.provider(), "osm")
            self.assertIn("openstreetmap", maptiles.fetch(3, 1, 1)[2])
            maptiles.KEY, maptiles.LIMIT = "test", 10
            self.assertEqual(maptiles.provider(), "2gis")
            self.assertEqual(maptiles.fetch(3, 99, 1), (None, None, None))      # туура эмес плитка
            maptiles._st["pending"] = 8
            a = maptiles.flush(force=True)
            self.assertEqual(a["pct"], 80)
            self.assertIsNone(maptiles.flush(force=True))
            maptiles._st["pending"] = 2
            self.assertEqual(maptiles.flush(force=True)["pct"], 100)
            self.assertEqual(maptiles.used(), 10)
            self.assertEqual(maptiles.provider(), "osm")                     # лимит бүттү → OSM
            self.assertIn("openstreetmap", maptiles.fetch(3, 1, 1)[2])
        finally:
            maptiles.KEY, maptiles.LIMIT = old
            maptiles._st["pending"] = 0
            core.set_setting("dgis_tiles", {})


class UnitGeocodeGuard(unittest.TestCase):
    def test_manas_not_in_bishkek(self):
        bishkek = core._circle(42.90, 74.59, 5)
        u = {"name": "Манас шаары"}
        self.assertFalse(core._unit_ok(u, bishkek))                         # ката кэш → кайра жүктөлөт
        self.assertTrue(core._unit_ok(u, core._circle(40.93, 73.00, 5)))
        self.assertTrue(core._unit_ok({"name": "Сузак району"}, bishkek))   # белгисиз — текшерилбейт
        import urllib.request as ur
        old = ur.urlopen
        try:
            ur.urlopen = lambda *a, **k: (_ for _ in ()).throw(OSError("offline"))
            gj, approx = core._fetch_unit_poly({"name": "Манас шаары", "ru": "город Манас (бывш. Джалал-Абад)", "ob_ru": "Джалал-Абадская область"})
        finally:
            ur.urlopen = old
        self.assertTrue(approx and core._unit_ok(u, gj))                   # интернет жок болсо да туура жерде тегерек


class UnitBorderOverride(unittest.TestCase):
    def test_manas_expanded_border(self):
        core.init_db()
        sq = lambda a, b, c, d: [[b, a], [d, a], [d, c], [b, c], [b, a]]       # lat a..c, lon b..d
        polys = {"Сузак району": {"type": "Polygon", "coordinates": [sq(40.5, 72.5, 41.3, 73.5), sq(40.90, 72.97, 40.96, 73.03)]},
                 "Манас шаары": {"type": "Polygon", "coordinates": [sq(40.90, 72.97, 40.96, 73.03)]}}
        old_area, on, old_fetch = dict(core._area), core.AREA_ON, core._fetch_unit_poly
        sel_path, sel_old = core._sel_path(), None
        try:
            sel_old = open(sel_path, encoding="utf-8").read()
        except OSError:
            pass
        core.AREA_ON = True
        core._fetch_unit_poly = lambda u: (polys[u["name"]], False)
        for n in polys:
            try:
                os.remove(core._unit_cache(core.geo_find(n, "Жалал-Абад облусу")))
            except OSError:
                pass
        core.set_setting("unit_borders", {})
        try:
            r = core.set_area_units([{"name": "Сузак району", "ob": "Жалал-Абад облусу"}, {"name": "Манас шаары", "ob": "Жалал-Абад облусу"}])
            self.assertTrue(r.get("ok"))
            self.assertEqual(core.city_of(40.93, 73.00), "Манас")
            self.assertEqual(core.city_of(40.98, 73.06), "Сузак")                    # реформада кошулган айыл — эски чек боюнча Сузак
            self.assertFalse(core.set_unit_border("Манас шаары", [[40.9, 73.0], [41.0, 73.0]]))   # 3 чекиттен аз
            self.assertFalse(core.set_unit_border("Жок шаар", [[40.88, 72.95], [41.0, 72.95], [41.0, 73.1]]))
            self.assertTrue(core.set_unit_border("Манас шаары", [[40.88, 72.95], [41.01, 72.95], [41.01, 73.10], [40.88, 73.10]]))
            self.assertEqual(core.city_of(40.98, 73.06), "Манас")                    # жаңы чек — Манас тарифи
            self.assertTrue([u for u in core.area_units_gj() if u["name"] == "Манас шаары"][0]["custom"])
            self.assertTrue(core.set_unit_border("Манас шаары", reset=True))
            self.assertEqual(core.city_of(40.98, 73.06), "Сузак")
        finally:
            core._fetch_unit_poly = old_fetch
            core.set_setting("unit_borders", {})
            for n in polys:
                try:
                    os.remove(core._unit_cache(core.geo_find(n, "Жалал-Абад облусу")))
                except OSError:
                    pass
            if sel_old is None:
                try:
                    os.remove(sel_path)
                except OSError:
                    pass
            else:
                open(sel_path, "w", encoding="utf-8").write(sel_old)
            core._area.clear(); core._area.update(old_area); core.AREA_ON = on


class DriverProScreens(unittest.TestCase):
    def test_photo_control_hot_spot_finance(self):
        core.init_db()
        uid = make_driver("0700 000 951", "Фото", NEAR, 0)
        d = core.get_driver(uid)
        self.assertEqual(core.photo_state(d)["status"], "none"); self.assertTrue(core.photo_state(d)["need"])
        self.assertFalse(core.set_car_photos(uid, {"front": "a.jpg"}))                  # 4 тарап керек
        self.assertTrue(core.set_car_photos(uid, {s: s + ".jpg" for s in core.PHOTO_SIDES}))
        self.assertEqual(core.photo_state(core.get_driver(uid))["status"], "pending")
        self.assertTrue(core.review_car_photos(uid, False, "бүдөмүк"))
        p = core.photo_state(core.get_driver(uid)); self.assertEqual((p["status"], p["note"], p["need"]), ("rejected", "бүдөмүк", True))
        self.assertFalse(core.review_car_photos(uid, True))                               # pending эмес
        core.set_car_photos(uid, {s: s + ".jpg" for s in core.PHOTO_SIDES}); core.review_car_photos(uid, True)
        p = core.photo_state(core.get_driver(uid)); self.assertEqual(p["status"], "ok"); self.assertFalse(p["need"]); self.assertGreaterEqual(p["days_left"], 29)
        core.set_driver(uid, photo_at=core.now() - 31 * 86400)
        self.assertTrue(core.photo_state(core.get_driver(uid))["need"])                   # 30 күн өттү
        f = core.driver_finance(uid)["today"]
        self.assertTrue({"rides", "gross", "fee", "bonus", "net", "online_sec"} <= set(f))
        t = core.now()
        lat, lon = NEAR[0] + 0.02, NEAR[1]
        for i in range(4):
            core.query("INSERT INTO rides (passenger, status, p_lat, p_lon, created_at) VALUES ('tg:9', 'completed', ?, ?, ?)", (lat, lon, t - 60))
        h = core.hot_spot(NEAR[0], NEAR[1])
        self.assertIsNotNone(h); self.assertGreaterEqual(h["n"], 4); self.assertLess(h["km"], 4)
        self.assertIsNone(core.hot_spot(NEAR[0] + 1.0, NEAR[1]))                         # алыс — көрсөтүлбөйт
        core.query("DELETE FROM rides WHERE passenger='tg:9'")
        core.set_driver(uid, online=0)


class OfferSeenDeadline(unittest.TestCase):
    def test_deadline_counts_from_seen(self):
        core.init_db()
        t = core.now()
        r = {"offered_at": t - 20, "offer_seen": None}
        self.assertAlmostEqual(core.offer_deadline(r), t - 20 + core.OFFER_SEC + core.OFFER_GRACE)   # көрө элек — кошумча 10 сек
        r["offer_seen"] = t - 3
        self.assertAlmostEqual(core.offer_deadline(r), t - 3 + core.OFFER_SEC)                       # көргөндөн 15 сек


class BorderHistory(unittest.TestCase):
    def test_km2_and_history(self):
        sq = {"type": "Polygon", "coordinates": [[[73.0, 41.0], [73.1, 41.0], [73.1, 41.1], [73.0, 41.1], [73.0, 41.0]]]}
        self.assertAlmostEqual(core.area_km2(sq), 92.5, delta=2)          # ~8.4 x 11.06 км
        self.assertTrue(core._pip(41.05, 73.05, [(41.0, 73.0), (41.0, 73.1), (41.1, 73.1), (41.1, 73.0)]))


class VoiceClips(unittest.TestCase):
    def test_save_serve_delete(self):
        import struct, base64 as B
        wav = b"RIFF" + struct.pack("<I", 36 + 8) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16) + b"data" + struct.pack("<I", 8) + b"\x00" * 8
        v0 = core.voice_state()["ver"]
        self.assertFalse(core.voice_save("bad_key", B.b64encode(wav).decode()))
        self.assertFalse(core.voice_save("n80", B.b64encode(b"notawav" * 20).decode()))
        self.assertTrue(core.voice_save("n80", B.b64encode(wav).decode()))
        st = core.voice_state()
        self.assertIn("n80", st["have"]); self.assertGreater(st["ver"], v0)
        self.assertEqual(core.voice_clip("n80"), wav)
        self.assertTrue(core.voice_delete("n80"))
        self.assertNotIn("n80", core.voice_state()["have"]); self.assertIsNone(core.voice_clip("n80"))


class VoiceSets(unittest.TestCase):
    def test_four_sets(self):
        import struct, base64 as B
        wav = b"RIFF" + struct.pack("<I", 36 + 8) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16) + b"data" + struct.pack("<I", 8) + b"\x01" * 8
        b64 = B.b64encode(wav).decode()
        self.assertTrue(core.voice_save("som", b64, 3))
        self.assertFalse(core.voice_save("som", b64, 9))
        st = core.voice_state(3)
        self.assertEqual(len(st["sets"]), 4); self.assertIn("som", st["have"]); self.assertEqual(st["sets"][2]["name"], "Аял 1")
        self.assertNotIn("som", core.voice_state(1)["have"])
        self.assertEqual(core.voice_clip("som", 3), wav); self.assertIsNone(core.voice_clip("som", 2))
        self.assertTrue(core.voice_set_name(3, "Айгүл"))
        self.assertEqual(core.voice_state(1)["sets"][2]["name"], "Айгүл")
        self.assertTrue(core.voice_delete("som", 3)); self.assertIsNone(core.voice_clip("som", 3))


class ParkSelfApprove(unittest.TestCase):
    def test_park_approves_own_drivers(self):
        import parks
        core.init_db()
        pid = parks.save("Өз-Парк", "0700 000 881", share=80, ref_bonus=10)
        pid2 = parks.save("Башка-Парк", "0700 000 882", share=80, ref_bonus=10)
        p = parks.ensure_code(parks.get(pid))
        owner = p["owner_uid"]
        u = "tg:9900881"; core.ensure_user(u, "Дайырбек")
        docs = {"license": "a.jpg", "techpass": "b.jpg", "car": "c.jpg", "selfie": "d.jpg"}
        # уруксат жок — арыз админге кетет
        outs = flow.register_driver(u, "Дайырбек", "Соната", "Ак", "04KG078BEK", docs, park=parks.get(pid))
        self.assertEqual(core.get_driver(u)["park_id"], pid)
        self.assertTrue(all(o["to"] != owner for o in outs))
        self.assertEqual(parks.driver_action(pid, u, "approve")[0], "no_right")
        # уруксат берилди — арыз паркка барат
        parks.set_self_approve(pid, True)
        outs = flow.register_driver(u, "Дайырбек", "Соната", "Ак", "04KG078BEK", docs, park=parks.get(pid))
        self.assertEqual([o["to"] for o in outs], [owner])
        self.assertEqual(len(parks.applications(pid)["pending"]), 1)
        self.assertEqual(parks.driver_file(pid, u, "doc_license"), "a.jpg")
        self.assertIsNone(parks.driver_file(pid2, u, "doc_license"))          # башка парк көрө албайт
        self.assertEqual(parks.driver_action(pid2, u, "approve")[0], "not_yours")
        self.assertEqual(parks.driver_action(pid, u, "reject")[0], "reason")   # себеби милдеттүү
        res, outs = parks.driver_action(pid, u, "approve")
        self.assertEqual(res, "ok"); d = core.get_driver(u)
        self.assertEqual((d["status"], d["approved_by"]), ("active", "park:%d" % pid))
        # парк бөгөттөйт / ачат; админ бөгөттөсө — парк ача албайт
        self.assertEqual(parks.driver_action(pid, u, "block")[0], "ok")
        self.assertEqual(core.get_driver(u)["blocked_by"], "park:%d" % pid)
        self.assertEqual(parks.driver_action(pid, u, "unblock")[0], "ok")
        flow.admin_driver(u, "block")
        self.assertEqual(parks.driver_action(pid, u, "unblock")[0], "no_right")
        self.assertTrue(any(r["uid"] == u and not r["can_unblock"] for r in parks.applications(pid)["blocked"]))
        core.query("DELETE FROM drivers WHERE uid=?", (u,))
        for x in (pid, pid2):
            core.query("DELETE FROM parks WHERE id=?", (x,))


class TariffZoneRetag(unittest.TestCase):
    def test_change_city_without_redraw(self):
        core.init_db()
        old = core.tariff_zones()
        self.assertTrue(core.set_tariff_zone("Сузак", [[40.9, 72.9], [40.95, 72.9], [40.95, 73.0]]))
        z = core.tariff_zones()[-1]
        self.assertTrue(core.set_tariff_zone("Манас", None, z["id"]))
        z2 = next(x for x in core.tariff_zones() if x["id"] == z["id"])
        self.assertEqual(z2["city"], "Манас"); self.assertEqual(z2["gj"], z["gj"])
        self.assertFalse(core.set_tariff_zone("Манас", None, 123))
        core.set_setting("tariff_zones", old)


class DriverDiag(unittest.TestCase):
    def test_brief(self):
        core.init_db()
        u = "tg:9900991"; core.ensure_user(u, "Диаг")
        core.register_driver(u, "Диаг", "Соната", "Ак", "04KG991ABC", {"license": "a", "techpass": "b", "car": "c", "selfie": "d"})
        g = core.diag_brief(core.get_driver(u))
        self.assertIn("Арызы текшерилүүдө", [t for _, t in g["items"]]); self.assertGreaterEqual(g["bad"], 1)
        core.set_driver(u, status="active", lic_until="2000-01-01")
        core.set_diag_dev(u, [["warn", "Батарея аз: 12%"], ["bad", "GPS'ке уруксат жок"], ["ok", "x"], ["zz", "y"]])
        items = core.diag_brief(core.get_driver(u))["items"]
        texts = [t for _, t in items]
        self.assertIn("Күбөлүктүн мөөнөтү бүткөн", texts)
        self.assertIn("📱 GPS'ке уруксат жок", texts); self.assertIn("📱 Батарея аз: 12%", texts)
        self.assertFalse(any("x" == t[-1:] and "📱" in t for t in texts))
        core.query("DELETE FROM drivers WHERE uid=?", (u,))


class AreaOnlineGate(unittest.TestCase):
    def test_near_and_buffer(self):
        gj = {"type": "Polygon", "coordinates": [[[72.0, 41.0], [72.1, 41.0], [72.1, 41.1], [72.0, 41.1], [72.0, 41.0]]]}
        old_on, old = core.AREA_ON, core._area.get("geojson")
        core.AREA_ON = True; core._area["geojson"] = gj
        try:
            self.assertTrue(core.in_area_buf(41.05, 72.05))
            self.assertTrue(core.in_area_buf(41.05, 72.1025))        # ~210 м сыртта — буфер ичинде
            self.assertFalse(core.in_area_buf(41.05, 72.12))         # ~1.7 км
            km, p = core.area_near(41.05, 72.12)
            self.assertAlmostEqual(km, 1.68, delta=0.1); self.assertAlmostEqual(p[1], 72.1, places=4)
            u = "tg:9900551"; core.ensure_user(u, "Аймак")
            core.register_driver(u, "Аймак", "Соната", "Ак", "04KG551ABC", {"license": "a", "techpass": "b", "car": "c", "selfie": "d"})
            core.set_driver(u, status="active", balance=1000)
            core.driver_location(u, 41.05, 72.12)
            self.assertIsNotNone(core.get_driver(u)["out_since"])
            core.set_driver(u, out_since=core.now() - 11 * 60)
            self.assertIn(u, core.auto_offline_out())
            core.set_driver(u, online=1, area_free=1, out_since=None)
            core.driver_location(u, 41.05, 72.12)
            self.assertIsNone(core.get_driver(u)["out_since"])        # тест айдоочусу — чектөөсүз
            core.query("DELETE FROM drivers WHERE uid=?", (u,))
        finally:
            core.AREA_ON = old_on; core._area["geojson"] = old


class AreaEntry(unittest.TestCase):
    def test_entry_village(self):
        import addrbook
        gj = {"type": "Polygon", "coordinates": [[[72.0, 41.0], [72.1, 41.0], [72.1, 41.1], [72.0, 41.1], [72.0, 41.0]]]}
        old_on, old = core.AREA_ON, core._area.get("geojson")
        core.AREA_ON = True; core._area["geojson"] = gj; core._entry_cache.clear()
        rows = addrbook._rows
        addrbook._rows = lambda: [{"kind": "village", "lat": 41.05, "lon": 72.09, "name": "Тест-Айыл"},
                                  {"kind": "village", "lat": 41.5, "lon": 72.5, "name": "Сырттагы"}]
        try:
            e = core.area_entry(41.05, 72.3)
            self.assertEqual(e["name"], "Тест-Айыл"); self.assertEqual(e["p"], [41.05, 72.09])
        finally:
            addrbook._rows = rows; core.AREA_ON = old_on; core._area["geojson"] = old; core._entry_cache.clear()
