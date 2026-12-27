#!/usr/bin/env python3
"""
ALLWETTER - ruhiges Depot nach dem Risikoausgleich-Gedanken, eigenes Capital.com-DEMO-Konto, getrennt von NEXUS.

Vier Bausteine: Weltaktien, Euro-Staatsanleihen, Gold, Rohstoffe. Wer stark schwankt, bekommt weniger Geld.
Einmal im Jahr (Januar) wird umgeschichtet, sonst passiert nichts. Kein Hebel, kein Krypto, kein Stop.

  python3 allwetter.py pruefen       nur lesen: Konto, Märkte, geplanter Kauf
  python3 allwetter.py einrichten    Hebel im Allwetter-Konto auf 1 stellen, Märkte und Ziel speichern
  python3 allwetter.py lauf          täglicher Lauf (cron): kauft fehlende Teile, misst, meldet
  python3 allwetter.py status        aktueller Stand
  python3 allwetter.py verkaufen --ja   alles schließen und anhalten

Sicherheit: arbeitet nur mit der Demo-Schnittstelle, prüft vor UND nach jeder Order das aktive Konto, handelt nur
bei Hebel 1 und wiederholt eine unklare Order nie blind (es zählt, was der Broker als Position meldet).
"""
import argparse
import csv
import json
import math
import os
import re
import statistics
import sys
import time
from datetime import date, datetime
from urllib.parse import urlparse

import requests

VERSION = "1.0"
HIER = os.path.dirname(os.path.abspath(__file__))
STAND = os.path.join(HIER, "allwetter_stand.json")
VERLAUF = os.path.join(HIER, "allwetter_verlauf.csv")
DEMO = "https://demo-api-capital.backend-capital.com/api/v1"
# Gewichte für 2027 aus dem Sandbox-Test vom 27.12.2026 (Schwankung der letzten 36 Monate, in Euro)
START = {"Aktien": 0.205, "Anleihen": 0.560, "Gold": 0.125, "Rohstoffe": 0.110}
START_JAHR = 2027
# Suchbegriff und bevorzugte Namen bei Capital.com, das Beste zuerst
SUCHE = {
    "Aktien": (["MSCI World", "MSCI ACWI"],
               [r"iShares Core MSCI World UCITS", r"Amundi Core MSCI World UCITS", r"Invesco MSCI World UCITS",
                r"iShares MSCI ACWI ETF$", r"iShares MSCI World ETF$"]),
    "Anleihen": (["EUR Govt Bond 7-10", "Euro Government Bond", "7-10 Year Treasury"],
                 [r"EUR Govt Bond 7-10yr", r"Core Euro Government Bond UCITS", r"iShares 7-10 Year Treasury Bond ETF$"]),
    "Gold": (["Gold"], [r"^Gold$"]),
    "Rohstoffe": (["Diversified Commodity", "Bloomberg Commodity", "DB Commodity Index"],
                  [r"iShares Diversified Commodity Swap UCITS", r"Invesco Bloomberg Commodity UCITS",
                   r"Invesco DB Commodity Index Tracking"]),
}


class Fehler(Exception):
    pass


def env_laden(pfad):
    if not os.path.exists(pfad):
        return
    with open(pfad, encoding="utf-8", errors="replace") as f:
        for z in f:
            z = z.strip()
            if z and not z.startswith("#") and "=" in z:
                k, w = z.split("=", 1)
                w = w.strip()
                w = w[1:w.index(w[0], 1)] if w[:1] in "'\"" and w.count(w[0]) > 1 else w.split(" #")[0].strip()
                os.environ.setdefault(k.strip().removeprefix("export ").strip(), w)


def melden(text):
    print(text)
    tok, chat = os.getenv("TG_TOKEN") or os.getenv("TELEGRAM_TOKEN"), os.getenv("MY_CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        return
    for _ in range(2):
        try:
            if requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=15,
                             json={"chat_id": chat, "text": text}).status_code == 200:
                return
        except requests.RequestException:
            pass                                     # nie die Ausnahme ausgeben: darin steht der Token
        time.sleep(2)
    print("(Telegram nicht erreichbar)")


