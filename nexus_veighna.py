#!/usr/bin/env python3
"""
NEXUS mit VeighNa - die Trend-Regel in einer fremden Backtest-Maschine nachrechnen (nur lesend, keine Order).

VeighNa (vnpy, https://github.com/vnpy/vnpy, MIT-Lizenz) hat keine Capital.com-Anbindung. Dieses Programm holt die
Kerzen selbst von Capital.com und gibt sie an den BacktestingEngine von vnpy_ctastrategy weiter.
Indikatoren kommen aus VeighNa/TA-Lib, also unabhängig von nexus_backtest.py.

  1) DEINE TRADES: jeder echte Trend-Trade aus nexus_trend.json, ab deinem Einstieg nach der Regel zu Ende gespielt
  2) DIE REGEL: 2 Jahre je Markt, daneben zur Kontrolle der eigene Rechner (nexus_vergleich.py)
  3) VEIGHNAS EIGENE REGELN: die 8 mitgelieferten Beispiel-Strategien mit ihren Werkseinstellungen auf unseren Märkten

Braucht Python 3.13 und eine eigene Umgebung (siehe Installationsbefehle), der Bot selbst bleibt unberührt.
  ~/veighna/py/bin/python nexus_veighna.py
"""
import argparse
import bisect
import importlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import nexus_backtest as BT
import nexus_vergleich as V

try:
    import pandas as pd
    from vnpy.trader.constant import Exchange, Interval
    from vnpy.trader.object import BarData
    from vnpy.trader.utility import ArrayManager
    from vnpy_ctastrategy import CtaTemplate
    from vnpy_ctastrategy.backtesting import BacktestingEngine
except ImportError as e:
    if __name__ == "__main__":
        sys.exit(f"VeighNa fehlt in dieser Python-Umgebung ({e}). Bitte mit ~/veighna/py/bin/python starten.")
    raise

VERSION = "1.1 (NEXUS v17.0.2)"
BERICHT = os.path.join(BT.HIER, "nexus_veighna_bericht.txt")
AM_GROESSE = 300                                     # so viele Tageskerzen benutzt auch der Bot


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)


