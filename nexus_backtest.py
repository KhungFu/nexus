#!/usr/bin/env python3
"""
NEXUS-Backtest (v16.4) - welche EINSTIEGSREGEL hätte mit welchem AUSSTIEG am besten funktioniert?

Nur lesend: holt Tages- und 4-Stunden-Kerzen von Capital.com (eigene Anmeldung, kein Kontowechsel,
keine Order) und rechnet fünf Einstiegsregeln mit fünf Ausstiegsregeln nach. Dazu: Übernachtkosten,
Nachbarwerte der Parameter (Glückstreffer-Prüfung) und ein Depot mit höchstens 5 Positionen in Euro.

  python3 nexus_backtest.py                      # alle TRADING_ASSETS, 2 Jahre
  python3 nexus_backtest.py --tage 365           # nur 1 Jahr
  python3 nexus_backtest.py --maerkte GOLD,SILVER
  python3 nexus_backtest.py --telegram           # Kurzfassung zusätzlich an Telegram
  python3 nexus_backtest.py --neu                # Kerzen neu laden statt aus dem Zwischenspeicher
  python3 nexus_backtest.py --risiko 0.5 --depot 2000 --swap 0.02   # Euro-Rechnung und Swap je Tag in %

Ergebnis in R: 1 R = Abstand Einstieg -> Anfangs-Stop. Spread ist enthalten (Kauf zum Ask, Verkauf zum Bid),
Swap als Schätzung (--swap, % des Positionswerts je Tag). Geprüft wird in zwei Zeithälften:
Teil A (ältere 60 %) und Teil B (neuere 40 %). Eine Regel taugt nur, wenn sie in BEIDEN Teilen im Plus ist.
"""
import argparse
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone

VERSION = "1.1 (NEXUS v16.4.1)"
HIER = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HIER, "bt_cache")
BERICHT = os.path.join(HIER, "nexus_backtest_bericht.txt")

GRUPPEN = {
    "Metalle": {"GOLD", "SILVER", "PLATINUM", "PALLADIUM", "COPPER", "ALUMINUM", "ZINC", "NICKEL"},
    "Energie": {"OIL_CRUDE", "OIL_BRENT", "NATURAL_GAS", "HEATING_OIL", "GASOLINE"},
    "Agrar": {"WHEAT", "CORN", "SOYBEANS", "COFFEE", "SUGAR", "COTTON", "COCOA"},
}