class Capital:
    def __init__(self):
        self.url = (os.getenv("CAPITAL_URL") or DEMO).rstrip("/")
        self.demo_pruefen()
        self.key, self.ident, self.pw = (os.getenv(k) for k in ("CAPITAL_API_KEY", "CAPITAL_IDENTIFIER", "CAPITAL_PASSWORD"))
        if not (self.key and self.ident and self.pw):
            raise Fehler("CAPITAL_API_KEY, CAPITAL_IDENTIFIER oder CAPITAL_PASSWORD fehlt in der .env")
        self.kopf, self.konto, self.vorher_aktiv = None, None, None

    def demo_pruefen(self):
        if not (urlparse(self.url).hostname or "").startswith("demo-api"):
            raise Fehler("CAPITAL_URL ist nicht die Demo-Schnittstelle - dieses Programm handelt nur im Demo-Konto")

    def anmelden(self):
        r = requests.post(f"{self.url}/session", json={"identifier": self.ident, "password": self.pw},
                          headers={"X-CAP-API-KEY": self.key}, timeout=20)
        if r.status_code != 200:
            raise Fehler(f"Anmeldung bei Capital.com abgelehnt (HTTP {r.status_code})")
        self.kopf = {"X-CAP-API-KEY": self.key, "CST": r.headers.get("CST"), "X-SECURITY-TOKEN": r.headers.get("X-SECURITY-TOKEN")}

    def ruf(self, art, pfad, params=None, body=None):
        """Lesende Abrufe werden wiederholt, schreibende nie."""
        if not self.kopf:
            self.anmelden()
        for versuch in range(3):
            try:
                r = requests.request(art, self.url + pfad, headers=self.kopf, params=params, json=body, timeout=20)
            except requests.RequestException as e:
                if art == "GET" and versuch < 2:
                    time.sleep(2)
                    continue
                raise Fehler(f"Capital.com nicht erreichbar ({type(e).__name__})")
            if r.status_code == 200:
                time.sleep(0.12)
                return r.json()
            if art == "GET" and r.status_code == 401 and versuch < 2:
                self.anmelden()
                if self.konto:
                    self.sichern(neu=False)
                continue
            if art == "GET" and r.status_code in (429, 500, 502, 503) and versuch < 2:
                time.sleep(2 + 2 * versuch)
                continue
            try:
                grund = r.json().get("errorCode", "")
            except ValueError:
                grund = ""
            raise Fehler(f"{art} {pfad.split('?')[0].split('/')[1]}: HTTP {r.status_code} {grund}")
        raise Fehler("Capital.com antwortet nicht")

    # --- Konto
    def konten(self):
        return self.ruf("GET", "/accounts").get("accounts", [])

    def konto_waehlen(self):
        """Konto über AW_KONTO_NAME (Name in der Capital-App) finden. Nie das Konto von NEXUS."""
        name = (os.getenv("AW_KONTO_NAME") or "Allwetter").strip()
        treffer = [k for k in self.konten() if (k.get("accountName") or "").strip().lower() == name.lower()]
        if not treffer:
            namen = ", ".join(f"„{k.get('accountName')}“" for k in self.konten())
            raise Fehler(f"Kein Demo-Konto mit dem Namen „{name}“ gefunden. Vorhanden: {namen}. "
                         f"Bitte in der Capital-App ein Demo-Konto „{name}“ anlegen.")
        if len(treffer) > 1:
            raise Fehler(f"Mehrere Konten heißen „{name}“ - bitte eindeutig benennen")
        k = treffer[0]
        if str(k["accountId"]) == (os.getenv("CAPITAL_ACCOUNT_ID") or "").split("#")[0].strip():
            raise Fehler(f"„{name}“ ist das Konto von NEXUS - Allwetter braucht ein eigenes")
        if k.get("currency") != "EUR":
            raise Fehler(f"Das Konto „{name}“ läuft in {k.get('currency')} - bitte ein EUR-Konto anlegen")
        self.konto = str(k["accountId"])
        self.sichern()
        return k

    def sichern(self, neu=True):
        """Aktives Konto prüfen und notfalls wechseln. Fehler, wenn es nicht das Allwetter-Konto ist."""
        s = self.ruf("GET", "/session") if neu else requests.get(f"{self.url}/session", headers=self.kopf, timeout=20).json()
        self.vorher_aktiv = self.vorher_aktiv or str(s.get("accountId"))
        if str(s.get("accountId")) != self.konto:
            r = requests.put(f"{self.url}/session", json={"accountId": self.konto}, headers=self.kopf, timeout=20)
            if r.status_code == 200 and r.headers.get("X-SECURITY-TOKEN"):
                self.kopf["X-SECURITY-TOKEN"] = r.headers["X-SECURITY-TOKEN"]
            s = requests.get(f"{self.url}/session", headers=self.kopf, timeout=20).json()
            if str(s.get("accountId")) != self.konto:
                raise Fehler("Capital.com wechselt nicht in das Allwetter-Konto - nichts gehandelt")

    def zurueck(self):
        """Am Ende das vorher aktive Konto wiederherstellen, falls Capital.com den Wechsel für alle Programme übernimmt."""
        if self.konto and self.vorher_aktiv and self.vorher_aktiv != self.konto:
            try:
                requests.put(f"{self.url}/session", json={"accountId": self.vorher_aktiv}, headers=self.kopf, timeout=20)
            except requests.RequestException:
                pass

    def wert(self):
        k = next((k for k in self.konten() if str(k["accountId"]) == self.konto), None)
        if not k:
            raise Fehler("Allwetter-Konto nicht mehr gefunden")
        return float(k["balance"]["balance"])        # enthält offene Gewinne und Verluste

    def hebel(self):
        v = self.ruf("GET", "/accounts/preferences")
        self.gegenlaeufig, l = bool(v.get("hedgingMode")), v.get("leverages", {})
        return {k: l.get(k, {}).get("current") for k in ("SHARES", "COMMODITIES")}

    # --- Märkte
    def suchen(self, wort):
        return self.ruf("GET", "/markets", params={"searchTerm": wort}).get("markets", [])

    def markt(self, epic):
        d = self.ruf("GET", f"/markets/{epic}")
        i, r, s = d["instrument"], d.get("dealingRules", {}), d.get("snapshot", {})
        mn = float((r.get("minDealSize") or {}).get("value") or 1)
        schritt = float((r.get("minSizeIncrement") or {}).get("value") or mn)
        return {"epic": epic, "name": i.get("name", epic), "typ": i.get("type"), "waehrung": i.get("currency"), "min": mn,
                "schritt": schritt, "bid": float(s.get("bid") or 0), "ask": float(s.get("offer") or 0),
                "offen": s.get("marketStatus") == "TRADEABLE", "nacht": (i.get("overnightFee") or {}).get("longRate")}

    def positionen(self):
        """{epic: Stück}, Verkaufspositionen negativ."""
        self.sichern()
        aus = {}
        for p in self.ruf("GET", "/positions").get("positions", []):
            e, q = p["market"]["epic"], p["position"]
            aus[e] = aus.get(e, 0) + float(q["size"]) * (1 if q["direction"] == "BUY" else -1)
        return aus

    def order(self, epic, stueck):
        """Kauf (+) oder Teilverkauf (-). Rückgabe Ausführungskurs. Wird nie wiederholt."""
        if any(h != 1 for h in self.hebel().values()):
            raise Fehler("Hebel im Allwetter-Konto ist nicht 1 - nichts gehandelt (bitte einrichten starten)")
        if stueck < 0 and self.gegenlaeufig:
            raise Fehler("Im Allwetter-Konto ist der Hedging-Modus an, damit würde ein Verkauf eine neue Gegenposition öffnen. "
                         "Bitte in der App ausschalten - nichts gehandelt")
        vorher = self.positionen().get(epic, 0)
        if stueck < 0 and vorher + stueck < -1e-9:
            raise Fehler("Verkauf größer als der Bestand - nichts gehandelt")
        self.sichern()
        ref = self.ruf("POST", "/positions", body={"epic": epic, "direction": "BUY" if stueck > 0 else "SELL",
                                                   "size": abs(stueck)}).get("dealReference")
        antwort = {}
        for _ in range(6):
            time.sleep(PAUSE)
            try:
                antwort = self.ruf("GET", f"/confirms/{ref}")
                break
            except Fehler:
                continue
        if antwort.get("dealStatus") == "REJECTED":
            raise Fehler(f"Order abgelehnt: {antwort.get('rejectReason') or antwort.get('reason') or '?'}")
        time.sleep(PAUSE)
        nachher = self.positionen().get(epic, 0)
        if abs(nachher - vorher - stueck) > 1e-6:
            raise Fehler(f"Order {epic} unklar: erwartet {vorher + stueck:g} Stück im Allwetter-Konto, gemeldet {nachher:g}. "
                         "Bitte in der App in allen Konten nachsehen")
        return float(antwort.get("level") or 0)

    def monatskurse(self, epic):
        """{JJJJ-MM: letzter Mittelkurs}"""
        aus = {}
        for p in self.ruf("GET", f"/prices/{epic}", params={"resolution": "WEEK", "max": 220}).get("prices", []):
            c = p.get("closePrice") or {}
            if c.get("bid"):
                aus[(p.get("snapshotTimeUTC") or p["snapshotTime"])[:7].replace("/", "-")] = (c["bid"] + (c.get("ask") or c["bid"])) / 2
        return aus


