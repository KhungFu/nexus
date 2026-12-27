#!/usr/bin/env python3
"""
NEXUS-Vergleich (v17.0.2) - was wäre mit anderen Einstellungen passiert?

Nur lesend: holt Kerzen von Capital.com und spielt das ganze Trend-Depot nach - höchstens MAX_POSITIONEN
gleichzeitig, je Markt eine, Größe nach RISIKO_PCT und Mindestgröße, 24 h Pause nach jedem Ausstieg.
Keine Order, kein Kontowechsel.

  python3 nexus_vergleich.py                    # seit 09.12.2026 (Start v17) und 2 Jahre zurück
  python3 nexus_vergleich.py --seit 2026-12-09T11
  python3 nexus_vergleich.py --nur-seit         # nur der kurze Zeitraum (schneller)

Der kurze Zeitraum läuft auf Stundenkerzen, die 2 Jahre auf 4-Stunden-Kerzen. In einer Kerze gilt der Stop
zuerst, Nachziehen wirkt ab der nächsten Kerze. Kosten: Spread aus den Kerzen, Swap geschätzt (--swap).
"""
import argparse
import bisect
import math
import os
import sys
from datetime import datetime, timedelta, timezone

import nexus_backtest as BT

VERSION = "1.0 (NEXUS v17.0.2)"
BERICHT = os.path.join(BT.HIER, "nexus_vergleich_bericht.txt")
SPAET = ("ZINC", "ALUMINUM", "NICKEL")      # öffnen erst nach 00:00 UTC

VARIANTEN = [
    ("A  bis v17.0.1 (Zink/Alu/Nickel nie)", {"ohne": SPAET}),
    ("B  v17.0.2 (alle Metalle)", {}),
    ("C  B + Spread höchstens 10 % vom Stop", {"spread": 10.0}),
    ("D  B + Spread höchstens 5 % vom Stop", {"spread": 5.0}),
    ("E  B + Gewinn früh mitnehmen (+0,4 R)", {"frueh": 0.4}),
    ("F  D + Gewinn früh mitnehmen (+0,4 R)", {"spread": 5.0, "frueh": 0.4}),
]


def groesse(risiko_eur, dist, fx, min_size):
    """Wie trend_groesse in nexus_ceo.py."""
    if dist <= 0 or risiko_eur <= 0:
        return 0.0
    roh = risiko_eur * fx / dist
    if min_size >= 1:
        units = math.floor(roh)
    else:
        stellen = max(0, len(f"{min_size:.10f}".rstrip("0").split(".")[1]))
        units = math.floor(roh * 10 ** stellen) / 10 ** stellen
    if units < min_size:
        return float(min_size) if min_size * dist / fx <= risiko_eur * 1.5 else 0.0
    return float(units)


def vorbereiten(tag, kerzen, ema_lang):
    sig, tatr = BT.signale(tag, ema_lang)
    return {"tage": [x["t"][:10] for x in tag], "sig": sig["E2"], "atr": tatr, "k": kerzen,
            "idx": {x["t"]: i for i, x in enumerate(kerzen)}}