# ---------------------------------------------------------------- Einstellungen
def env_laden(pfad):
    werte = {}
    try:
        with open(pfad, encoding="utf-8") as f:
            for zeile in f:
                zeile = zeile.strip()
                if not zeile or zeile.startswith("#") or "=" not in zeile:
                    continue
                k, v = zeile.split("=", 1)
                werte[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    for k, v in werte.items():
        os.environ.setdefault(k, v)
    return werte


def zahl(name, std):
    try:
        return float(os.getenv(name, std))
    except ValueError:
        return float(std)


# ---------------------------------------------------------------- Capital.com (nur lesen)
class Capital:
    def __init__(self):
        import requests
        self.rq = requests
        self.url = (os.getenv("CAPITAL_URL") or "https://demo-api-capital.backend-capital.com/api/v1").rstrip("/")
        self.key, self.ident, self.pw = os.getenv("CAPITAL_API_KEY"), os.getenv("CAPITAL_IDENTIFIER"), os.getenv("CAPITAL_PASSWORD")
        if not (self.key and self.ident and self.pw):
            raise SystemExit("CAPITAL_API_KEY / CAPITAL_IDENTIFIER / CAPITAL_PASSWORD fehlen in der .env")
        self.kopf, self.zeit = None, 0.0

    def _anmelden(self):
        r = self.rq.post(f"{self.url}/session", json={"identifier": self.ident, "password": self.pw},
                         headers={"X-CAP-API-KEY": self.key, "Content-Type": "application/json"}, timeout=15)
        if r.status_code != 200:
            raise SystemExit(f"Anmeldung bei Capital.com abgelehnt: HTTP {r.status_code}")
        self.kopf = {"X-CAP-API-KEY": self.key, "CST": r.headers.get("CST"),
                     "X-SECURITY-TOKEN": r.headers.get("X-SECURITY-TOKEN")}
        self.zeit = time.time()

    def preise(self, epic, aufl, von=None, bis=None, maxi=1000):
        if not self.kopf or time.time() - self.zeit > 480:
            self._anmelden()
        p = {"resolution": aufl, "max": maxi}
        if von:
            p["from"] = von.strftime("%Y-%m-%dT%H:%M:%S")
        if bis:
            p["to"] = bis.strftime("%Y-%m-%dT%H:%M:%S")
        for versuch in range(3):
            r = self.rq.get(f"{self.url}/prices/{epic}", headers=self.kopf, params=p, timeout=20)
            if r.status_code == 200:
                time.sleep(0.15)
                return r.json().get("prices", [])
            if r.status_code == 401:
                self._anmelden()
            elif r.status_code == 429:
                time.sleep(2 + versuch * 2)
            else:
                return []
        return []


def _kerze(p):
    def seite(feld, s):
        v = (p.get(feld) or {}).get(s)
        return float(v) if v is not None else None
    b = [seite(f, "bid") for f in ("openPrice", "highPrice", "lowPrice", "closePrice")]
    a = [seite(f, "ask") for f in ("openPrice", "highPrice", "lowPrice", "closePrice")]
    if None in b:
        return None
    if None in a:
        a = b
    t = p.get("snapshotTimeUTC") or p.get("snapshotTime")
    return {"t": t[:19].replace("/", "-"), "b": b, "a": a}


def kerzen_laden(cap, epic, aufl, tage, neu=False):
    """DAY in einem Abruf, HOUR_4 in Fenstern von 150 Tagen. Zwischenspeicher 12 Stunden."""
    os.makedirs(CACHE, exist_ok=True)
    datei = os.path.join(CACHE, f"{epic}_{aufl}_{tage}.json")
    if not neu and os.path.exists(datei) and time.time() - os.path.getmtime(datei) < 12 * 3600:
        with open(datei, encoding="utf-8") as f:
            return json.load(f)
    jetzt = datetime.now(timezone.utc).replace(tzinfo=None)
    roh = []
    if aufl == "DAY":
        roh = cap.preise(epic, "DAY", maxi=min(1000, tage + 260))
    else:
        bis = jetzt
        start = jetzt - timedelta(days=tage)
        while bis > start:
            von = max(start, bis - timedelta(days=150))
            roh = cap.preise(epic, aufl, von=von, bis=bis) + roh
            bis = von
    k, gesehen = [], set()
    for p in roh:
        x = _kerze(p)
        if x and x["t"] not in gesehen:
            gesehen.add(x["t"])
            k.append(x)
    k.sort(key=lambda x: x["t"])
    with open(datei, "w", encoding="utf-8") as f:
        json.dump(k, f)
    return k


# ---------------------------------------------------------------- Indikatoren (auf Mittelkursen)
def sma(w, n):
    out, s = [None] * len(w), 0.0
    for i, x in enumerate(w):
        s += x
        if i >= n:
            s -= w[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(w, n):
    out, e, a = [None] * len(w), None, 2 / (n + 1)
    for i, x in enumerate(w):
        if i == n - 1:
            e = sum(w[:n]) / n
        elif i >= n:
            e = x * a + e * (1 - a)
        out[i] = e
    return out


def rsi(w, n=14):
    out = [None] * len(w)
    if len(w) <= n:
        return out
    g = [max(0.0, w[i] - w[i - 1]) for i in range(1, len(w))]
    v = [max(0.0, w[i - 1] - w[i]) for i in range(1, len(w))]
    ag, av = sum(g[:n]) / n, sum(v[:n]) / n
    for i in range(n, len(w)):
        if i > n:
            ag = (ag * (n - 1) + g[i - 1]) / n
            av = (av * (n - 1) + v[i - 1]) / n
        out[i] = 100.0 if av == 0 else 100 - 100 / (1 + ag / av)
    return out


def atr(h, l, c, n=14):
    out = [None] * len(c)
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]
    if len(c) < n:
        return out
    a = sum(tr[:n]) / n
    out[n - 1] = a
    for i in range(n, len(c)):
        a = (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def adx(h, l, c, n=14):
    out = [None] * len(c)
    if len(c) < 2 * n + 1:
        return out
    pdm, ndm, tr = [0.0], [0.0], [h[0] - l[0]]
    for i in range(1, len(c)):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm.append(up if up > dn and up > 0 else 0.0)
        ndm.append(dn if dn > up and dn > 0 else 0.0)
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    s_tr, s_p, s_n = sum(tr[1:n + 1]), sum(pdm[1:n + 1]), sum(ndm[1:n + 1])
    dxs = []
    for i in range(n + 1, len(c)):
        s_tr = s_tr - s_tr / n + tr[i]
        s_p = s_p - s_p / n + pdm[i]
        s_n = s_n - s_n / n + ndm[i]
        if s_tr <= 0:
            dxs.append(0.0)
        else:
            pdi, ndi = 100 * s_p / s_tr, 100 * s_n / s_tr
            dxs.append(0.0 if pdi + ndi == 0 else 100 * abs(pdi - ndi) / (pdi + ndi))
        if len(dxs) == n:
            a = sum(dxs) / n
            out[i] = a
        elif len(dxs) > n:
            a = (out[i - 1] * (n - 1) + dxs[-1]) / n
            out[i] = a
    return out


def supertrend(h, l, c, n=10, m=3.0):
    """Richtung je Tag: +1 aufwärts, -1 abwärts (None am Anfang)."""
    a = atr(h, l, c, n)
    rich, ob, ub = [None] * len(c), None, None
    for i in range(len(c)):
        if a[i] is None:
            continue
        mid = (h[i] + l[i]) / 2
        bo, bu = mid + m * a[i], mid - m * a[i]
        if ob is None:
            ob, ub, rich[i] = bo, bu, 1
            continue
        ob = bo if (bo < ob or c[i - 1] > ob) else ob
        ub = bu if (bu > ub or c[i - 1] < ub) else ub
        vor = rich[i - 1] or 1
        rich[i] = 1 if (vor == -1 and c[i] > ob) else (-1 if (vor == 1 and c[i] < ub) else vor)
    return rich


# ---------------------------------------------------------------- Einstiegsregeln (Tagesschluss -> Einstieg danach)
EINSTIEGE = {
    "E1": "Heutige Bot-Regel (MA 9/26 + ADX>20 + RSI)",
    "E2": "Bot-Regel nur in Trendrichtung (EMA 50/200)",
    "E3": "Ausbruch 20-Tage-Hoch/-Tief (Turtle)",
    "E4": "Supertrend-Wechsel (10, 3)",
    "E5": "RSI(2)-Rücksetzer im Trend (EMA 200)",
}


def signale(tag, ema_lang=200):
    """Richtung je Tag und Regel (None = kein Signal). E1, E2, E5 gelten jeden Tag, an dem sie erfüllt sind."""
    c = [(x["b"][3] + x["a"][3]) / 2 for x in tag]
    h = [(x["b"][1] + x["a"][1]) / 2 for x in tag]
    l = [(x["b"][2] + x["a"][2]) / 2 for x in tag]
    ma9, ma26 = sma(c, 9), sma(c, 26)
    ax, r14, r2 = adx(h, l, c), rsi(c, 14), rsi(c, 2)
    e50, el = ema(c, 50), ema(c, ema_lang)
    st = supertrend(h, l, c)
    s = {k: [None] * len(c) for k in EINSTIEGE}
    for i in range(1, len(c)):
        if None not in (ma9[i], ma26[i], ax[i], r14[i]):
            d = "BUY" if ma9[i] > ma26[i] else "SELL" if ma9[i] < ma26[i] else None
            ok = d and ax[i] > 20 and ((d == "BUY" and r14[i] < 70) or (d == "SELL" and r14[i] > 30))
            if ok:
                s["E1"][i] = d
                if el[i] is not None and i >= 5 and e50[i - 5] is not None:
                    trend_auf = c[i] > el[i] and e50[i] > e50[i - 5]
                    trend_ab = c[i] < el[i] and e50[i] < e50[i - 5]
                    if (d == "BUY" and trend_auf) or (d == "SELL" and trend_ab):
                        s["E2"][i] = d
        if i >= 20:
            hoch, tief = max(h[i - 20:i]), min(l[i - 20:i])
            s["E3"][i] = "BUY" if c[i] > hoch else "SELL" if c[i] < tief else None
        if st[i] is not None and st[i - 1] is not None and st[i] != st[i - 1]:
            s["E4"][i] = "BUY" if st[i] == 1 else "SELL"
        if el[i] is not None and r2[i] is not None:
            if c[i] > el[i] and r2[i] < 10:
                s["E5"][i] = "BUY"
            elif c[i] < el[i] and r2[i] > 90:
                s["E5"][i] = "SELL"
    return s, atr(h, l, c, 14)


# ---------------------------------------------------------------- Ausstiegsregeln (auf 4-Stunden-Kerzen)
AUSSTIEGE = {
    "X1": "Heute (Stufen + Stop auf Einstieg)",
    "X2": "Fester Stop/Ziel 1:2",
    "X3": "Nachgezogener ATR-Stop (Chandelier)",
    "X4": "Hälfte bei +1 R, Rest Chandelier",
    "X5": "Chandelier + 50 % Gewinnsicherung",
}
STD_PARAM = {"sl": 2.0, "trail": 3.0, "ema": 200}


def handel(k4, start, side, atr_d, atr_h, art, sl_m=2.0, trail_m=3.0, swap=0.0):
    """Simuliert einen Trade ab Kerze start. Rückgabe (R, Index Ende, Grund).
    Konservativ: in einer Kerze zuerst der Stop, dann Ziel/Teilverkauf; Nachziehen wirkt ab der nächsten Kerze.
    X3: Stop sl_m x Tages-ATR, danach trail_m x Tages-ATR hinter dem besten Kurs, kein Ziel.
    X4: wie X3, aber bei +1 R die Hälfte verkaufen und den Stop auf den Einstieg.
    X5: wie X3, und ab +1 R wird mindestens die Hälfte des besten Buchgewinns gesichert."""
    vz = 1 if side == "BUY" else -1
    k0 = k4[start]
    entry = k0["a"][0] if side == "BUY" else k0["b"][0]
    if art == "X1":
        dist = min(zahl("SL_ATR_MULT", 0.75) * atr_d, entry * zahl("SL_MAX_PCT", 6.0) / 100)
        tp_d, max_kerzen = 3 * dist, 20 * 6
    elif art == "X2":
        dist, tp_d, max_kerzen = 1.5 * atr_d, 3.0 * atr_d, 20 * 6
    else:
        dist, tp_d, max_kerzen = sl_m * atr_d, None, 60 * 6
    if dist <= 0:
        return None
    sl, tp, R = entry - vz * dist, (entry + vz * tp_d if tp_d else None), dist
    rest, erl, stufen, peak, halb = 1.0, 0.0, [], entry, False
    mults = [zahl("MIRROR_TP_LEVEL_1_MULT", 1.0), zahl("MIRROR_TP_LEVEL_2_MULT", 2.0),
             zahl("MIRROR_TP_LEVEL_3_MULT", 3.0)] if os.getenv("MIRROR_TP_ENABLED", "true").lower() == "true" else []
    anteil = zahl("MIRROR_TP_CLOSE_PCT", 25.0) / 100

    def fertig(r, j, grund):
        tage = (j - start + 1) / 6
        return r - tage * swap / 100 * entry / R, j, grund

    ende = min(len(k4), start + max_kerzen)
    for j in range(start, ende):
        k = k4[j]
        o, hi, lo = (k["b"][0], k["b"][1], k["b"][2]) if side == "BUY" else (k["a"][0], k["a"][1], k["a"][2])
        gegen, fuer = (lo, hi) if side == "BUY" else (hi, lo)
        if vz * (gegen - sl) <= 0:
            fill = sl if j == start else (min(o, sl) if side == "BUY" else max(o, sl))
            return fertig(erl + rest * vz * (fill - entry) / R, j, "Stop")
        if tp is not None and vz * (fuer - tp) >= 0:
            return fertig(erl + rest * vz * (tp - entry) / R, j, "Ziel")
        if art == "X1":
            for i, m in enumerate(mults):
                if i < len(stufen):
                    continue
                lvl = entry + vz * atr_h * m
                if vz * (fuer - lvl) < 0:
                    break
                a = min(anteil, rest)
                erl += a * vz * (lvl - entry) / R
                rest -= a
                stufen.append(lvl)
            if rest <= 1e-9:
                return fertig(erl, j, "Stufen")
            n = len(stufen)
            ziel = entry * (1 + vz * 0.0003) if n == 1 else (stufen[n - 2] if n >= 2 else None)
            if ziel is not None and vz * (ziel - sl) > 0:
                sl = ziel
            peak = max(peak, hi) if side == "BUY" else min(peak, lo)
            if vz * (peak - entry) / entry * 100 >= 1.5:
                t = peak * (1 - vz * 0.05)
                if vz * (t - sl) > 0:
                    sl = t
        elif art in ("X3", "X4", "X5"):
            if art == "X4" and not halb and vz * (fuer - (entry + vz * R)) >= 0:
                erl += 0.5 * 1.0
                rest, halb = 0.5, True
                be = entry * (1 + vz * 0.0003)
                if vz * (be - sl) > 0:
                    sl = be
            peak = max(peak, hi) if side == "BUY" else min(peak, lo)
            ziele = [peak - vz * trail_m * atr_d]
            gewinn = vz * (peak - entry)
            if art == "X5" and gewinn >= R:
                ziele.append(entry + vz * 0.5 * gewinn)
            for t in ziele:
                if vz * (t - sl) > 0:
                    sl = t
    j = ende - 1
    k = k4[j]
    schluss = k["b"][3] if side == "BUY" else k["a"][3]
    return fertig(erl + rest * vz * (schluss - entry) / R, j, "Zeit" if j < len(k4) - 1 else "offen")


def markt_testen(sym, tag, k4, kombis, swap):
    """kombis: Liste (name, e, x, param). Rückgabe Liste von Trades (dict) mit 'k' = Kombinationsname."""
    if len(tag) < 60 or len(k4) < 100:
        return []
    import bisect
    k4_t = [x["t"] for x in k4]
    atr4 = atr([(x["b"][1] + x["a"][1]) / 2 for x in k4], [(x["b"][2] + x["a"][2]) / 2 for x in k4],
               [(x["b"][3] + x["a"][3]) / 2 for x in k4], 14)
    nach_tag = [bisect.bisect_left(k4_t, (datetime.strptime(t["t"][:10], "%Y-%m-%d") + timedelta(days=1))
                                   .strftime("%Y-%m-%dT%H:%M:%S")) for t in tag]
    sig_cache, trades = {}, []
    for name, e, x, prm in kombis:
        if prm["ema"] not in sig_cache:
            sig_cache[prm["ema"]] = signale(tag, prm["ema"])
        sig, tatr = sig_cache[prm["ema"]]
        frei_ab = 0
        for i, d in enumerate(sig[e]):
            if not d or tatr[i] is None:
                continue
            j = nach_tag[i]
            if j >= len(k4) - 1 or j < frei_ab or j == 0 or atr4[j - 1] is None:
                continue
            erg = handel(k4, j, d, tatr[i], atr4[j - 1] / 2, x, prm["sl"], prm["trail"], swap)
            if not erg:
                continue
            r, ende, grund = erg
            trades.append({"k": name, "sym": sym, "e": e, "x": x, "dir": d, "t": k4[j]["t"], "ende": k4[ende]["t"],
                           "r": r, "grund": grund, "tage": (ende - j + 1) / 6})
            frei_ab = ende + 6
    return trades


# ---------------------------------------------------------------- Auswertung
def kennzahlen(ts):
    if not ts:
        return None
    rs = [t["r"] for t in ts]
    gew = sum(r for r in rs if r > 0)
    verl = -sum(r for r in rs if r < 0)
    kum, top, dd = 0.0, 0.0, 0.0
    for t in sorted(ts, key=lambda t: t["ende"]):
        kum += t["r"]
        top = max(top, kum)
        dd = max(dd, top - kum)
    return {"n": len(rs), "quote": 100 * sum(1 for r in rs if r > 0.02) / len(rs), "schnitt": sum(rs) / len(rs),
            "summe": sum(rs), "pf": (gew / verl) if verl > 0 else float("inf"), "dd": dd,
            "tage": sum(t["tage"] for t in ts) / len(ts)}


def portfolio(ts, risiko_eur, max_pos=5):
    """Trades in zeitlicher Reihenfolge, höchstens max_pos gleichzeitig und je Markt einer. Ergebnis in Euro."""
    offen, genommen = [], []
    for t in sorted(ts, key=lambda t: t["t"]):
        offen = [o for o in offen if o["ende"] > t["t"]]
        if len(offen) >= max_pos or any(o["sym"] == t["sym"] for o in offen):
            continue
        offen.append(t)
        genommen.append(t)
    if not genommen:
        return None
    kum, top, dd = 0.0, 0.0, 0.0
    for t in sorted(genommen, key=lambda t: t["ende"]):
        kum += t["r"] * risiko_eur
        top = max(top, kum)
        dd = max(dd, top - kum)
    return {"n": len(genommen), "eur": kum, "dd": dd, "schnitt": kum / len(genommen)}


def gruppe(sym):
    return next((g for g, m in GRUPPEN.items() if sym in m), "Sonstige")


def bericht(alle, teilung, maerkte, a, risiko_eur):
    z = [f"NEXUS-Backtest {VERSION} | {datetime.now():%d.%m.%Y %H:%M} | {len(maerkte)} Märkte | {a.tage} Tage",
         f"1 R = Abstand Einstieg -> Anfangs-Stop. Spread enthalten, Swap geschätzt mit {a.swap:g} % je Tag.",
         f"Teil A = bis {teilung[:10]} (ältere 60 %), Teil B = danach (neuere 40 %).",
         f"Standard: Stop {STD_PARAM['sl']:g} x Tages-ATR, Nachziehen {STD_PARAM['trail']:g} x ATR, Trend EMA {STD_PARAM['ema']}.", ""]
    z.append("1) ALLE KOMBINATIONEN (Standardwerte)")
    z.append("   Kombination                                      Trades Treffer  Ø R    Summe R  Faktor  Rückgang | A Ø R (n)    | B Ø R (n)    | Tage")
    zeilen = []
    for e in EINSTIEGE:
        for x in AUSSTIEGE:
            name = f"{e}+{x}"
            ts = [t for t in alle if t["k"] == name]
            k = kennzahlen(ts)
            if not k:
                continue
            ka = kennzahlen([t for t in ts if t["t"] < teilung])
            kb = kennzahlen([t for t in ts if t["t"] >= teilung])
            zeilen.append((name, k, ka, kb))
            pf = "∞" if k["pf"] == float("inf") else f"{k['pf']:.2f}"
            z.append(f"   {name:<6} {EINSTIEGE[e][:20]:<20} / {AUSSTIEGE[x][:18]:<18} {k['n']:>5}  {k['quote']:4.0f} %  "
                     f"{k['schnitt']:+.3f}  {k['summe']:+8.1f}  {pf:>5}  {k['dd']:6.1f} R | "
                     f"{(ka['schnitt'] if ka else 0):+.3f} ({ka['n'] if ka else 0:>4}) | "
                     f"{(kb['schnitt'] if kb else 0):+.3f} ({kb['n'] if kb else 0:>4}) | {k['tage']:.1f}")
    z.append("   " + " | ".join(f"{k} = {v}" for k, v in EINSTIEGE.items()))
    z.append("   " + " | ".join(f"{k} = {v}" for k, v in AUSSTIEGE.items()))
    z.append("")
    gut = [r for r in zeilen if r[2] and r[3] and r[2]["schnitt"] > 0 and r[3]["schnitt"] > 0
           and r[2]["n"] >= 30 and r[3]["n"] >= 20]
    gut.sort(key=lambda r: min(r[2]["schnitt"], r[3]["schnitt"]), reverse=True)

    z.append("2) JE MARKTGRUPPE (Ø R je Trade)")
    namen = [r[0] for r in zeilen]
    z.append("   Gruppe     " + " ".join(f"{n:>6}" for n in namen))
    for g in list(GRUPPEN) + ["Sonstige"]:
        w = []
        for n in namen:
            k = kennzahlen([t for t in alle if t["k"] == n and gruppe(t["sym"]) == g])
            w.append(f"{k['schnitt']:+.2f}" if k else "  -  ")
        z.append(f"   {g:<10} " + " ".join(f"{x:>6}" for x in w))
    z.append("")

    z.append("3) GLÜCKSTREFFER-PRÜFUNG: Einstieg E2 mit Nachbarwerten (Ø R je Trade, alle / nur Metalle; "
             "* = in Teil A und B im Plus)")
    for x in ("X3", "X4", "X5"):
        z.append(f"   {x} {AUSSTIEGE[x]}")
        z.append("     Stop  Nachziehen |  EMA 200 alle   Metalle  |  EMA 100 alle   Metalle")
        for slm in (1.5, 2.0, 2.5):
            for tr in (2.5, 3.0, 3.5):
                teile = []
                for em in (200, 100):
                    name = f"G-{x}-{slm}-{tr}-{em}"
                    ts = [t for t in alle if t["k"] == name]
                    k, km = kennzahlen(ts), kennzahlen([t for t in ts if gruppe(t["sym"]) == "Metalle"])
                    ka = kennzahlen([t for t in ts if t["t"] < teilung])
                    kb = kennzahlen([t for t in ts if t["t"] >= teilung])
                    stern = "*" if ka and kb and ka["schnitt"] > 0 and kb["schnitt"] > 0 else " "
                    teile.append(f"{(k['schnitt'] if k else 0):+.3f}{stern}({k['n'] if k else 0:>3})  "
                                 f"{(km['schnitt'] if km else 0):+.3f}")
                z.append(f"     {slm:>4}  {tr:>9}  |  " + "  |  ".join(teile))
    z.append("   Gut ist ein Bereich, in dem fast alle Nachbarwerte im Plus sind - nicht der eine beste Wert.")
    z.append("")

    z.append(f"4) DEPOT IN EURO: höchstens 5 Positionen, je Markt eine, Risiko {a.risiko:g} % von {a.depot:g} € "
             f"= {risiko_eur:.2f} € je Trade (ohne Zinseszins)")
    auswahl = [r[0] for r in gut[:4]]
    if "E1+X1" not in auswahl:
        auswahl.append("E1+X1")
    jahre = max(a.tage / 365, 0.1)
    for n in auswahl:
        for uni, filt in (("alle Märkte", lambda s: True), ("nur Metalle", lambda s: gruppe(s) == "Metalle")):
            p = portfolio([t for t in alle if t["k"] == n and filt(t["sym"])], risiko_eur)
            if p:
                z.append(f"   {n:<6} {uni:<12}: {p['n']:>4} Trades | {p['eur']:+9.2f} € gesamt | "
                         f"{p['eur'] / jahre:+8.2f} € je Jahr | größter Rückgang {p['dd']:8.2f} € "
                         f"({p['dd'] / a.depot * 100:.1f} % des Depots)")
    z.append("")
    if gut:
        z.append("EMPFEHLUNG laut Daten (in beiden Zeithälften im Plus, mind. 30 / 20 Trades):")
        for n, k, ka, kb in gut[:5]:
            e, x = n.split("+")
            z.append(f"  {n}: {EINSTIEGE[e]} | {AUSSTIEGE[x]} -> Ø {k['schnitt']:+.3f} R, "
                     f"A {ka['schnitt']:+.3f} / B {kb['schnitt']:+.3f}, {k['n']} Trades")
    else:
        z.append("KEINE Kombination war in beiden Zeithälften im Plus. Dann besser nichts umstellen.")
    z.append("")
    z.append("Hinweise: KI/Gremium lassen sich nicht nachrechnen; E1 ist nur der technische Teil der Bot-Regel.")
    z.append("Swap ist eine Schätzung - die echten Sätze stehen bei Capital.com je Markt. Keine Anlageempfehlung.")
    return "\n".join(z), gut


def kurzfassung(gut, alle, risiko_eur, a):
    z = ["🧪 NEXUS-Backtest " + VERSION]
    for n, k, ka, kb in gut[:3]:
        e, x = n.split("+")
        p = portfolio([t for t in alle if t["k"] == n], risiko_eur)
        z.append(f"✅ {EINSTIEGE[e]} + {AUSSTIEGE[x]}: Ø {k['schnitt']:+.2f} R (A {ka['schnitt']:+.2f} / "
                 f"B {kb['schnitt']:+.2f})" + (f", Depot {p['eur'] / max(a.tage / 365, 0.1):+.0f} €/Jahr" if p else ""))
    if not gut:
        z.append("Keine Kombination war in beiden Zeithälften im Plus.")
    h = kennzahlen([t for t in alle if t["k"] == "E1+X1"])
    if h:
        z.append(f"Heute (E1+X1): Ø {h['schnitt']:+.2f} R ({h['n']} Trades)")
    z.append(f"Ganzer Bericht: {BERICHT}")
    return "\n".join(z)


def kombinationen():
    k = [(f"{e}+{x}", e, x, dict(STD_PARAM)) for e in EINSTIEGE for x in AUSSTIEGE]
    for x in ("X3", "X4", "X5"):
        for slm in (1.5, 2.0, 2.5):
            for tr in (2.5, 3.0, 3.5):
                for em in (200, 100):
                    k.append((f"G-{x}-{slm}-{tr}-{em}", "E2", x, {"sl": slm, "trail": tr, "ema": em}))
    return k


def main():
    ap = argparse.ArgumentParser(description="NEXUS-Backtest: Einstiegs- und Ausstiegsregeln nachrechnen (nur lesend)")
    ap.add_argument("--tage", type=int, default=730)
    ap.add_argument("--maerkte", default="")
    ap.add_argument("--neu", action="store_true")
    ap.add_argument("--telegram", action="store_true")
    ap.add_argument("--swap", type=float, default=0.02, help="Übernachtkosten in %% des Positionswerts je Tag")
    ap.add_argument("--risiko", type=float, default=0.5, help="Risiko je Trade in %% des Depots")
    ap.add_argument("--depot", type=float, default=2000.0)
    ap.add_argument("--env", default=os.path.join(HIER, ".env"))
    a = ap.parse_args()
    env_laden(a.env)
    sys.path.insert(0, HIER)
    from capital_markets_config import MARKET_CONFIG
    maerkte = [m.strip().upper() for m in (a.maerkte or os.getenv("TRADING_ASSETS", "")).split(",") if m.strip()]
    maerkte = [m for m in maerkte if m in MARKET_CONFIG] or list(MARKET_CONFIG)
    cap = Capital()
    kombis = kombinationen()
    alle = []
    for n, sym in enumerate(maerkte, 1):
        epic = MARKET_CONFIG[sym]["epic"]
        try:
            tag = kerzen_laden(cap, epic, "DAY", a.tage, a.neu)
            k4 = kerzen_laden(cap, epic, "HOUR_4", a.tage, a.neu)
        except SystemExit:
            raise
        except Exception as e:
            print(f"[{n}/{len(maerkte)}] {sym}: Fehler {e}")
            continue
        ts = markt_testen(sym, tag, k4, kombis, a.swap)
        alle += ts
        print(f"[{n}/{len(maerkte)}] {sym:<12} Tage {len(tag):>4} | 4h-Kerzen {len(k4):>5} ab "
              f"{k4[0]['t'][:10] if k4 else '-'} | Trades {len(ts)}")
    if not alle:
        print("Keine Trades - zu wenige Kursdaten?")
        return
    zeiten = sorted(t["t"] for t in alle if "+" in t["k"])
    teilung = zeiten[int(len(zeiten) * 0.6)]
    risiko_eur = a.depot * a.risiko / 100
    text, gut = bericht(alle, teilung, maerkte, a, risiko_eur)
    with open(BERICHT, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print()
    print(text)
    if a.telegram:
        tok, chat = os.getenv("TG_TOKEN") or os.getenv("TELEGRAM_TOKEN"), os.getenv("MY_CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID")
        if tok and chat:
            import requests
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          data={"chat_id": chat, "text": kurzfassung(gut, alle, risiko_eur, a)}, timeout=15)


if __name__ == "__main__":
    main()