PAUSE = 1.0


def runden(stueck, m, ab=False):
    """Auf den nächsten handelbaren Schritt runden (ab=True: abrunden), unter der Mindestgröße 0."""
    n = math.floor(stueck / m["schritt"] + (1e-9 if ab else 0.5)) * m["schritt"]
    return round(n, 6) if n >= m["min"] - 1e-9 else 0.0


def mitte(m):
    return (m["bid"] + m["ask"]) / 2


def eur(m, fx):
    """Mittelkurs in Euro."""
    return mitte(m) if m["waehrung"] == "EUR" else mitte(m) / fx


def kurse(cap, epics):
    fx = mitte(cap.markt("EURUSD"))
    if not 0.5 < fx < 2:
        raise Fehler("Kein brauchbarer EURUSD-Kurs")
    return {n: cap.markt(e) for n, e in epics.items()}, fx


def maerkte_finden(cap, wert):
    """Je Baustein den besten passenden Markt. Rückgabe ({baustein: epic}, [Hinweise])."""
    epics, hinweise = {}, []
    fx = mitte(cap.markt("EURUSD"))
    for n, (worte, muster) in SUCHE.items():
        fest = os.getenv(f"AW_{n.upper()}")          # eigene Wahl aus der .env geht vor
        if fest:
            epics[n] = fest.strip()
            continue
        alle = {m["epic"]: m for w in worte for m in cap.suchen(w)}
        for mu in muster:
            passend = []
            for e, m in alle.items():
                if not re.search(mu, (m.get("instrumentName") or "").strip(), re.I):
                    continue
                d = cap.markt(e)
                if d["waehrung"] not in ("EUR", "USD") or not d["ask"]:
                    continue
                if eur(d, fx) * max(d["min"], d["schritt"]) > 0.5 * wert * START[n]:
                    hinweise.append(f"{d['name']}: kleinste Order zu groß für das Depot")
                    continue
                passend.append((d["waehrung"] != "EUR", (d["ask"] - d["bid"]) / d["ask"], e))
            if passend:
                epics[n] = min(passend)[2]
                break
        if n not in epics:
            raise Fehler(f"Keinen Markt für {n} gefunden. In der .env AW_{n.upper()}=<Epic> eintragen")
    return epics, hinweise