class NexusTrend(CtaTemplate):
    """Regel E2 + Ausstieg X5 von NEXUS als VeighNa-Strategie. on_bar läuft am Ende jeder Kerze,
    Orders wirken ab der nächsten Kerze, Stops liegen als Stop-Order im Markt."""
    author = "NEXUS"
    parameters = ["prm", "tage", "naechster", "min_size", "vorgabe"]

    def __init__(self, engine, name, vt_symbol, setting):
        self.prm, self.tage, self.naechster, self.min_size, self.vorgabe = {}, [], {}, 0.01, None
        super().__init__(engine, name, vt_symbol, setting)
        self.am = ArrayManager(AM_GROESSE)
        self.zeiger, self.signal, self.atr_d = 0, None, 0.0
        self.p, self.plan, self.frei_ab, self.trades_fertig = None, None, None, []

    def on_init(self):
        pass

    # --- Signal auf abgeschlossenen Tageskerzen
    def _tage_bis(self, datum):
        neu = False
        while self.zeiger < len(self.tage) and self.tage[self.zeiger]["d"] < datum:
            t = self.tage[self.zeiger]
            self.am.update_bar(BarData(symbol="X", exchange=Exchange.LOCAL, datetime=datetime.fromisoformat(t["d"]),
                                       gateway_name="NEXUS", open_price=t["o"], high_price=t["h"],
                                       low_price=t["l"], close_price=t["c"]))
            self.zeiger += 1
            neu = True
        self.signal = None
        if not neu or not self.am.inited:
            return
        am, lang = self.am, self.prm["ema_lang"]
        ma9, ma26, adx, rsi = am.sma(9), am.sma(26), am.adx(14), am.rsi(14)
        e50, el, c = am.ema(50, array=True), am.ema(lang), am.close[-1]
        self.atr_d = am.atr(14)
        if adx > 20 and ma9 > ma26 and rsi < 70 and c > el and e50[-1] > e50[-6]:
            self.signal = 1
        elif adx > 20 and ma9 < ma26 and rsi > 30 and c < el and e50[-1] < e50[-6]:
            self.signal = -1

    def _einstieg(self, vz, units, dist, atr, bar):
        self.plan = {"vz": vz, "units": units, "R": dist, "atr": atr}
        weit = bar.close_price * 0.5                 # weit entfernter Limitkurs = Ausführung zur nächsten Eröffnung
        if vz > 0:
            self.buy(bar.close_price + weit, units)
        else:
            self.short(bar.close_price - weit, units)

    def _stop_setzen(self):
        self.cancel_all()
        if self.pos > 0:
            self.sell(self.p["sl"], abs(self.pos), stop=True)
        elif self.pos < 0:
            self.cover(self.p["sl"], abs(self.pos), stop=True)

    def on_trade(self, trade):
        if self.p is None:                           # Einstieg
            pl = self.plan
            self.p = dict(pl, entry=trade.price, sl=trade.price - pl["vz"] * pl["R"], best=trade.price,
                          t=trade.datetime, bestaetigt=False)
            self._stop_setzen()
            return
        p = self.p                                   # Ausstieg
        self.trades_fertig.append(dict(p, aus=trade.price, ende=trade.datetime,
                                       r=p["vz"] * (trade.price - p["entry"]) / p["R"]))
        self.frei_ab = trade.datetime + timedelta(hours=24)
        self.p = None
        self.cancel_all()

    def on_bar(self, bar):
        if self.p is not None:
            p, vz = self.p, self.p["vz"]
            p["best"] = max(p["best"], bar.high_price) if vz > 0 else min(p["best"], bar.low_price)
            ziele = [p["best"] - vz * self.prm["trail"] * p["atr"]]
            gewinn = vz * (p["best"] - p["entry"])
            if gewinn >= self.prm["ab_r"] * p["R"]:
                ziele.append(p["entry"] + vz * self.prm["sichern"] / 100 * gewinn)
            neu = max([p["sl"]] + ziele) if vz > 0 else min([p["sl"]] + ziele)
            if (bar.datetime - p["t"]).days >= self.prm["max_tage"]:
                neu = bar.close_price * (1.5 if vz > 0 else 0.5)      # Zeit um: nächste Eröffnung
            if neu != p["sl"]:
                p["sl"] = neu
                self._stop_setzen()
        if self.vorgabe:                             # Nachspielen eines echten Trades
            v = self.vorgabe
            if self.p is None and self.plan is None:
                self._einstieg(v["vz"], v["units"], v["R"], v["atr"], bar)
            return
        naechste = self.naechster.get(bar.datetime)
        if naechste is None or naechste.date() == bar.datetime.date():
            return
        self._tage_bis(naechste.strftime("%Y-%m-%d"))
        if not self.signal or self.atr_d <= 0 or self.pos != 0 or (self.frei_ab and naechste < self.frei_ab):
            return
        dist = self.prm["sl"] * self.atr_d
        units = V.groesse(self.prm["risiko_eur"], dist, self.prm["fx"], self.min_size)
        if units > 0:
            self._einstieg(self.signal, units, dist, self.atr_d, bar)


def bars_bauen(kerzen, seite="mitte"):
    aus = []
    for k in kerzen:
        w = k["b"] if seite == "bid" else k["a"] if seite == "ask" else [(x + y) / 2 for x, y in zip(k["b"], k["a"])]
        aus.append(BarData(symbol="X", exchange=Exchange.LOCAL, datetime=datetime.fromisoformat(k["t"]),
                           gateway_name="NEXUS", interval=Interval.HOUR, open_price=w[0], high_price=w[1],
                           low_price=w[2], close_price=w[3]))
    return aus


def lauf(bars, prm, tage=(), min_size=0.01, slippage=0.0, vorgabe=None):
    """Ein Markt durch den BacktestingEngine. Rückgabe (strategie, tages-DataFrame)."""
    e = BacktestingEngine()
    meldungen = []
    e.output = meldungen.append
    e.set_parameters(vt_symbol="X.LOCAL", interval=Interval.HOUR, start=bars[0].datetime, end=bars[-1].datetime,
                     rate=0, slippage=slippage, size=1 / prm["fx"], pricetick=1e-6, capital=prm["depot"])
    naechster = {a.datetime: b.datetime for a, b in zip(bars, bars[1:])}
    e.add_strategy(NexusTrend, {"prm": prm, "tage": list(tage), "naechster": naechster, "min_size": min_size,
                                "vorgabe": vorgabe})
    e.history_data = bars
    e.run_backtesting()
    fehler = [m for m in meldungen if "Traceback" in m]
    if fehler:                                       # VeighNa bricht sonst still ab
        raise RuntimeError(fehler[0])
    return e, e.calculate_result()


