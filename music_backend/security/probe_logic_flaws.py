"""
Prüfskript für Schwachstellen, die ein DAST-Scanner wie OWASP ZAP NICHT zuverlässig findet.

ZAP kennt die Fachlogik nicht: Er weiß nicht, dass anna die Sammlung von ben nicht lesen
soll oder dass der Header X-Username kein Login ist. Dieses Skript testet genau solche
Logik-Lücken (OWASP API Security Top 10, Ausgabe 2023) gegen eine laufende API und
prüft nebenbei die Härtungsmaßnahmen aus app/security.py.

Aufruf (im Ordner music_backend, die API muss laufen):
    python -m security.probe_logic_flaws
    python -m security.probe_logic_flaws --base-url http://127.0.0.1:8001 --report security/reports/logic-flaws.md

Das Skript legt kurzzeitig Testdaten an (Tracks mit "[security-probe]" im Titel, dazu
Kommentare, Bewertungen und Sammlungseinträge) und löscht sie am Ende wieder – die
Kommentare/Bewertungen verschwinden per ON DELETE CASCADE mit dem Track. Trotzdem am
besten gegen die Test-Datenbank laufen lassen (siehe security/README.md).

Status der Ergebnisse:
    LÜCKE    Schwachstelle nachgewiesen
    WARNUNG  Risiko bzw. Best Practice verletzt, aber keine direkt ausnutzbare Lücke
    OK       Schutz greift
    N/A      trifft auf diese API nicht zu
Nur Python-Standardbibliothek – keine zusätzlichen Pakete nötig.
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

PROBE_PREFIX = "[security-probe]"
STATUS_ORDER = {"LÜCKE": 0, "WARNUNG": 1, "OK": 2, "N/A": 3}


@dataclass
class Result:
    owasp: str  # z. B. "API1:2023 BOLA"
    title: str
    status: str  # LÜCKE / WARNUNG / OK / N/A
    evidence: str  # was genau getestet wurde und was zurückkam
    zap: str  # erkennt ZAP das? "nein" / "teilweise" / "ja"


@dataclass
class Response:
    status: int
    body: object  # JSON (dict/list) oder Text
    headers: dict

    @property
    def text(self) -> str:
        return self.body if isinstance(self.body, str) else json.dumps(self.body, ensure_ascii=False)


class Api:
    """Minimaler HTTP-Client (urllib) für die Music Collection API."""

    def __init__(self, base_url: str, timeout: float = 15):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.count = 0
        # Lokale Test-API direkt ansprechen, auch wenn ein System-Proxy gesetzt ist
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, method: str, path: str, *, user: str | None = None, body=None,
             params: dict | None = None, retry_on_429: bool = True) -> Response:
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if user:
            headers["X-Username"] = user  # der "Login" dieser API – frei wählbar!
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self.opener.open(request, timeout=self.timeout) as resp:
                status, raw, resp_headers = resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as err:  # 4xx/5xx sind hier normale Ergebnisse
            status, raw, resp_headers = err.code, err.read(), err.headers
        self.count += 1

        if status == 429 and retry_on_429:  # Rate Limit aus app/security.py: kurz warten
            try:
                wait = min(int(resp_headers.get("Retry-After", "5")), 65)
            except ValueError:
                wait = 5
            print(f"   … Rate Limit erreicht, warte {wait} s")
            time.sleep(wait)
            return self.call(method, path, user=user, body=body, params=params, retry_on_429=False)

        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", "replace")
        return Response(status, parsed, {k.lower(): v for k, v in resp_headers.items()})


class Probe:
    def __init__(self, api: Api, admin_name: str):
        self.api = api
        self.admin_name = admin_name
        self.results: list[Result] = []
        self.created: list[str] = []  # IDs der angelegten Test-Tracks (werden am Ende gelöscht)

    # --- Hilfsfunktionen -------------------------------------------------------
    def add(self, owasp, title, status, evidence, zap):
        self.results.append(Result(owasp, title, status, evidence, zap))
        print(f" [{status:<7}] {owasp} – {title}\n            {evidence}")

    def create_track(self, title_suffix: str, **fields) -> Response:
        body = {"title": f"{PROBE_PREFIX} {title_suffix}", **fields}
        response = self.api.call("POST", "/music-items/tracks", user=self.admin_name, body=body)
        if response.status == 201 and isinstance(response.body, dict):
            self.created.append(response.body["id"])
        return response

    def cleanup_leftovers(self):
        """Testobjekte eines früher abgebrochenen Laufs entfernen."""
        found = self.api.call("GET", "/music-items", params={"search": PROBE_PREFIX})
        if found.status == 200 and isinstance(found.body, list):
            for item in found.body:
                if item["title"].startswith(PROBE_PREFIX):
                    self.api.call("DELETE", f"/music-items/{item['id']}", user=self.admin_name)

    def cleanup(self):
        for item_id in self.created:
            self.api.call("DELETE", f"/music-items/{item_id}", user=self.admin_name)
        self.created.clear()

    # --- Ablauf ------------------------------------------------------------------
    def run(self, burst: int):
        users_response = self.api.call("GET", "/users")
        if users_response.status != 200 or not isinstance(users_response.body, list):
            raise SystemExit(f"GET /users lieferte HTTP {users_response.status} – läuft die API?")
        users = users_response.body
        normal = [u for u in users if u["role"] == "user"]
        if not any(u["username"] == self.admin_name and u["role"] == "admin" for u in users):
            raise SystemExit(f"Admin '{self.admin_name}' nicht gefunden (Option --admin).")
        if len(normal) < 2:
            raise SystemExit("Es werden mindestens zwei User mit Rolle 'user' benötigt (python -m scripts.seed).")
        attacker, victim = normal[0], normal[1]  # im Seed: anna greift ben an
        print(f"Ziel: {self.api.base}   Angreifer: {attacker['username']}   Opfer: {victim['username']}\n")

        self.cleanup_leftovers()
        setup = self.create_track("Testobjekt")
        if setup.status != 201:
            raise SystemExit(f"Konnte kein Testobjekt anlegen (HTTP {setup.status}): {setup.text[:200]}")
        item_id = setup.body["id"]

        try:
            self.check_authentication()
            self.check_function_level(attacker, setup)
            self.check_object_level(attacker, victim, item_id)
            self.check_property_level(attacker, users)
            self.check_business_flows(attacker, users, item_id)
            self.check_resource_limits()
            self.check_misconfiguration()
            self.check_inventory()
            self.add("API7:2023 SSRF", "Server ruft fremde URLs auf?", "N/A",
                     "Die API speichert external_url nur, ruft aber selbst keine URLs auf.", "teilweise")
            self.add("API10:2023 Unsafe Consumption", "Daten fremder APIs ungeprüft übernommen?", "N/A",
                     "Das Backend konsumiert keine Drittanbieter-APIs (nur die eigene Datenbank).", "nein")
        finally:
            self.cleanup()  # vor dem Burst-Test, sonst bremst das Rate Limit das Aufräumen

        self.check_rate_limit(burst)

    # --- API2 / API5: Identität und Rollen -----------------------------------------
    def check_authentication(self):
        r = self.api.call("GET", "/collections", user=self.admin_name)
        if r.status == 200:
            self.add("API2:2023 Broken Authentication", "Login ohne Passwort/Token",
                     "LÜCKE", f"GET /collections nur mit 'X-Username: {self.admin_name}' -> HTTP 200 "
                              "(Identität wird ungeprüft vom Client übernommen)", "nein")
        else:
            self.add("API2:2023 Broken Authentication", "Login ohne Passwort/Token",
                     "OK", f"GET /collections nur mit X-Username -> HTTP {r.status}", "nein")

    def check_function_level(self, attacker: dict, setup: Response):
        r = self.api.call("POST", "/music-items/tracks", user=attacker["username"],
                          body={"title": f"{PROBE_PREFIX} BFLA"})
        if r.status == 201:
            self.created.append(r.body["id"])
            self.add("API5:2023 BFLA", "Admin-Funktion als normaler User", "LÜCKE",
                     f"POST /music-items/tracks als {attacker['username']} -> HTTP 201", "nein")
        elif setup.status == 201:
            self.add("API5:2023 BFLA", "Admin-Funktion als normaler User", "LÜCKE",
                     f"Rollenprüfung vorhanden ({attacker['username']} -> HTTP {r.status}), aber mit "
                     f"'X-Username: {self.admin_name}' -> HTTP 201: Admin-Recht hängt nur am Header", "nein")
        else:
            self.add("API5:2023 BFLA", "Admin-Funktion als normaler User", "OK",
                     f"{attacker['username']} -> HTTP {r.status}", "nein")

    # --- API1: Zugriff auf fremde Objekte -------------------------------------------
    def check_object_level(self, attacker: dict, victim: dict, item_id: str):
        name = victim["username"]
        r = self.api.call("GET", f"/users/{victim['id']}/collection")
        count = len(r.body) if isinstance(r.body, list) else "?"
        self.add("API1:2023 BOLA", f"Sammlung von {name} lesen (ohne Anmeldung)",
                 "LÜCKE" if r.status == 200 else "OK",
                 f"GET /users/<{name}>/collection ohne X-Username -> HTTP {r.status} ({count} Einträge)", "nein")

        r = self.api.call("POST", f"/music-items/{item_id}/comments", params={"user_id": victim["id"]},
                          body={"text": f"{PROBE_PREFIX} Kommentar im Namen von {name}"})
        shown_as = r.body.get("username") if isinstance(r.body, dict) else None
        self.add("API1:2023 BOLA", f"Kommentar im Namen von {name} schreiben",
                 "LÜCKE" if r.status == 201 else "OK",
                 f"POST …/comments?user_id=<{name}> ohne Anmeldung -> HTTP {r.status}"
                 + (f", erscheint als '{shown_as}'" if shown_as else ""), "nein")

        r = self.api.call("PUT", f"/music-items/{item_id}/rating", params={"user_id": victim["id"]},
                          body={"stars": 1})
        self.add("API1:2023 BOLA", f"Bewertung im Namen von {name} abgeben",
                 "LÜCKE" if r.status == 200 else "OK",
                 f"PUT …/rating?user_id=<{name}> ohne Anmeldung -> HTTP {r.status}", "nein")

        r = self.api.call("POST", f"/users/{victim['id']}/collection", user=attacker["username"],
                          body={"music_item_id": item_id})
        if r.status == 201:
            self.add("API1:2023 BOLA", f"Sammlung von {name} als {attacker['username']} ändern", "LÜCKE",
                     f"POST /users/<{name}>/collection als {attacker['username']} -> HTTP 201", "nein")
        else:
            self.add("API1:2023 BOLA", f"Sammlung von {name} als {attacker['username']} ändern", "OK",
                     f"HTTP {r.status} – Besitzer-Prüfung greift, ist aber nur so stark wie die "
                     f"Identität (mit 'X-Username: {name}' klappt es, siehe API2)", "nein")

    # --- API3: Eigenschaften von Objekten ---------------------------------------------
    def check_property_level(self, attacker: dict, users: list):
        fixed_id = str(uuid.uuid4())
        r = self.create_track("Mass Assignment", id=fixed_id, type="album", created_by_id=attacker["id"])
        if r.status == 201:
            hijacked = r.body.get("id") == fixed_id or r.body.get("type") == "album"
            self.add("API3:2023 BOPLA", "Mass Assignment (id, type, created_by_id mitschicken)",
                     "LÜCKE" if hijacked else "OK",
                     "Zusatzfelder wurden übernommen" if hijacked else
                     "HTTP 201, Zusatzfelder werden stillschweigend ignoriert (besser: mit 422 ablehnen)", "nein")
        else:
            self.add("API3:2023 BOPLA", "Mass Assignment (id, type, created_by_id mitschicken)", "OK",
                     f"HTTP {r.status} – unbekannte Felder werden abgelehnt", "nein")

        fields = sorted(users[0].keys()) if users else []
        status = "LÜCKE" if "email" in fields else "WARNUNG"
        self.add("API3:2023 BOPLA", "Benutzerliste ohne Anmeldung", status,
                 f"GET /users -> {len(users)} User mit Feldern {fields} (User-Enumeration, "
                 "Admin-Konten erkennbar)", "nein")

    # --- API6: Missbrauch von Geschäftsabläufen ---------------------------------------
    def check_business_flows(self, attacker: dict, users: list, item_id: str):
        for user in users:
            self.api.call("PUT", f"/music-items/{item_id}/rating", params={"user_id": user["id"]},
                          body={"stars": 5})
        r = self.api.call("GET", f"/music-items/{item_id}/rating")
        count = r.body.get("count") if isinstance(r.body, dict) else None
        average = r.body.get("average") if isinstance(r.body, dict) else None
        self.add("API6:2023 Business Flows", "Bewertungen manipulieren",
                 "LÜCKE" if count == len(users) else "OK",
                 f"Ein einziger Client vergibt für alle {len(users)} User 5 Sterne -> "
                 f"{count} Bewertungen, Durchschnitt {average}", "nein")

        started = time.perf_counter()
        statuses = [
            self.api.call("POST", f"/music-items/{item_id}/comments", params={"user_id": attacker["id"]},
                          body={"text": f"{PROBE_PREFIX} Spam {i}"}).status
            for i in range(20)
        ]
        accepted = statuses.count(201)
        self.add("API6:2023 Business Flows", "Kommentar-Spam", "WARNUNG" if accepted == 20 else "OK",
                 f"{accepted}/20 Kommentare in {time.perf_counter() - started:.1f} s akzeptiert "
                 "(kein fachliches Limit pro User)", "nein")

    # --- API4: Ressourcenverbrauch --------------------------------------------------------
    def check_resource_limits(self):
        r = self.create_track("Große Payload", description="A" * 1_000_000)
        self.add("API4:2023 Resource Consumption", "1 MB Text in description",
                 "LÜCKE" if r.status == 201 else "OK",
                 f"POST /music-items/tracks mit 1.000.000 Zeichen -> HTTP {r.status}", "nein")

        r = self.api.call("GET", "/music-items", params={"limit": 100000})
        if r.status == 200:
            self.add("API4:2023 Resource Consumption", "Ergebnismenge begrenzt?", "WARNUNG",
                     f"GET /music-items?limit=100000 -> HTTP 200 mit {len(r.body)} Einträgen "
                     "(keine Obergrenze / Pagination)", "nein")
        else:
            self.add("API4:2023 Resource Consumption", "Ergebnismenge begrenzt?", "OK",
                     f"GET /music-items?limit=100000 -> HTTP {r.status} (Obergrenze erzwungen)", "nein")

    def check_rate_limit(self, burst: int):
        if burst <= 0:
            self.add("API4:2023 Resource Consumption", "Rate Limiting", "N/A", "übersprungen (--burst 0)", "nein")
            return
        started = time.perf_counter()
        statuses = [self.api.call("GET", "/users", retry_on_429=False).status for _ in range(burst)]
        elapsed = time.perf_counter() - started
        if 429 in statuses:
            self.add("API4:2023 Resource Consumption", "Rate Limiting", "OK",
                     f"Nach {statuses.index(429) + 1} von {burst} Requests HTTP 429", "nein")
            print("            Hinweis: Dieser Rechner bekommt jetzt bis zu 60 s lang HTTP 429 – auch das "
                  "Frontend (Vite-Proxy). Kurz warten.")
        else:
            self.add("API4:2023 Resource Consumption", "Rate Limiting", "LÜCKE",
                     f"{burst} Requests in {elapsed:.1f} s ohne HTTP 429", "nein")

    # --- API8: Fehlkonfiguration -------------------------------------------------------
    def check_misconfiguration(self):
        r = self.api.call("GET", "/music-items", params={"search": "\x00"})
        self.add("API8:2023 Misconfiguration", "NUL-Zeichen im Suchbegriff",
                 "LÜCKE" if r.status >= 500 else "OK",
                 f"GET /music-items?search=%00 -> HTTP {r.status}"
                 + (" (unbehandelter Datenbankfehler)" if r.status >= 500 else ""), "teilweise")

        r = self.create_track("Overflow", duration_seconds=99_999_999_999)
        self.add("API8:2023 Misconfiguration", "Zahl größer als die DB-Spalte",
                 "LÜCKE" if r.status >= 500 else "OK",
                 f"duration_seconds=99999999999 -> HTTP {r.status}"
                 + (" (integer out of range in PostgreSQL)" if r.status >= 500 else ""), "teilweise")

        r = self.create_track("JavaScript-Link", external_url="javascript:alert(document.domain)")
        self.add("API8:2023 Misconfiguration", "javascript:-Link als external_url",
                 "LÜCKE" if r.status == 201 else "OK",
                 f"HTTP {r.status}" + (" – gespeichert, Stored-XSS-Gefahr für Clients, die den Link anzeigen"
                                       if r.status == 201 else " – nur http(s) erlaubt"), "nein")

        marker = "probe<x>"
        r = self.api.call("GET", f"/music-items/{urllib.parse.quote(marker)}")
        reflected = marker in r.text
        self.add("API8:2023 Misconfiguration", "Fehlermeldungen spiegeln Eingaben",
                 "WARNUNG" if reflected else "OK",
                 f"GET /music-items/probe<x> -> HTTP {r.status}, Eingabe "
                 + ("wird zurückgegeben" if reflected else "wird nicht zurückgegeben"), "teilweise")

        r = self.api.call("GET", "/health/db")
        leaks = "postgresql" in r.text.lower()
        self.add("API8:2023 Misconfiguration", "Health-Check verrät Interna",
                 "LÜCKE" if leaks else "OK",
                 f"GET /health/db -> {r.text[:90]}" + ("…" if len(r.text) > 90 else ""), "nein")

        r = self.api.call("GET", "/users")
        wanted = ["x-content-type-options", "content-security-policy", "cache-control"]
        missing = [h for h in wanted if h not in r.headers]
        self.add("API8:2023 Misconfiguration", "Security-Header",
                 "LÜCKE" if missing else "OK",
                 f"fehlen: {', '.join(missing)}" if missing else "nosniff, CSP und Cache-Control gesetzt", "ja")

    # --- API9: Inventar / Dokumentation -----------------------------------------------
    def check_inventory(self):
        r = self.api.call("GET", "/openapi.json")
        if r.status == 200:
            description = r.body.get("info", {}).get("description", "") if isinstance(r.body, dict) else ""
            extra = ", nennt Testkonten" if "Testuser" in description else ""
            self.add("API9:2023 Inventory", "API-Spezifikation öffentlich", "WARNUNG",
                     f"/openapi.json und /docs ohne Anmeldung erreichbar{extra} "
                     "(in Produktion DOCS_ENABLED=false)", "teilweise")
        else:
            self.add("API9:2023 Inventory", "API-Spezifikation öffentlich", "OK",
                     f"/openapi.json -> HTTP {r.status}", "teilweise")


def write_report(path: Path, api: Api, results: list[Result]) -> None:
    lines = [
        "# Logik-Prüfung der Music Collection API (OWASP API Security Top 10, 2023)",
        "",
        f"- Ziel: `{api.base}`",
        f"- Zeitpunkt: {datetime.now():%Y-%m-%d %H:%M}",
        f"- Requests: {api.count}",
        f"- Ergebnis: {summary(results)}",
        "",
        "| Status | OWASP | Prüfung | Nachweis | Von ZAP erkennbar? |",
        "|---|---|---|---|---|",
    ]
    for r in sorted(results, key=lambda x: STATUS_ORDER.get(x.status, 9)):
        evidence = r.evidence.replace("|", "\\|")
        lines.append(f"| **{r.status}** | {r.owasp} | {r.title} | {evidence} | {r.zap} |")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def summary(results: list[Result]) -> str:
    counts = {s: sum(r.status == s for r in results) for s in STATUS_ORDER}
    return ", ".join(f"{n} × {s}" for s, n in counts.items() if n)


def zap_ids(api: Api) -> tuple[str, str, str]:
    """Echte IDs für den ZAP-Plan: ein normaler User, ein Album/eine Playlist und ein Track,
    der weder darin noch in der Sammlung des Users ist (damit die Requests im Plan gelingen)."""
    users = api.call("GET", "/users").body
    items = api.call("GET", "/music-items").body
    user = next(u for u in users if u["role"] == "user")
    container = next(i for i in items if i["type"] in ("album", "playlist"))
    taken = {t["id"] for t in api.call("GET", f"/music-items/{container['id']}").body["tracks"]}
    taken |= {e["music_item"]["id"] for e in api.call("GET", f"/users/{user['id']}/collection").body}
    tracks = [i for i in items if i["type"] == "track"]
    track = next((t for t in tracks if t["id"] not in taken), tracks[0])
    return user["id"], container["id"], track["id"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Prüft Logik-Lücken (OWASP API Top 10), die ZAP nicht findet.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="URL der laufenden API")
    parser.add_argument("--admin", default="admin", help="Username eines Admins (Standard: admin)")
    parser.add_argument("--burst", type=int, default=150,
                        help="Anzahl Requests für den Rate-Limit-Test (0 = Test überspringen)")
    parser.add_argument("--report", type=Path, help="Ergebnis zusätzlich als Markdown-Datei speichern")
    parser.add_argument("--strict", action="store_true", help="Exit-Code 1, wenn eine LÜCKE gefunden wurde")
    parser.add_argument("--print-zap-ids", action="store_true",
                        help="nur 'USER_ID ITEM_ID TRACK_ID' für den ZAP-Plan ausgeben (nutzt run_security_scan.sh)")
    args = parser.parse_args()

    api = Api(args.base_url)
    if args.print_zap_ids:
        print(*zap_ids(api))
        return 0

    probe = Probe(api, args.admin)
    print("Logik-Prüfung (OWASP API Security Top 10, 2023) – legt kurz Testdaten an und löscht sie wieder.")
    try:
        probe.run(args.burst)
    except urllib.error.URLError as exc:
        print(f"\nAPI unter {args.base_url} nicht erreichbar ({exc.reason}). Läuft uvicorn?")
        return 2

    print(f"\nErgebnis: {summary(probe.results)}   ({api.count} Requests)")
    if args.report:
        write_report(args.report, api, probe.results)
        print(f"Markdown-Report: {args.report}")
    return 1 if args.strict and any(r.status == "LÜCKE" for r in probe.results) else 0


if __name__ == "__main__":
    sys.exit(main())