def laden():
    try:
        with open(STAND, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError:
        raise Fehler("allwetter_stand.json ist beschädigt - bitte nicht löschen, sondern melden")


def speichern(d):
    with open(STAND + ".neu", "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1, ensure_ascii=False)
    os.replace(STAND + ".neu", STAND)


def neue_gewichte(cap, epics):
    """Gewicht umgekehrt zur Schwankung der letzten 36 vollen Monate, in Euro. None, wenn Kurse fehlen."""
    fx, heute, inv = cap.monatskurse("EURUSD"), date.today().strftime("%Y-%m"), {}
    for n, e in epics.items():
        usd = cap.markt(e)["waehrung"] == "USD"
        k = {m: v / fx[m] if usd else v for m, v in cap.monatskurse(e).items() if m < heute and (not usd or m in fx)}
        ms = sorted(k)[-37:]
        if len(ms) < 31:
            return None
        inv[n] = 1 / statistics.pstdev(k[b] / k[a] - 1 for a, b in zip(ms, ms[1:]))
    return {n: v / sum(inv.values()) for n, v in inv.items()}


def ziel_setzen(d, gewichte, wert, markt, fx, jahr):
    anteil = float(os.getenv("AW_INVESTIERT", "0.97"))    # Rest bleibt für Spread und Schwankung frei
    d.update(gewichte=gewichte, jahr=jahr, fertig=[],
             ziel={n: runden(wert * anteil * g / eur(markt[n], fx), markt[n]) for n, g in gewichte.items()},
             soll_eur={n: wert * anteil * g for n, g in gewichte.items()})
    kosten = {n: s * eur(markt[n], fx) for n, s in d["ziel"].items()}
    for n in sorted(gewichte, key=lambda n: d["soll_eur"][n] - kosten[n]):     # am stärksten aufgerundete zuerst
        if sum(kosten.values()) <= 0.99 * wert:
            break
        d["ziel"][n] = runden(d["soll_eur"][n] / eur(markt[n], fx), markt[n], ab=True)
        kosten[n] = d["ziel"][n] * eur(markt[n], fx)


def papier_wert(d, markt, fx):
    return d["papier"]["geld"] + sum(s * eur(markt[n], fx) for n, s in d["papier"]["stueck"].items())


def handeln(cap, d, markt, fx, trotzdem=False):
    """Bringt das Konto zum Ziel, Verkäufe zuerst. Vergleichsdepot kauft zum selben Zeitpunkt zum Mittelkurs."""
    zeilen, ist = [], cap.positionen()
    offen = [n for n in d["ziel"] if n not in d["fertig"]]
    for n in sorted(offen, key=lambda n: d["ziel"][n] - ist.get(d["epics"][n], 0)):
        m, epic = markt[n], d["epics"][n]
        diff = round(d["ziel"][n] - ist.get(epic, 0), 6)
        if abs(diff) >= m["schritt"] - 1e-9 and abs(diff) >= m["min"] - 1e-9:
            if n in d.get("unklar", []) and not trotzdem:
                zeilen.append(f"⚠️ {n}: letzte Order war unklar. Bitte in der App alle Konten ansehen, dann: python3 allwetter.py lauf --ja")
                continue
            if not m["offen"]:
                zeilen.append(f"⏳ {n}: Markt geschlossen, nächster Versuch beim nächsten Lauf")
                continue
            try:
                kurs = cap.order(epic, diff)
            except Fehler as e:
                zeilen.append(f"⚠️ {n}: {e}")
                if "unklar" in str(e) or "nicht erreichbar" in str(e):
                    d["unklar"] = sorted({*d.get("unklar", []), n})      # nie blind wiederholen
                    speichern(d)
                    break
                continue
            zeilen.append(f"{'🟢 gekauft' if diff > 0 else '🔴 verkauft'}: {n} {abs(diff):g} Stück {m['name']} zu {kurs or mitte(m):g}")
        else:
            d["ziel"][n] = ist.get(epic, 0)          # Unterschied kleiner als die kleinste Order
        d["unklar"] = [x for x in d.get("unklar", []) if x != n]
        p = d["papier"]
        alt, neu = p["stueck"].get(n, 0), d["soll_eur"][n] / eur(m, fx)
        p["geld"] -= (neu - alt) * eur(m, fx)
        p["stueck"][n] = neu
        d["fertig"].append(n)
        speichern(d)                                 # nach jeder Order sichern
    return zeilen


def bericht(cap, d, markt, fx, wert):
    pw, s = papier_wert(d, markt, fx), d["start_wert"]
    ist = cap.positionen()
    z = [f"🌦 ALLWETTER seit {date.fromisoformat(d['start']):%d.%m.%Y}",
         f"Capital-Demokonto: {wert:.2f} € ({wert - s:+.2f} € / {100 * (wert / s - 1):+.2f} %)",
         f"Dasselbe ohne Kosten: {pw:.2f} € ({round(pw - s, 2) + 0.0:+.2f} €)",
         f"Kosten und Rundung bei Capital: {wert - pw:+.2f} €", ""]
    for n, e in d["epics"].items():
        w = ist.get(e, 0) * eur(markt[n], fx)
        z.append(f"{n}: {w:.0f} € = {100 * w / wert:.0f} % (Ziel {100 * d['gewichte'][n]:.0f} %)")
    andere = [f"{k['accountName']}: {float(k['balance']['balance']):.2f} €" for k in cap.konten() if str(k["accountId"]) != cap.konto]
    if andere:
        z += ["", "Deine anderen Demo-Konten:"] + andere
    z.append(f"\nNächstes Umschichten: Januar {d['jahr'] + 1}")
    return "\n".join(z), pw


def plan(markt, fx, wert, gewichte):
    probe = {}
    ziel_setzen(probe, gewichte, wert, markt, fx, START_JAHR)
    z = []
    for n, m in markt.items():
        spread = 100 * (m["ask"] - m["bid"]) / m["ask"] if m["ask"] else 0
        st = probe["ziel"][n]
        z.append(f"{n} (Ziel {100 * gewichte[n]:.1f} %)\n   {m['name']} [{m['epic']}], {m['waehrung']}\n"
                 f"   {st:g} Stück = {st * eur(m, fx):.0f} €, Spread {spread:.2f} %, Übernacht mit Hebel {m['nacht'] if m['nacht'] is not None else '?'} %, "
                 f"Markt {'offen' if m['offen'] else 'geschlossen'}")
    return "\n".join(z)


def cmd_pruefen(cap, a):
    k = cap.konto_waehlen()
    wert = cap.wert()
    epics, hinweise = maerkte_finden(cap, wert)
    markt, fx = kurse(cap, epics)
    print(f"ALLWETTER {VERSION} - nur Prüfung, nichts gehandelt\nKonto „{k['accountName']}“: {wert:.2f} €, "
          f"offene Positionen: {len(cap.positionen())}\nHebel jetzt: Aktien/ETF {cap.hebel()['SHARES']}, Rohstoffe {cap.hebel()['COMMODITIES']} "
          f"(„einrichten“ stellt beide auf 1)\n\n{plan(markt, fx, wert, START)}")
    for h in sorted(set(hinweise)):
        print("Hinweis:", h)


def cmd_einrichten(cap, a):
    d = laden()
    if d.get("ziel"):
        raise Fehler("Allwetter ist schon eingerichtet. Neu beginnen: erst „verkaufen --ja“")
    cap.konto_waehlen()
    if cap.positionen():
        raise Fehler("Im Allwetter-Konto liegen schon Positionen. Es muss leer sein, damit nichts Fremdes angefasst wird")
    wert = cap.wert()
    if wert < 500:
        raise Fehler(f"Nur {wert:.2f} € im Konto - für vier Bausteine sind mindestens 500 € nötig")
    epics, _ = maerkte_finden(cap, wert)
    # Hebel nur im eigenen Konto ändern und prüfen, dass die anderen Konten unverändert bleiben
    mein = cap.konto
    fremd = [str(k["accountId"]) for k in cap.konten() if str(k["accountId"]) != mein]

    def alle_hebel():
        h = {}
        for f in fremd:
            cap.konto = f
            cap.sichern()
            h[f] = cap.hebel()
        cap.konto = mein
        cap.sichern()
        return h
    alt, vorher = cap.hebel(), alle_hebel()
    if any(v != 1 for v in alt.values()):
        cap.ruf("PUT", "/accounts/preferences", body={"leverages": {"SHARES": 1, "COMMODITIES": 1}})
        time.sleep(PAUSE)
    if alle_hebel() != vorher:
        cap.ruf("PUT", "/accounts/preferences", body={"leverages": alt})
        raise Fehler("Der Hebel gilt bei Capital.com für alle Konten zugleich. Ich habe ihn zurückgestellt, "
                     "damit NEXUS nicht betroffen ist, und nichts eingerichtet")
    if any(v != 1 for v in cap.hebel().values()):
        raise Fehler("Capital.com hat den Hebel 1 nicht übernommen")
    markt, fx = kurse(cap, epics)
    d = {"version": VERSION, "start": date.today().isoformat(), "start_wert": wert, "epics": epics,
         "papier": {"geld": wert, "stueck": {}}}
    ziel_setzen(d, START, wert, markt, fx, START_JAHR)
    leer = [n for n, s in d["ziel"].items() if not s]
    if leer:
        raise Fehler(f"Das Depot ist zu klein für: {', '.join(leer)}")
    speichern(d)
    print(plan(markt, fx, wert, START))
    print("\n✅ Eingerichtet, Hebel 1. Gekauft wird beim nächsten „lauf“, sobald die Märkte offen sind.")


def cmd_lauf(cap, a):
    d = laden()
    if not d.get("ziel"):
        raise Fehler("Noch nicht eingerichtet - zuerst: python3 allwetter.py einrichten")
    if d.get("angehalten"):
        print("Allwetter ist angehalten.")
        return
    cap.konto_waehlen()
    markt, fx = kurse(cap, d["epics"])
    if not all(m["bid"] and m["ask"] for m in markt.values()):
        print("Nicht alle Märkte liefern gerade Kurse - nächster Versuch beim nächsten Lauf.")
        return
    zeilen, wert, heute = [], cap.wert(), date.today()
    fremd = [e for e in cap.positionen() if e not in d["epics"].values()]
    if fremd and d.get("fremd") != fremd:
        zeilen.append(f"⚠️ Fremde Positionen im Allwetter-Konto: {', '.join(fremd)}. Ich fasse sie nicht an, sie verfälschen aber den Vergleich.")
    d["fremd"] = fremd
    if heute.year > d["jahr"] and heute.month == 1 and len(d["fertig"]) == len(d["ziel"]) and all(m["offen"] for m in markt.values()):
        g = neue_gewichte(cap, d["epics"])
        zeilen.append("📅 Jährliches Umschichten" + ("" if g else " (zu wenig Kursdaten, Gewichte bleiben wie im Vorjahr)"))
        alt_soll = {n: s * eur(markt[n], fx) for n, s in d["papier"]["stueck"].items()}
        pw = papier_wert(d, markt, fx)
        ziel_setzen(d, g or d["gewichte"], wert, markt, fx, heute.year)
        d["soll_eur"] = {n: v * pw / wert for n, v in d["soll_eur"].items()}     # Vergleichsdepot mit seinem eigenen Wert
        zeilen += [f"   {n}: {100 * v / pw:.0f} % → {100 * d['gewichte'][n]:.0f} %" for n, v in alt_soll.items()]
        speichern(d)
    vorher = len(d["fertig"])
    zeilen += handeln(cap, d, markt, fx, a.ja)
    ist = cap.positionen()
    abw = [n for n in d["fertig"] if abs(ist.get(d["epics"][n], 0) - d["ziel"][n]) >= markt[n]["schritt"] - 1e-9]
    if abw and d.get("abweichung") != abw:
        zeilen.append(f"⚠️ Bestand weicht ab bei: {', '.join(abw)} (von Hand geändert?). Ich kaufe nicht nach, erst wieder im Januar.")
    d["abweichung"] = abw
    wert = cap.wert()
    text, pw = bericht(cap, d, markt, fx, wert)
    woche = f"{heute.isocalendar()[0]}-{heute.isocalendar()[1]}"
    neu = not os.path.exists(VERLAUF)
    with open(VERLAUF, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if neu:
            w.writerow(["zeit", "capital", "ohne_kosten", *d["epics"], "eurusd"])
        w.writerow([f"{datetime.now():%Y-%m-%d %H:%M}", f"{wert:.2f}", f"{pw:.2f}", *(f"{mitte(markt[n]):g}" for n in d["epics"]), f"{fx:.5f}"])
    # Fehlermeldungen nur einmal je Text, Wochenbericht am Freitag
    wichtig = [z for z in zeilen if not z.startswith("⏳")]
    if (wichtig and wichtig != d.get("letzte")) or len(d["fertig"]) > vorher or (heute.weekday() == 4 and d.get("woche") != woche):
        melden("\n".join(zeilen + ([""] if zeilen else [])) + text)
        if heute.weekday() == 4:
            d["woche"] = woche
    else:
        print("\n".join(zeilen + [text]))
    d["letzte"] = wichtig
    speichern(d)


def cmd_status(cap, a):
    d = laden()
    if not d.get("ziel"):
        raise Fehler("Noch nicht eingerichtet")
    cap.konto_waehlen()
    markt, fx = kurse(cap, d["epics"])
    text, _ = bericht(cap, d, markt, fx, cap.wert())
    fehlt = [n for n in d["ziel"] if n not in d["fertig"]]
    text += f"\nNoch nicht gekauft: {', '.join(fehlt)}" if fehlt else ""
    melden(text) if a.telegram else print(text)


def cmd_verkaufen(cap, a):
    if not a.ja:
        raise Fehler("Zur Sicherheit: python3 allwetter.py verkaufen --ja")
    d = laden()
    cap.konto_waehlen()
    rest = 0
    for n, e in d.get("epics", {}).items():
        st = cap.positionen().get(e, 0)
        if st > 0:
            if not cap.markt(e)["offen"]:
                print(f"⏳ {n}: Markt geschlossen, später nochmal starten")
                rest += 1
                continue
            cap.order(e, -st)
            print(f"🔴 {n}: {st:g} Stück verkauft")
    d["angehalten"] = True
    speichern(d)
    if not rest:
        os.replace(STAND, os.path.join(HIER, f"allwetter_stand_alt_{datetime.now():%Y%m%d_%H%M%S}.json"))
        print("Alles geschlossen, Allwetter ist beendet.")


def main():
    ap = argparse.ArgumentParser(description="Allwetter-Depot im Capital.com-Demokonto")
    ap.add_argument("befehl", choices=["pruefen", "einrichten", "lauf", "status", "verkaufen"])
    ap.add_argument("--telegram", action="store_true")
    ap.add_argument("--ja", action="store_true")
    ap.add_argument("--env", default=os.path.join(HIER, ".env"))
    a = ap.parse_args()
    env_laden(a.env)
    cap = None
    try:
        cap = Capital()
        globals()[f"cmd_{a.befehl}"](cap, a)
    except Fehler as e:
        if a.befehl == "lauf":
            melden(f"⚠️ ALLWETTER: {e}")
        else:
            print(f"⚠️ {e}")
        sys.exit(1)
    finally:
        if cap:
            cap.zurueck()


if __name__ == "__main__":
    main()