def swap_abziehen(df, prm):
    """Übernacht-Kosten: je Kalendertag swap % vom Positionswert (VeighNa kennt sie nicht)."""
    df = df.copy()
    daten = list(df.index)
    tage = [(b - a).days for a, b in zip(daten, daten[1:])] + [0]
    df["swap"] = df["end_pos"].abs() * df["close_price"].abs() * prm["swap"] / 100 / prm["fx"] * tage
    df["net_pnl"] = df["net_pnl"] - df["swap"]
    return df


def statistik(dfs, prm):
    """Tagesergebnisse aller Märkte zusammenzählen, Kennzahlen von VeighNa rechnen lassen."""
    ges = pd.concat(dfs)[["net_pnl", "commission", "slippage", "turnover", "trade_count", "swap"]]
    ges = ges.groupby(level=0).sum().sort_index()
    jahre = max((ges.index[-1] - ges.index[0]).days / 365.25, 0.05)
    e = BacktestingEngine()
    e.output = lambda m: None
    e.capital, e.annual_days = prm["depot"], round(len(ges) / jahre)
    return ges, e.calculate_statistics(ges.copy(), output=False), jahre


def tageskerzen(tag):
    m = lambda x, i: (x["b"][i] + x["a"][i]) / 2
    return [{"d": x["t"][:10], "o": m(x, 0), "h": m(x, 1), "l": m(x, 2), "c": m(x, 3)} for x in tag]


