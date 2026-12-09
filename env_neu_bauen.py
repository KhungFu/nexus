#!/usr/bin/env python3
"""
Baut aus deiner bestehenden .env eine aufgeräumte .env.neu fuer NEXUS v17.
- Alle deine Werte (Schlüssel, Passwörter, Einstellungen) werden 1:1 übernommen.
- Veraltete und falsche Kommentare fliegen raus, jede Einstellung bekommt eine kurze, richtige Erklärung.
- Fehlende Einträge werden mit dem Standardwert ergänzt (im Code gilt derselbe Wert).
- Einträge, die das Skript nicht kennt, landen unverändert ganz unten.
Die alte .env wird NICHT verändert. Aufruf im NEXUS-Ordner:  python3 env_neu_bauen.py
"""
import os
import re
import sys

ALT = sys.argv[1] if len(sys.argv) > 1 else ".env"
NEU = sys.argv[2] if len(sys.argv) > 2 else ".env.neu"

# (Abschnitt, [ (Kommentarzeilen, Schlüssel, Standard oder None = nur übernehmen, wenn vorhanden) ])
VORLAGE = [
    ("TELEGRAM", [
        ("Bot-Token von BotFather (beide Namen werden gelesen)", "TELEGRAM_TOKEN", None),
        ("", "TG_TOKEN", None),
        ("Deine Chat-ID (nur du darfst den Bot bedienen)", "TELEGRAM_CHAT_ID", None),
        ("", "MY_CHAT_ID", None),
        ("", "ALLOWED_USERS", None),
        ("Sprache der Meldungen: de, en oder tr (auch per /dil)", "BOT_LANGUAGE", "tr"),
        ("Scan-Meldungen: neu = nur bei Änderungen, alle = jeder Scan", "SCAN_MELDUNGEN", "neu"),
    ]),
    ("CAPITAL.COM", [
        ("Zugang (Demo). Für Live die zweite CAPITAL_URL verwenden.", "CAPITAL_API_KEY", None),
        ("", "CAPITAL_IDENTIFIER", None),
        ("", "CAPITAL_PASSWORD", None),
        ("Fest eingestelltes Konto (Bridge). NEXUS prüft es alle 20 s und vor jeder Order.", "CAPITAL_ACCOUNT_ID", None),
        ("Demo-Adresse. Live: https://api-capital.backend-capital.com/api/v1", "CAPITAL_URL",
         "https://demo-api-capital.backend-capital.com/api/v1"),
    ]),
    ("STRATEGIE (v17)", [
        ("trend = Einstiege nur nach der Trend-Regel aus dem Backtest (E2 + X5), alter Ablauf eröffnet nichts\n"
         "alt   = alter Ablauf (Scan/Gremium/KI wie bis v16)", "STRATEGIE", "trend"),
        ("Nur diese Märkte werden im Trend-Modus echt gehandelt (Backtest: Metalle)", "TREND_MAERKTE",
         "GOLD,SILVER,PLATINUM,PALLADIUM,COPPER,ALUMINUM,ZINC,NICKEL"),
        ("Anfangs-Stop in Tagesspannen (Tages-ATR)", "TREND_SL_ATR", "2.5"),
        ("Stop wird so viele Tagesspannen hinter dem besten Kurs nachgezogen", "TREND_TRAIL_ATR", "3.0"),
        ("Ab diesem Gewinn (in R, 1 R = Anfangsrisiko) ...", "TREND_SICHERN_AB_R", "1.0"),
        ("... wird mindestens so viel Prozent des besten Gewinns gesichert", "TREND_SICHERN_PCT", "50"),
        ("Trendfilter: Kurs über/unter dieser EMA (Tage) und EMA 50 in dieselbe Richtung", "TREND_EMA_LANG", "200"),
        ("Nach so vielen Tagen wird eine Trend-Position geschlossen", "TREND_MAX_TAGE", "60"),
        ("Risiko je Trade in % des Depots (voller Stop = so viel Verlust)", "RISIKO_PCT", "0.5"),
        ("Andere Märkte als virtuelle Trades mitrechnen (keine Order, Bericht /trend)", "TREND_VIRTUELL", "true"),
    ]),
    ("POSITIONEN UND SPERREN", [
        ("Höchstens so viele offene Positionen (gilt auch im Trend-Modus)", "MAX_POSITIONEN", "5"),
        ("Höchstens so viele Märkte je Gruppe (Energie, Metalle, Agrar, Krypto); 0 = aus.\n"
         "Gilt nur im alten Ablauf - der Trend-Modus begrenzt nur über MAX_POSITIONEN.", "MAX_JE_GRUPPE", "2"),
        ("Nach so vielen Stop-Verlusten je Symbol und Tag ist das Symbol gesperrt (0 = aus)", "MAX_VERLUSTE_PRO_TAG", "3"),
        ("Nach einer Schließung so viele Stunden kein neuer Einstieg (alter Ablauf; Trend: 24 h fest)",
         "WIEDEREINSTIEG_SPERRE_STD", "6"),
        ("Höchster Spread (Ask - Bid, absoluter Preisabstand); darüber keine Order", "MAX_SPREAD", "2"),
        ("Welche Märkte überhaupt beobachtet werden (leer = alle aus capital_markets_config.py)", "TRADING_ASSETS", None),
        ("Krypto, die neu eröffnet werden darf (alle / keine / Liste)", "KRYPTO_ERLAUBT", "BTC_USD,BTC_EUR,ETH_USD,ETH_EUR"),
        ("true = Krypto nachts (23-06 Uhr) gesperrt", "KRYPTO_NACHT_SPERRE", "false"),
    ]),
    ("POSITIONSGRÖSSE (nur alter Ablauf und /manuel ohne Betrag - der Trend-Modus rechnet mit RISIKO_PCT)", [
        ("Prozent des Depots je Position", "POSITION_SIZE_PCT", "10.0"),
        ("Mindestens so viel Euro je Position", "MIN_POSITION_EUR", "100.0"),
        ("Höchstens so viel Euro je Position (leer = nur Risiko-Grenze)", "MAX_POSITION_EUR", None),
    ]),
    ("STOP UND AUSSTIEG IM ALTEN ABLAUF (Trend-Positionen sind davon ausgenommen)", [
        ("Stop-Abstand in Tagesspannen für neue Positionen (0 = fester Abstand 1,5 %)", "SL_ATR_MULT", "0.75"),
        ("Obergrenze für diesen Abstand in Prozent", "SL_MAX_PCT", "6.0"),
        ("Tage für die Tagesspanne (Tages-ATR)", "ATR_DAILY_PERIOD", "14"),
        ("Bei so viel der Tagesspanne fragt der Bot, ob er schließen soll", "ATR_DAILY_ORAN", "0.90"),
        ("Teilverkäufe in Stufen (in STUNDEN-ATR): Stufe 1/2/3 bei 1/2/3 Stunden-ATR", "MIRROR_TP_ENABLED", "true"),
        ("", "MIRROR_TP_LEVEL_1_MULT", "1.0"),
        ("", "MIRROR_TP_LEVEL_2_MULT", "2.0"),
        ("", "MIRROR_TP_LEVEL_3_MULT", "3.0"),
        ("Anteil je Stufe in %", "MIRROR_TP_CLOSE_PCT", "25.0"),
        ("Stop-Leiter: nach Stufe 1 auf Einstieg, nach Stufe 2 auf Stufe 1 ...", "STOP_LEITER", "true"),
        ("true = Ausstiegs-Wächter schließt selbst (sonst nur Vorschlag). Trend-Positionen nie.", "AUTO_EXIT", "true"),
    ]),
    ("ALTER ABLAUF: SCAN UND GREMIUM (im Trend-Modus nur noch Berichte)", [
        ("Abstand der KI-Scans in Sekunden (7200 = 2 h). Im Trend-Modus spart ein größerer Wert\n"
         "KI-Kontingent, z. B. 21600 = 6 h.", "SCAN_INTERVAL_SEC", "7200"),
        ("regeln = 5 feste Regeln + eine Gemini-Analyse | ki = 11 Mentoren + Claude-Vorsitz", "GREMIUM_MODUS", "regeln"),
        ("Bei 'regeln': so viele der 5 Regeln müssen JA sagen", "GREMIUM_MIN_JA", "4"),
        ("", "GREMIUM_MIN_JA_KRYPTO", "4"),
        ("Bei 'ki': lern = Lernmodus (nur Demo), Richtung >= x Köpfe, höchstens y dagegen", "GREMIUM_REGEL", "lern"),
        ("", "GREMIUM_LERN_RICHTUNG", "3"),
        ("", "GREMIUM_LERN_GEGEN", "1"),
        ("Märkte je Scan, KI-Anbieter, Frist und Parallelität des Gremiums", "GREMIUM_MAX_KANDIDATEN", "3"),
        ("", "GREMIUM_PROVIDER", "claude,nvidia,groq,gemini"),
        ("", "GREMIUM_FRIST", "900"),
        ("", "GREMIUM_PARALLEL", "3"),
    ]),
    ("KI-ANBIETER", [
        ("Reihenfolge der Anbieter (Ollama separat über OLLAMA_PRIORITY)", "PROVIDER_ORDER", "gemini,claude,nvidia,groq,qwen"),
        ("Claude-CLI auf dem Pi (Vorsitz und Anbieter 'claude')", "CLAUDE_CLI", None),
        ("Höchstens so viele KI-Aufrufe je Stunde; Pause nach 2 Fehlern eines Anbieters (Min.)", "KI_BUDGET_STUNDE", "120"),
        ("", "KI_PAUSE_MIN", "15"),
        ("Gemini: Schlüssel (kommagetrennt), erstes Modell, Ketten-Länge, Denk-Budget, Zeitlimit je Stimme", "GEMINI_KEYS", None),
        ("", "GEMINI_MODEL_1", "gemini-3.7-flash"),
        ("", "GEMINI_CHAIN_MAX", "4"),
        ("", "GEMINI_503_PAUSE", "6"),
        ("", "GEMINI_DENK_BUDGET", "512"),
        ("", "GEMINI_TIMEOUT_STIMME", "120"),
        ("", "GEMINI_USE_INTERACTIONS_API", "false"),
        ("Modellliste automatisch aktuell halten (alle x Stunden, Meldung bei Änderung)", "MODEL_AUTOUPDATE", "true"),
        ("", "MODEL_AUTOUPDATE_HOURS", "6"),
        ("", "MODEL_AUTOUPDATE_NOTIFY", "true"),
        ("Groq (alle Schlüssel einer Organisation teilen sich das Tageslimit)", "GROQ_KEYS", None),
        ("", "GROQ_MODEL", None),
        ("", "WHISPER_MODEL", None),
        ("Qwen über OpenRouter", "QWEN_KEYS", None),
        ("", "QWEN_MODEL", None),
        ("", "QWEN_BASE_URL", None),
        ("NVIDIA", "NVIDIA_KEYS", None),
        ("", "NVIDIA_MODEL", None),
        ("", "NVIDIA_BASE_URL", None),
        ("Ollama lokal: last = Cloud zuerst, Ollama zuletzt (first / only möglich)", "OLLAMA_URL", "http://localhost:11434"),
        ("", "OLLAMA_MODEL", None),
        ("", "OLLAMA_PRIORITY", "last"),
    ]),
    ("SCHATTENMODUS (v16.2, nur Protokoll)", [
        ("Vier Ausstiegs-Varianten je Trade mitrechnen; KI-Frage alle x Minuten; Abrechnung nach x Tagen",
         "SCHATTEN_AKTIV", "true"),
        ("", "SCHATTEN_KI", "true"),
        ("", "SCHATTEN_KI_MIN", "60"),
        ("", "SCHATTEN_MAX_TAGE", "14"),
    ]),
    ("DATENQUELLEN", [
        ("FRED (Zinsen, Makro), X/Twitter, EIA (Öl- und Gaslager)", "FRED_API_KEY", None),
        ("", "X_API_BEARER", None),
        ("", "EIA_API_KEY", None),
    ]),
]