def depot(daten, reihenfolge, start, prm, var, stunden):
    """Spielt das Depot nach. Rückgabe dict mit Trades, Summe in Euro, größtem Rückgang (inkl. offener Positionen)."""
    zeiten = sorted({x["t"] for s in reihenfolge if s in daten for x in daten[s]["k"] if x["t"] >= start})
    offen, fertig, letzter_bar, frei_ab, gesperrt = {}, [], {}, {}, 0
    letzter_kurs, gebucht, top, dd = {}, 0.0, 0.0, 0.0
    ohne, max_spread, frueh = set(var.get("ohne", ())), var.get("spread"), var.get("frueh")

    def schliessen(sym, kurs, grund, t):
        nonlocal gebucht
        p = offen.pop(sym)
        tage = max((datetime.fromisoformat(t) - datetime.fromisoformat(p["t"])).total_seconds() / 86400, 0) + stunden / 24
        r = p["vz"] * (kurs - p["entry"]) / p["R"] - tage * prm["swap"] / 100 * p["entry"] / p["R"]
        p.update(r=r, eur=r * p["risiko"], grund=grund, ende=t, aus=kurs)
        gebucht += p["eur"]
        fertig.append(p)
        frei_ab[sym] = (datetime.fromisoformat(t) + timedelta(hours=24)).isoformat()

    def pruefen(sym, t, k):
        """Eine Kerze auf eine offene Position anwenden (wie X5 im Backtest)."""
        p = offen[sym]
        vz, seite = p["vz"], k["b"] if p["dir"] == "BUY" else k["a"]
        o, hi, lo = seite[0], seite[1], seite[2]
        gegen, fuer = (lo, hi) if vz > 0 else (hi, lo)
        if vz * (gegen - p["sl"]) <= 0:
            fill = p["sl"] if t == p["t"] else (min(o, p["sl"]) if vz > 0 else max(o, p["sl"]))
            return schliessen(sym, fill, "Stop" if vz * (p["sl"] - p["entry"]) < 0 else "Gewinn gesichert", t)
        if frueh and vz * (fuer - (p["entry"] + vz * frueh * p["R"])) >= 0:
            return schliessen(sym, p["entry"] + vz * frueh * p["R"], "früh mitgenommen", t)
        p["best"] = max(p["best"], hi) if vz > 0 else min(p["best"], lo)
        ziele = [p["best"] - vz * prm["trail"] * p["atr"]]
        gewinn = vz * (p["best"] - p["entry"])
        if gewinn >= prm["ab_r"] * p["R"]:
            ziele.append(p["entry"] + vz * prm["sichern"] / 100 * gewinn)
        for z in ziele:
            if vz * (z - p["sl"]) > 0:
                p["sl"] = z
        if (datetime.fromisoformat(t) - datetime.fromisoformat(p["t"])).days >= prm["max_tage"]:
            schliessen(sym, seite[3], "Zeit", t)

    for t in zeiten:
        for sym in list(offen):
            i = daten[sym]["idx"].get(t)
            if i is not None:
                pruefen(sym, t, daten[sym]["k"][i])
        for sym in reihenfolge:
            if sym not in daten or sym in ohne:
                continue
            d = daten[sym]
            i = d["idx"].get(t)
            if i is None:
                continue
            n = bisect.bisect_left(d["tage"], t[:10]) - 1          # letzte abgeschlossene Tageskerze
            if n < 60 or letzter_bar.get(sym) == d["tage"][n] or not d["sig"][n] or not d["atr"][n]:
                continue
            k = d["k"][i]
            dist = prm["sl"] * d["atr"][n]
            if max_spread and (k["a"][0] - k["b"][0]) / dist * 100 > max_spread:
                if letzter_bar.get(sym + "#") != d["tage"][n]:
                    letzter_bar[sym + "#"] = d["tage"][n]
                    gesperrt += 1
                continue                                            # später am Tag nochmal versuchen
            letzter_bar[sym] = d["tage"][n]
            if sym in offen or t < frei_ab.get(sym, "") or len(offen) >= prm["max_pos"]:
                continue
            units = groesse(prm["risiko_eur"], dist, prm["fx"], prm["min"].get(sym, 0.01))
            if units <= 0:
                continue
            side = d["sig"][n]
            vz = 1 if side == "BUY" else -1
            entry = k["a"][0] if vz > 0 else k["b"][0]
            offen[sym] = {"sym": sym, "dir": side, "vz": vz, "t": t, "entry": entry, "R": dist, "atr": d["atr"][n],
                          "sl": entry - vz * dist, "best": entry, "risiko": units * dist / prm["fx"], "units": units}
            pruefen(sym, t, k)
        for sym in offen:
            i = daten[sym]["idx"].get(t)
            if i is not None:
                k = daten[sym]["k"][i]
                letzter_kurs[sym] = k["b"][3] if offen[sym]["vz"] > 0 else k["a"][3]
        stand = gebucht + sum(p["vz"] * (letzter_kurs.get(s, p["entry"]) - p["entry"]) / p["R"] * p["risiko"]
                              for s, p in offen.items())
        top = max(top, stand)
        dd = max(dd, top - stand)
    rest = []
    for s, p in offen.items():
        kurs = letzter_kurs.get(s, p["entry"])
        r = p["vz"] * (kurs - p["entry"]) / p["R"]
        rest.append(dict(p, r=r, eur=r * p["risiko"], grund="offen", ende=None, aus=kurs))
    return {"fertig": fertig, "offen": rest, "gebucht": gebucht, "eur": gebucht + sum(p["eur"] for p in rest),
            "dd": dd, "gesperrt": gesperrt}