def regel_teil(daten, prm, min_sizes):
    """daten: {sym: (tageskerzen, 4h-kerzen)}. Rückgabe Berichtszeilen."""
    z, dfs, alle = [], [], []
    z.append(f"  {'Markt':<10} {'Trades':>6} {'im Plus':>8} {'Summe R':>8} {'Ergebnis':>10}   Kontrolle eigener Rechner")
    for sym, (tag, k4) in daten.items():
        slip = sorted((k["a"][0] - k["b"][0]) / 2 for k in k4)[len(k4) // 2]
        start = k4[0]["t"]
        e, df = lauf(bars_bauen(k4), prm, tageskerzen(tag), min_sizes.get(sym, 0.01), slip)
        df = swap_abziehen(df, prm)
        dfs.append(df)
        f = e.strategy.trades_fertig
        for t in f:
            t["sym"] = sym
        alle += f
        eigen = V.depot({sym: V.vorbereiten(tag, k4, prm["ema_lang"])}, [sym], start,
                        dict(prm, min=min_sizes, max_pos=1), {}, 4)
        z.append(f"  {sym:<10} {len(f):>6} {100 * sum(t['r'] > 0 for t in f) / max(len(f), 1):>6.0f} % "
                 f"{sum(t['r'] for t in f):>+8.2f} {df['net_pnl'].sum():>+8.2f} €   "
                 f"{len(eigen['fertig'])} Trades, {eigen['eur']:+.2f} €")
    ges, st, jahre = statistik(dfs, prm)
    if not alle:
        return z + ["  keine Trades"], ges, alle
    mitte = ges.index[int(len(ges) * 0.6)]
    a, b = ges["net_pnl"][ges.index < mitte].sum(), ges["net_pnl"][ges.index >= mitte].sum()
    rs = [t["r"] for t in alle]
    z += ["", f"  ZUSAMMEN  {ges['net_pnl'].sum():+.2f} € in {jahre:.1f} Jahren = {ges['net_pnl'].sum() / jahre:+.2f} €/Jahr "
              f"({100 * ges['net_pnl'].sum() / jahre / prm['depot']:+.1f} % von {prm['depot']:g} €)",
          f"  {len(alle)} Trades, {100 * sum(r > 0 for r in rs) / len(rs):.0f} % im Plus, Ø {sum(rs) / len(rs):+.3f} R | "
          f"größter Rückgang {st.get('max_drawdown', 0):.2f} € ({st.get('max_ddpercent', 0):.1f} %) | "
          f"Sharpe {st.get('sharpe_ratio', 0):.2f}",
          f"  Kosten darin: Spread {ges['slippage'].sum():.2f} €, Übernacht (geschätzt) {ges['swap'].sum():.2f} €",
          f"  Teil A bis {mitte}: {a:+.2f} € | Teil B danach: {b:+.2f} €"]
    if jahre > 3:
        z.append("  je Jahr: " + ", ".join(f"{j} {g.sum():+.0f}" for j, g in ges["net_pnl"].groupby([d.year for d in ges.index])))
    return z, ges, alle


# Modul, Klasse, Name, kleinstes Zeitfenster der Strategie in Minuten, größte Position, auch auf Tageskerzen sinnvoll
EIGENE = [
    ("double_ma_strategy", "DoubleMaStrategy", "Zwei Durchschnitte 10/20", 1, 1, True),
    ("turtle_signal_strategy", "TurtleSignalStrategy", "Turtle 20/10", 1, 4, True),
    ("boll_channel_strategy", "BollChannelStrategy", "Bollinger-Ausbruch", 15, 1, True),
    ("king_keltner_strategy", "KingKeltnerStrategy", "King Keltner", 5, 1, True),
    ("atr_rsi_strategy", "AtrRsiStrategy", "ATR + RSI", 1, 1, True),
    ("multi_timeframe_strategy", "MultiTimeframeStrategy", "Zwei Zeitebenen", 5, 1, True),
    ("multi_signal_strategy", "MultiSignalStrategy", "RSI + CCI + Schnitt", 1, 3, True),
    ("dual_thrust_strategy", "DualThrustStrategy", "Dual Thrust (Tageshandel)", 1, 1, False),
]


class KerzenGenerator:
    """Ersatz für VeighNas BarGenerator: Die Strategien sind für 1-Minuten-Kerzen geschrieben. Hier ist jede Kerze
    die kleinste Zeiteinheit der Strategie, größere Fenster behalten ihr Verhältnis (5 zu 15 Minuten = 1 zu 3)."""
    BASIS = 1

    def __init__(self, on_bar, window=0, on_window_bar=None, *a, **k):
        self.n = max(1, round(window / self.BASIS)) if window else 1
        self.ziel, self.teile = on_window_bar, []

    def update_tick(self, tick):
        pass

    def update_bar(self, bar):
        self.teile.append(bar)
        if len(self.teile) < self.n:
            return
        t, self.teile = self.teile, []
        self.ziel(BarData(symbol=bar.symbol, exchange=bar.exchange, datetime=t[0].datetime, gateway_name="NEXUS",
                          open_price=t[0].open_price, high_price=max(x.high_price for x in t),
                          low_price=min(x.low_price for x in t), close_price=t[-1].close_price))


def eigene_strategie(modul, klasse, basis, groesste, bars, prm, einheiten, slippage):
    """Eine mitgelieferte Strategie mit Werkseinstellungen. Die Positionsgröße wird nur über den Kontraktwert
    angepasst: volle Position = Einheiten, bei denen 2,5 Tagesspannen das Risiko je Trade kosten."""
    m = importlib.import_module(f"vnpy_ctastrategy.strategies.{modul}")
    KerzenGenerator.BASIS = basis
    alt, m.BarGenerator = m.BarGenerator, KerzenGenerator
    try:
        e, meldungen = BacktestingEngine(), []
        e.output = meldungen.append
        e.load_bar = lambda *a, **k: []              # keine Datenbank; Anlauf aus den Kerzen selbst
        e.set_parameters(vt_symbol="X.LOCAL", interval=Interval.HOUR, start=bars[0].datetime, end=bars[-1].datetime,
                         rate=0, slippage=slippage, size=einheiten / groesste / prm["fx"], pricetick=1e-6,
                         capital=prm["depot"])
        e.add_strategy(getattr(m, klasse), {})
        e.history_data = bars
        e.run_backtesting()
    finally:
        m.BarGenerator = alt
    fehler = [x for x in meldungen if "Traceback" in x]
    if fehler:
        raise RuntimeError(fehler[0])
    df = e.calculate_result()
    df["end_pos"] = df["end_pos"] * einheiten / groesste     # für die Übernacht-Kosten in Einheiten umrechnen
    return e, swap_abziehen(df, prm)


def eigene_teil(daten, prm, seit=None):
    """Alle mitgelieferten Strategien auf 4-Stunden- und Tageskerzen. Rückgabe (Berichtszeilen, Ergebnisse)."""
    z = [f"  {'Regel':<27} {'Kerzen':<7} {'Orders':>7} {'ohne Kosten':>12} {'Ergebnis':>11} {'je Jahr':>10} "
         f"{'Rückgang':>9} {'Teil A':>9} {'Teil B':>9}" + (f" {'seit ' + seit[8:10] + '.' + seit[5:7] + '.':>12}" if seit else "")]
    erg = []
    for modul, klasse, name, basis, groesste, taeglich in EIGENE:
        for art in ("4h", "Tag") if taeglich else ("4h",):
            dfs, orders = [], 0
            for sym, (tag, k4) in daten.items():
                start = k4[0]["t"]
                ks = k4 if art == "4h" else [k for k in tag if k["t"] >= start[:10]]
                slip = sorted((k["a"][0] - k["b"][0]) / 2 for k in k4)[len(k4) // 2]
                spannen = sorted(x for x, t in zip(BT.signale(tag, prm["ema_lang"])[1], tag) if x and t["t"] >= start[:10])
                einheiten = prm["risiko_eur"] * prm["fx"] / (2.5 * spannen[len(spannen) // 2])
                e, df = eigene_strategie(modul, klasse, basis, groesste, bars_bauen(ks), prm, einheiten, slip)
                orders += len(e.trades)
                dfs.append(df)
            ges, st, jahre = statistik(dfs, prm)
            n, mitte = ges["net_pnl"], ges.index[int(len(ges) * 0.6)]
            r = {"name": name, "art": art, "orders": orders, "brutto": (n + ges["slippage"] + ges["swap"]).sum(),
                 "netto": n.sum(), "jahr": n.sum() / jahre, "dd": st.get("max_ddpercent", 0) or 0,
                 "a": n[ges.index < mitte].sum(), "b": n[ges.index >= mitte].sum(), "ges": ges}
            # VeighNa rechnet keine Kennzahlen mehr, sobald das Depot unter null fällt
            r["dd_text"] = "pleite" if (n.cumsum() + prm["depot"]).min() <= 0 else f"{r['dd']:.0f} %"
            erg.append(r)
            z.append(f"  {name:<27} {art:<7} {orders:>7} {r['brutto']:>+10.0f} € {r['netto']:>+9.0f} € {r['jahr']:>+8.1f} € "
                     f"{r['dd_text']:>9} {r['a']:>+7.0f} € {r['b']:>+7.0f} €"
                     + (f" {n[ges.index >= datetime.fromisoformat(seit).date()].sum():>+10.2f} €" if seit else ""))
    z.append("  Werkseinstellungen, aber auf 4-Stunden-/Tageskerzen statt der vorgesehenen Minutenkerzen.")
    z.append(f"  Unter {len(erg)} Versuchen sieht fast immer einer zufällig gut aus - nur ernst nehmen, wenn Teil A und B im Plus sind.")
    return z, erg


def echte_trades(pfad):
    """Echte (nicht virtuelle) Trend-Trades aus nexus_trend.json."""
    try:
        with open(pfad, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return []
    aus = []
    for v in d.get("verlauf", []):
        if v.get("virtuell") or not v.get("r"):
            continue
        vz = 1 if v["dir"] == "BUY" else -1
        aus.append({"sym": v["sym"], "vz": vz, "start": v["start"], "ende": v["ende"], "entry": v["entry"],
                    "R": vz * (v["aus"] - v["entry"]) / v["r"], "r": v["r"], "eur": v.get("eur"),
                    "geschaetzt": "geschätzt" in str(v.get("grund", "")) and not v.get("echt")})
    for p in d.get("positionen", []):
        if not p.get("virtuell"):
            aus.append({"sym": p["sym"], "vz": 1 if p["dir"] == "BUY" else -1, "start": p["start"], "ende": None,
                        "entry": p["entry"], "R": p["R"], "atr": p.get("atr"), "r": None, "eur": None,
                        "units": p.get("units"), "geschaetzt": False})
    return sorted((t for t in aus if t["R"] > 0), key=lambda t: t["start"])


def nachspielen(t, stunden, prm, min_size):
    """Einen echten Trade ab Einstieg nach der Regel laufen lassen. Rückgabe dict oder None."""
    los = utc(t["start"]).replace(microsecond=0)
    voll = (los + timedelta(hours=1)).replace(minute=0, second=0).isoformat()
    i = bisect.bisect_left([k["t"] for k in stunden], voll)
    if i >= len(stunden):
        return None
    bars = bars_bauen(stunden[i:], "bid" if t["vz"] > 0 else "ask")
    fest = [t["entry"]] * 4                         # zwei Hilfskerzen, damit der Einstieg genau zu deinem Kurs zählt
    vor = bars_bauen([{"t": (los - timedelta(minutes=m)).isoformat(), "b": fest, "a": fest} for m in (2, 1)])
    units = t.get("units") or V.groesse(prm["risiko_eur"], t["R"], prm["fx"], min_size) or min_size
    e, _ = lauf(vor + bars, prm, vorgabe={"vz": t["vz"], "units": units, "R": t["R"], "atr": t.get("atr") or t["R"] / prm["sl"]})
    f = e.strategy.trades_fertig
    if f:
        aus, r, offen, ende = f[0]["aus"], f[0]["r"], False, f[0]["ende"]
    else:
        aus = bars[-1].close_price
        r, offen, ende = t["vz"] * (aus - t["entry"]) / t["R"], True, bars[-1].datetime
    return {"aus": aus, "r": r, "offen": offen, "ende": ende, "euro_je_r": units * t["R"] / prm["fx"]}


def trades_teil(trades, stunden, prm, min_sizes):
    z = [f"  {'Einstieg (UTC)':<15} {'Markt':<10} {'':<4} {'Kurs':>9}   {'wirklich':>18}   nach der Regel (VeighNa)"]
    s_echt = s_regel = 0.0
    n = geschaetzt = 0
    for t in trades:
        if t["sym"] not in stunden:
            continue
        e = nachspielen(t, stunden[t["sym"]], prm, min_sizes.get(t["sym"], 0.01))
        if not e:
            continue
        n += 1
        regel = e["r"] * e["euro_je_r"]
        if t["ende"]:
            echt = t["eur"] if t["eur"] is not None else t["r"] * e["euro_je_r"]
            text = f"{t['r']:+.2f} R {echt:+.2f} €" + ("*" if t["geschaetzt"] else " ")
            geschaetzt += t["geschaetzt"]
        else:
            echt, text = regel, "läuft noch "
        s_echt, s_regel = s_echt + echt, s_regel + regel
        z.append(f"  {utc(t['start']):%d.%m. %H:%M}    {t['sym']:<10} {'BUY' if t['vz'] > 0 else 'SELL':<4} "
                 f"{t['entry']:>9g}   {text:>18}   {e['r']:+.2f} R {regel:+.2f} € "
                 + ("(offen)" if e["offen"] else f"(zu am {e['ende']:%d.%m.} bei {e['aus']:g})"))
    if not n:
        return ["  keine echten Trend-Trades gefunden (nexus_trend.json)"]
    z += ["", f"  SUMME   wirklich {s_echt:+.2f} €   |   nach der Regel {s_regel:+.2f} €   (ohne Übernacht-Kosten)",
          "  Jeder Trade ist einzeln gerechnet. Hättest du den ersten im selben Markt laufen lassen, hätte es den",
          "  zweiten nicht gegeben - die Summe der Regel ist deshalb kein Depot-Ergebnis."]
    if geschaetzt:
        z.append(f"  * {geschaetzt} Ergebnis(se) noch zum Stop geschätzt - der Bot (ab v17.0.2) trägt den echten Kurs nach.")
    return z


def main():
    ap = argparse.ArgumentParser(description="NEXUS-Trend-Regel in VeighNa nachrechnen (nur lesend)")
    ap.add_argument("--tage", type=int, default=730)
    ap.add_argument("--maerkte", default="")
    ap.add_argument("--swap", type=float, default=0.02, help="Übernacht-Kosten in %% je Kalendertag (geschätzt)")
    ap.add_argument("--depot", type=float, default=2000.0)
    ap.add_argument("--neu", action="store_true", help="Kerzen neu laden")
    ap.add_argument("--seit", default="2026-12-09", help="Spalte 'seit' in Teil 3")
    ap.add_argument("--nur-trades", action="store_true")
    ap.add_argument("--kerzen", default="", help="Ordner mit <EPIC>_DAY.json und <EPIC>_HOUR_4.json statt Capital.com")
    ap.add_argument("--env", default=os.path.join(BT.HIER, ".env"))
    a = ap.parse_args()
    if not a.kerzen:
        BT.env_laden(a.env)
    sys.path.insert(0, BT.HIER)
    from capital_markets_config import MARKET_CONFIG
    namen = a.maerkte or os.getenv("TREND_MAERKTE", "GOLD,SILVER,PLATINUM,PALLADIUM,COPPER")
    maerkte = [m.strip().upper() for m in namen.split(",") if m.strip().upper() in MARKET_CONFIG]
    prm = {"sl": BT.zahl("TREND_SL_ATR", 2.5), "trail": BT.zahl("TREND_TRAIL_ATR", 3.0),
           "ab_r": BT.zahl("TREND_SICHERN_AB_R", 1.0), "sichern": BT.zahl("TREND_SICHERN_PCT", 50),
           "max_tage": int(BT.zahl("TREND_MAX_TAGE", 60)), "ema_lang": int(BT.zahl("TREND_EMA_LANG", 200)),
           "swap": a.swap, "depot": a.depot, "risiko_eur": a.depot * BT.zahl("RISIKO_PCT", 0.5) / 100, "fx": 1.07}
    min_sizes = {m: MARKET_CONFIG[m].get("min_size", 0.01) for m in MARKET_CONFIG}
    z = [f"NEXUS in VeighNa {VERSION} | {datetime.now():%d.%m.%Y %H:%M}",
         f"Stop {prm['sl']:g} x ATR, Nachziehen {prm['trail']:g} x ATR, ab +{prm['ab_r']:g} R {prm['sichern']:g} % gesichert, "
         f"Risiko {prm['risiko_eur']:.2f} € je Trade", ""]
    daten = {}
    if a.kerzen:
        for m in maerkte:
            epic = MARKET_CONFIG[m]["epic"]
            daten[m] = tuple(json.load(open(os.path.join(a.kerzen, f"{epic}_{r}.json"), encoding="utf-8")) for r in ("DAY", "HOUR_4"))
    else:
        cap = BT.Capital()
        fx = [x for x in (BT._kerze(p) for p in cap.preise("EURUSD", "DAY", maxi=5)) if x]
        prm["fx"] = fx[-1]["b"][3] if fx else prm["fx"]
        trades = echte_trades(os.path.join(BT.HIER, "nexus_trend.json"))
        stunden = {}
        if trades:
            von = utc(trades[0]["start"]) - timedelta(hours=2)
            for sym in sorted({t["sym"] for t in trades if t["sym"] in MARKET_CONFIG}):
                stunden[sym] = V.stunden_laden(cap, MARKET_CONFIG[sym]["epic"], von)
                print(f"{sym}: {len(stunden[sym])} Stundenkerzen")
        z += ["1) DEINE ECHTEN TRADES, von der Regel zu Ende gespielt"] + trades_teil(trades, stunden, prm, min_sizes) + [""]
        for m in ([] if a.nur_trades else maerkte):
            epic = MARKET_CONFIG[m]["epic"]
            tag, k4 = BT.kerzen_laden(cap, epic, "DAY", a.tage, a.neu), BT.kerzen_laden(cap, epic, "HOUR_4", a.tage, a.neu)
            print(f"{m}: {len(tag)} Tageskerzen, {len(k4)} 4-Stunden-Kerzen")
            if len(tag) > AM_GROESSE and k4:
                daten[m] = (tag, k4)
            else:
                z.append(f"  {m}: zu wenig Kerzen, ausgelassen")
    if daten:
        von, bis = min(k[0]["t"] for _, k in daten.values()), max(k[-1]["t"] for _, k in daten.values())
        z.append(f"2) DIE REGEL von {von[:10]} bis {bis[:10]} (4-Stunden-Kerzen, jeder Markt für sich)")
        z += regel_teil(daten, prm, min_sizes)[0]
        z += ["", "3) VEIGHNAS EIGENE REGELN mit Werkseinstellungen auf denselben Märkten"]
        z += eigene_teil(daten, prm, None if a.kerzen else a.seit)[0]
    z += ["", "Übernacht-Kosten geschätzt. Vergangene Ergebnisse sind keine Garantie, keine Anlageempfehlung."]
    text = "\n".join(z)
    with open(BERICHT, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print("\n" + text + f"\n\nGespeichert: {BERICHT}")


if __name__ == "__main__":
    main()