SCHLUESSEL = re.compile(r"^\s*([A-Z][A-Z0-9_]*)\s*=(.*)$")


def lesen(pfad):
    werte, reihenfolge = {}, []
    with open(pfad, encoding="utf-8") as f:
        for zeile in f:
            m = SCHLUESSEL.match(zeile.rstrip("\n"))
            if not m:
                continue
            k, v = m.group(1), m.group(2).strip()
            if k not in werte:
                reihenfolge.append(k)
            werte[k] = v          # spätere Zeile gewinnt (wie im Bot)
    return werte, reihenfolge


def main():
    if not os.path.exists(ALT):
        sys.exit(f"{ALT} nicht gefunden - bitte im NEXUS-Ordner starten")
    werte, reihenfolge = lesen(ALT)
    bekannt, ergaenzt, z = set(), [], []
    z += ["# ═══════════════════════════════════════════════════════════════════",
          "# NEXUS CEO v17 - .env  (aufgeräumt mit env_neu_bauen.py)",
          "# Enthält Zugangsdaten: NIEMALS auf GitHub hochladen.",
          "# Leer = Standardwert aus dem Code.",
          "# ═══════════════════════════════════════════════════════════════════", ""]
    for titel, eintraege in VORLAGE:
        z += [f"# ── {titel} " + "─" * max(3, 66 - len(titel)), ""]
        for kommentar, k, std in eintraege:
            bekannt.add(k)
            if k in werte:
                v = werte[k]
            elif std is not None:
                v = std
                ergaenzt.append(f"{k}={std}")
            else:
                continue
            for kz in (kommentar.split("\n") if kommentar else []):
                z.append(f"# {kz}")
            z.append(f"{k}={v}")
        z.append("")
    rest = [k for k in reihenfolge if k not in bekannt]
    if rest:
        z += ["# ── WEITERE EINTRÄGE (unverändert übernommen; NEXUS wertet sie nicht oder nur am Rand aus) ──", ""]
        z += [f"{k}={werte[k]}" for k in rest]
        z.append("")
    with open(NEU, "w", encoding="utf-8") as f:
        f.write("\n".join(z))
    os.chmod(NEU, 0o600)
    print(f"Fertig: {NEU} ({len(werte)} Einträge übernommen)")
    if ergaenzt:
        print("Ergänzt mit Standardwert: " + ", ".join(e.split('=')[0] for e in ergaenzt))
    if rest:
        print("Unten unverändert angehängt: " + ", ".join(rest))
    # Prüfen: jeder alte Wert ist in der neuen Datei identisch
    neu_werte, _ = lesen(NEU)
    fehler = [k for k in werte if neu_werte.get(k) != werte[k]]
    print("Prüfung: alle alten Werte identisch übernommen." if not fehler else "ACHTUNG, abweichend: " + ", ".join(fehler))


if __name__ == "__main__":
    main()