def zeile(name, e, jahre=None, teilung=None):
    f = e["fertig"]
    gew = sum(1 for t in f if t["eur"] > 0)
    s = (f"  {name:<40} {e['eur']:+8.2f} € | geschlossen {len(f):>3} ({e['gebucht']:+.2f} €, "
         f"{100 * gew / len(f) if f else 0:.0f} % im Plus) | offen {len(e['offen'])} | Rückgang {e['dd']:.2f} €")
    if e["gesperrt"]:
        s += f" | {e['gesperrt']}x Spread zu teuer"
    if teilung:
        a = sum(t["eur"] for t in f + e["offen"] if t["t"] < teilung)
        s += f" | Teil A {a:+.2f} / B {e['eur'] - a:+.2f} €"
    if jahre:
        s += f" | {e['eur'] / jahre:+.2f} €/Jahr"
    return s


def stunden_laden(cap, epic, von):
    """Stundenkerzen ab 'von' in Fenstern von 30 Tagen."""
    jetzt, roh = datetime.now(timezone.utc).replace(tzinfo=None), []
    a = von
    while a < jetzt:
        b = min(jetzt, a + timedelta(days=30))
        roh += cap.preise(epic, "HOUR", von=a, bis=b)
        a = b
    k = {}
    for p in roh:
        x = BT._kerze(p)
        if x:
            k[x["t"]] = x
    return [k[t] for t in sorted(k)]


def main():
    ap = argparse.ArgumentParser(description="NEXUS: Trend-Depot mit anderen Einstellungen nachspielen (nur lesend)")
    ap.add_argument("--seit", default="2026-12-09T11", help="Beginn des kurzen Zeitraums (UTC)")
    ap.add_argument("--tage", type=int, default=730)
    ap.add_argument("--nur-seit", action="store_true")
    ap.add_argument("--swap", type=float, default=0.02)
    ap.add_argument("--depot", type=float, default=2000.0)
    ap.add_argument("--neu", action="store_true")
    ap.add_argument("--env", default=os.path.join(BT.HIER, ".env"))
    a = ap.parse_args()
    BT.env_laden(a.env)
    sys.path.insert(0, BT.HIER)
    from capital_markets_config import MARKET_CONFIG
    maerkte = [m.strip().upper() for m in os.getenv(
        "TREND_MAERKTE", "GOLD,SILVER,PLATINUM,PALLADIUM,COPPER,ALUMINUM,ZINC,NICKEL").split(",") if m.strip()]
    maerkte = [m for m in maerkte if m in MARKET_CONFIG]
    seit = (a.seit + ":00:00")[:19] if len(a.seit) <= 13 and "T" in a.seit else (a.seit + "T00:00:00")[:19]
    cap = BT.Capital()
    fx_k = [x for x in (BT._kerze(p) for p in cap.preise("EURUSD", "DAY", maxi=5)) if x]
    ema_lang = int(BT.zahl("TREND_EMA_LANG", 200))
    prm = {"sl": BT.zahl("TREND_SL_ATR", 2.5), "trail": BT.zahl("TREND_TRAIL_ATR", 3.0),
           "ab_r": BT.zahl("TREND_SICHERN_AB_R", 1.0), "sichern": BT.zahl("TREND_SICHERN_PCT", 50),
           "max_tage": int(BT.zahl("TREND_MAX_TAGE", 60)), "max_pos": int(BT.zahl("MAX_POSITIONEN", 5)),
           "swap": a.swap, "fx": fx_k[-1]["b"][3] if fx_k else 1.08,
           "risiko_eur": a.depot * BT.zahl("RISIKO_PCT", 0.5) / 100,
           "min": {m: MARKET_CONFIG[m].get("min_size", 0.01) for m in maerkte}}
    kurz, lang = {}, {}
    for n, sym in enumerate(maerkte, 1):
        epic = MARKET_CONFIG[sym]["epic"]
        tag = BT.kerzen_laden(cap, epic, "DAY", a.tage, a.neu)
        std = stunden_laden(cap, epic, datetime.fromisoformat(seit))
        if len(tag) > 60 and std:
            kurz[sym] = vorbereiten(tag, std, ema_lang)
        k4 = [] if a.nur_seit else BT.kerzen_laden(cap, epic, "HOUR_4", a.tage, a.neu)
        if len(tag) > 60 and k4:
            lang[sym] = vorbereiten(tag, k4, ema_lang)
        print(f"[{n}/{len(maerkte)}] {sym:<10} Tage {len(tag)} | Stunden {len(std)} | 4h {len(k4)}")
    z = [f"NEXUS-Vergleich {VERSION} | {datetime.now():%d.%m.%Y %H:%M}",
         f"Stop {prm['sl']:g} x ATR, Nachziehen {prm['trail']:g} x ATR, ab +{prm['ab_r']:g} R {prm['sichern']:g} % gesichert, "
         f"Risiko {prm['risiko_eur']:.2f} € je Trade, höchstens {prm['max_pos']} Positionen", ""]
    z.append(f"1) SEIT {seit[:16]} UTC - niemand greift ein (Stundenkerzen)")
    erg = [(name, depot(kurz, maerkte, seit, prm, var, 1)) for name, var in VARIANTEN]
    z += [zeile(name, e) for name, e in erg]
    for name, e in erg:
        if name[0] not in "BD":
            continue
        z.append(f"\n   Trades in Variante {name.strip()}:")
        for t in sorted(e["fertig"] + e["offen"], key=lambda t: t["t"]):
            z.append(f"     {t['t'][5:16]} {t['sym']:<10} {t['dir']:<4} {t['units']:g} @ {t['entry']:g} -> {t['aus']:g} | "
                     f"{t['r']:+.2f} R / {t['eur']:+.2f} € | {t['grund']}")
    z.append("   Wenige Wochen beweisen nichts - entscheidend ist Teil 2.")
    if lang:
        start = max(min(d["k"][0]["t"] for d in lang.values()), "2000")
        letzte = max(d["k"][-1]["t"] for d in lang.values())
        t0, t1 = datetime.fromisoformat(start), datetime.fromisoformat(letzte)
        jahre = max((t1 - t0).days / 365, 0.1)
        teilung = (t0 + (t1 - t0) * 0.6).isoformat()[:19]
        z += ["", f"2) {start[:10]} bis {letzte[:10]} (4-Stunden-Kerzen) - Teil A bis {teilung[:10]}, Teil B danach"]
        z += [zeile(name, depot(lang, maerkte, start, prm, var, 4), jahre, teilung) for name, var in VARIANTEN]
        z.append("   Besser ist eine Variante nur, wenn sie in Teil A UND Teil B vor B liegt.")
    z += ["", "Rückgang = größter Abstand vom Höchststand, offene Positionen eingerechnet. Swap geschätzt. Keine Anlageempfehlung."]
    text = "\n".join(z)
    with open(BERICHT, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print("\n" + text + f"\n\nGespeichert: {BERICHT}")


if __name__ == "__main__":
    main()
