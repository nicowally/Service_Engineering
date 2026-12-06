# Security-Scan der API – Übung 3, Topic 3: OWASP API Security Scanning

Wir scannen unsere FastAPI-API mit **OWASP ZAP** (DAST – Dynamic Application Security Testing),
ergänzen den Scan um ein eigenes Prüfskript für Lücken, die ZAP nicht erkennen kann, und haben
die API gegen die gefundenen Probleme gehärtet. Grundlage ist die **OWASP API Security Top 10 (2023)**.
Alle Ergebnisse in Kapitel 3 stammen aus echten Scans des alten (vorher) und des gehärteten (nachher) Codes.

| Datei | Zweck |
|---|---|
| `security/zap-api-scan.yaml` | ZAP-Automation-Plan: OpenAPI-Import, Login-Header, Requests mit echten IDs, **aktiver** Scan, Reports |
| `security/zap-passive-scan.yaml` | Gleicher Plan ohne Angriffe (nur **passiver** Scan) – schnell und braucht wenig Speicher |
| `security/run_security_scan.sh` | Ein Befehl für alles: Test-DB, Test-API, Logik-Prüfung, ZAP-Scan |
| `security/probe_logic_flaws.py` | Prüfskript für BOLA, Broken Authentication, BFLA, Business-Flow-Missbrauch, Rate Limiting … |
| `security/reports/` | Ergebnisse (wird erzeugt, nicht in Git) |
| `app/security.py` | Härtung: Security-Header, Rate Limiting, sichere Fehlerantworten, Eingabevalidierung |
| `tests/test_security.py`, `tests/test_validation.py` | Unit-Tests für die Härtung (ohne Datenbank) |

> **Wichtig:** Der aktive ZAP-Scan legt Datensätze an, ändert und löscht sie. Niemals gegen unsere
> gemeinsame Supabase-Datenbank scannen. Das Skript startet dafür eine eigene, frische Test-Datenbank.

---

## 1. Scan starten

### Variante A: Skript (empfohlen, reproduzierbar)

Voraussetzungen: `.venv` mit `requirements.txt` (wie immer), **Docker Desktop läuft**, Ports 8001 und 5433 frei.
Unter Windows das Skript in **Git Bash** oder **WSL** ausführen (nicht in PowerShell).

```bash
cd music_backend
chmod +x security/run_security_scan.sh     # nur beim ersten Mal
./security/run_security_scan.sh
```

Das Skript

1. startet PostgreSQL 17 in Docker (`music-scan-db`, nur auf 127.0.0.1:5433) und legt Schema + Testdaten an,
2. startet die API als Test-Instanz auf `http://127.0.0.1:8001` (euer Dev-Server auf 8000 bleibt unberührt),
3. führt `probe_logic_flaws.py` aus → `security/reports/logic-flaws.md`,
4. startet die API ohne Rate Limit neu und lässt ZAP (`zaproxy/zap-stable`) den Plan ausführen →
   `security/reports/zap-report.html`, `.json`, `.md` (der aktive Scan dauert ca. 5–10 Minuten, ist auf
   max. 30 Minuten begrenzt; beim ersten Mal wird zusätzlich das ZAP-Image geladen, ca. 1–2 GB),
5. schreibt alle Requests an die Test-API mit Statuscode nach `security/reports/api.log`
   (wird bei jedem Lauf neu angelegt),
6. räumt danach API-Prozess und Datenbank-Container wieder weg (`KEEP_DB=1` zum Behalten).

Nützliche Optionen:

| Option | Wirkung |
|---|---|
| `SKIP_ZAP=1` | nur Logik-Prüfung |
| `SKIP_PROBE=1` | nur ZAP |
| `ZAP_PLAN=zap-passive-scan.yaml` | nur passiver Scan (ohne Angriffe) |
| `KEEP_DB=1` | Test-Datenbank nach dem Lauf nicht löschen |
| `SCAN_DATABASE_URL=...` | eigene Test-DB, z. B. ein zweites Supabase-Projekt – ohne Docker-Postgres |

**Speicher für den aktiven Scan:** Gegen den alten Code ist ZAP mit Exit-Code **137** abgebrochen
(Speicher voll, der Container wurde beendet). Docker Desktop unter Windows bekommt seinen Speicher von WSL2.
Lösung: in `C:\Users\<name>\.wslconfig`

```ini
[wsl2]
memory=12GB
swap=8GB
```

eintragen, Docker Desktop beenden, `wsl --shutdown` ausführen und Docker Desktop neu starten. Danach lief der
aktive Scan gegen den alten Code in 8:38 Minuten durch. Hohe CPU-Anzeigen in Docker Desktop (mehrere 1000 %)
sind normal: Die Prozentzahl ist über alle Kerne summiert.

### Variante B: ZAP Desktop (gut für Screenshots und die Live-Demo)

1. Test-Datenbank + Test-API starten, z. B. mit `KEEP_DB=1 SKIP_ZAP=1 SKIP_PROBE=1 ./security/run_security_scan.sh`
   (lässt die DB laufen) und danach in einem zweiten Terminal:
   `DATABASE_URL=postgresql+psycopg://postgres:scanpass@127.0.0.1:5433/music_scan .venv/Scripts/python.exe -m uvicorn app.main:app --port 8001`
2. ZAP Desktop (Windows: 64-Bit-Installer), Modus links oben auf **Standard Mode**.
3. **Tools → Replacer Options → Hinzufügen:** Match Type *Request Header (will add if not present)*,
   Match String `X-Username`, Replacement String `admin`, Enable.
4. **Importieren → Import an OpenAPI Definition** → `http://localhost:8001/openapi.json`.
5. Rechtsklick auf `http://localhost:8001` unter *Sites* → **Angriff → Aktiver Scan**.
6. Alternativ den Plan laden: Tab **Automation** → *Load Plan* → `security/zap-api-scan.yaml`,
   `TARGET_URL=http://127.0.0.1:8001` und die IDs aus
   `python -m security.probe_logic_flaws --base-url http://127.0.0.1:8001 --print-zap-ids` eintragen.

Achtung bei Schritt 4: Die Beispiel-Requests, die ZAP Desktop aus der OpenAPI erzeugt, sind bei uns
größtenteils unbrauchbar (siehe Kapitel 2). Ohne gültige Requests (Requester-Tab oder Plan) bleibt der
Angriff an der Validierung hängen.

### Vorher/Nachher-Vergleich

Einmal ohne Härtung (alter Stand von `app/`) und einmal mit Härtung scannen. Der `security/`-Ordner
funktioniert mit beiden Ständen.

```bash
# 1) Vorher: alten Stand holen (Änderungen an app/ noch nicht committet)
git stash
./security/run_security_scan.sh && mv security/reports security/reports-vorher
git stash pop

# 2) Nachher: gehärteten Stand scannen
./security/run_security_scan.sh && mv security/reports security/reports-nachher

# Abstürze während des Scans zählen
grep -c " 500 " security/reports-vorher/api.log
grep -c " 500 " security/reports-nachher/api.log
```

Wichtig: Die neuen Einstellungen `RATE_LIMIT_PER_MINUTE` / `DOCS_ENABLED` nicht in die `.env` schreiben,
solange ihr den alten Stand testet – die alte `app/config.py` lehnt unbekannte Schlüssel ab. Das Skript
übergibt sie als Umgebungsvariablen, das ist mit beiden Ständen kompatibel.

---

## 2. Wie der Scan aufgebaut ist (und warum)

* **OpenAPI-Import statt Spider:** FastAPI liefert unter `/openapi.json` alle Endpoints mit Parametern
  und Schemas. ZAP erzeugt daraus Requests – ein klassischer Web-Spider fände bei einer JSON-API nichts.
* **„Login“ per Replacer:** Unsere API erwartet `X-Username`. Ohne diesen Header endet fast jeder
  Request mit 401/422 und ZAP testet nur die Eingangstür. Der Plan setzt `X-Username: admin`
  in jeden Request, damit auch die Admin-Funktionen geprüft werden.
* **Echte Requests (requestor-Job):** Die Requests, die ZAP aus der OpenAPI erzeugt, sind bei uns fast alle
  ungültig: Pfad-Parameter werden wörtlich eingesetzt (`/music-items/item_id` statt einer UUID), und im
  Body von `POST /music-items/albums` fehlten sogar die Anführungszeichen um `description` (kein gültiges
  JSON). Ergebnis in ZAP Desktop: praktisch nur **422**, der Angriff erreicht die Datenbank nie. Deshalb
  schickt der Plan zusätzlich 11 gültige Requests mit echten IDs aus der Test-DB, die dann aktiv angegriffen
  werden. Das zeigt eine typische DAST-Grenze: **Ohne gültige Testdaten bleibt der Scan an der Oberfläche.**
* **Rate Limit aus:** Für den ZAP-Lauf wird `RATE_LIMIT_PER_MINUTE=0` gesetzt, sonst bekäme ZAP fast nur
  HTTP 429 und die Ergebnisse wären wertlos. Die Logik-Prüfung läuft dagegen mit der normalen Konfiguration.
* **Triage als Code:** Der `alertFilter`-Job markiert geprüfte False Positives, statt sie zu löschen.
* **`X-ZAP-Scan-ID`-Header:** ZAP schreibt in jeden Angriffs-Request die ID der Regel, die ihn geschickt hat.
  Sichtbar ist das in ZAP Desktop (Request-Tab), nicht im `api.log` – das enthält nur Methode, Pfad und Status.

---

## 3. Ergebnisse

### 3.1 Gesamtergebnis vorher/nachher

| Messung | Vorher (alter Code) | Nachher (gehärtet) |
|---|---|---|
| ZAP passiv | 1 Low (+ 1 False Positive) | 0 (+ 1 False Positive) |
| ZAP aktiv | 1 Low, 1 Info (+ 1 False Positive) | 0 Low, 1 Info (+ 1 False Positive) |
| Unbehandelte Fehler (HTTP 500) während des aktiven Scans (`api.log`) | **5** | **0** |
| Prüfskript `probe_logic_flaws.py` | **13 × LÜCKE**, 5 × WARNUNG, 2 × OK, 2 × N/A | **6 × LÜCKE**, 3 × WARNUNG, 11 × OK, 2 × N/A |

### 3.2 ZAP-Ergebnisse im Detail

| ZAP-Alert (Regel-ID) | Risiko | Vorher | Nachher | Bewertung |
|---|---|---|---|---|
| X-Content-Type-Options Header Missing (10021) | Low | ja – alle Antworten (z. B. `/users`, `/health/db`, `/openapi.json`) | nein | **echt, behoben** durch Security-Header-Middleware |
| User Agent Fuzzer (10104) | Info | ja | ja | keine Schwachstelle: ZAP meldet nur, dass sich Antworten bei anderem User-Agent unterscheiden (hier: neu erzeugte Datensätze) |
| Information Disclosure – Sensitive Information in URL (10024) | Info | ja (`?user_id=`) | ja | **False Positive**, per `alertFilter` markiert (siehe 3.4) |

Kennzahlen aus dem aktiven Scan des alten Codes (ZAP-Insights): 21 Endpoints, 65 % der Antworten 2xx,
34 % 4xx, 1 % Netzwerkfehler. Eine eigene Zeile für 5xx gibt es nicht – 5 Abstürze bei mehreren hundert
Requests fallen statistisch nicht auf. Die 117 bzw. 130 „ZAP warnings“ sind interne Meldungen von ZAP
(z. B. zu Requests, die er nicht erzeugen konnte), keine Befunde über die API.

**Erwartung vs. Realität:** Vor dem Scan hatten wir weitere Alerts erwartet (z. B. fehlende CSP,
Clickjacking-Schutz, SRI auf `/docs`, Application Error Disclosure, HTTP Only Site). Keiner davon ist
aufgetreten. Gründe: Der Plan importiert nur die API-Endpunkte aus der OpenAPI, die HTML-Seite `/docs` wird
nicht gecrawlt; die Fehlerseiten des alten Codes enthielten keine Fehlertexte (siehe 3.3); einige Regeln sind
im Image `zap-stable` nicht standardmäßig aktiv. Das ist selbst ein Ergebnis: **Was ZAP meldet, hängt stark
davon ab, was er zu sehen bekommt.**

### 3.3 False Negative: 5 Abstürze, kein Alert

Während des aktiven Scans hat die alte API **5 unbehandelte Fehler (HTTP 500)** erzeugt – nachweisbar nur im
Server-Log (`grep -c " 500 " api.log`). ZAP hat keinen davon gemeldet:

1. Ein 500er allein ist für die aktiven Regeln kein Beweis. Eine SQL-Injection-Regel erwartet z. B. eine
   Datenbank-Fehlermeldung oder ein verändertes Verhalten. Die alte API antwortete aber nur mit
   `Internal Server Error`, ohne Stacktrace oder SQL-Text.
2. Die Regel *Application Error Disclosure* (90022), die auf 500er reagieren würde, gehört zum passiven Scan –
   und der prüft die Antworten auf ZAPs eigene Angriffs-Requests standardmäßig nicht.

Ursache der Abstürze (per Code-Review und Prüfskript ermittelt, siehe 3.5 Nr. 7–8): Texte mit NUL-Zeichen
und Zahlen außerhalb des Wertebereichs wurden ungeprüft an PostgreSQL übergeben; der Datenbankfehler wurde
nicht abgefangen. Nach der Härtung werden solche Eingaben mit **422** abgelehnt, unerwartete Fehler liefern ein
generisches 500 ohne Details. Im Nachher-Scan: **0 Abstürze**.

**Lehre:** Ein DAST-Scan muss immer zusammen mit den Server-Logs ausgewertet werden.

### 3.4 False Positives (begründet)

* **Sensitive Information in URL (10024) für `user_id`** – tatsächlich aufgetreten (vorher und nachher, je
  2 Instanzen: `POST …/comments?user_id=` und `PUT …/rating?user_id=`). Die Regel schlägt beim Wort „user“
  im Parameternamen an. `user_id` ist eine UUID, kein Passwort oder Token. Das *eigentliche* Problem an
  diesem Parameter – jeder kann eine fremde ID einsetzen (BOLA) – erkennt ZAP gerade nicht.
* **User Agent Fuzzer (10104)** – reine Information, kein Sicherheitsbefund (siehe 3.2).
* Vorsorglich geprüft, im Scan aber nicht aufgetreten: *XSS Weakness in JSON Response* (eine REST-API gibt
  gespeicherte Daten zurück; `application/json`, `nosniff` und das Escaping von Svelte verhindern Ausführung)
  und *HTTP Only Site* (betrifft die lokale Test-Umgebung ohne TLS, nicht den Code).

### 3.5 Alle Befunde (vorher) und woher sie kommen

„Gefunden durch“ zeigt ehrlich, welches Werkzeug den Befund geliefert hat. Der Großteil kam nicht von ZAP,
sondern aus Code-Review und dem Prüfskript; ZAP diente vor allem zur Bestätigung (nachher 0 Alerts).

| # | OWASP 2023 | Befund | Nachweis (vorher) | Gefunden durch | Status |
|---|---|---|---|---|---|
| 1 | API2 Broken Authentication | `X-Username` ist frei wählbar, kein Passwort/Token | `GET /collections` mit `X-Username: admin` → 200 | Prüfskript | offen (Auth nötig) |
| 2 | API5 BFLA | Admin-Rolle hängt nur am Header | als `anna` → 403, mit `X-Username: admin` → 201 | Prüfskript | offen (Auth nötig) |
| 3 | API1 BOLA | Fremde Sammlung ohne Anmeldung lesbar | `GET /users/<ben>/collection` ohne Header → 200 | Prüfskript | offen (Auth nötig) |
| 4 | API1 BOLA | Kommentare im Namen anderer User | `POST …/comments?user_id=<ben>` ohne Header → 201, erscheint als „ben“ | Prüfskript | offen (Auth nötig) |
| 5 | API1/API6 | Bewertungen im Namen anderer, Durchschnitt manipulierbar | ein Client vergibt für alle 3 User 5 Sterne | Prüfskript | offen (Auth nötig) |
| 6 | API6 Business Flows | Kommentar-Spam ohne fachliches Limit | 20/20 Kommentare in 0,2 s akzeptiert | Prüfskript | offen |
| 7 | API8 Misconfiguration | NUL-Zeichen in Texten → unbehandelter DB-Fehler | `GET /music-items?search=%00` → **500** | Code-Review + Prüfskript (ZAP: nur 500er im Log, kein Alert) | **behoben** → 422 |
| 8 | API8 / API4 | Zahl größer als die DB-Spalte | `duration_seconds=99999999999` → **500** (integer out of range) | Code-Review + Prüfskript (ZAP: nur 500er im Log, kein Alert) | **behoben** → 422 |
| 9 | API4 Resource Consumption | Beliebig große Texte | 1 MB in `description` → 201 | Prüfskript | **behoben** → 422 (max. 5000) |
| 10 | API4 Resource Consumption | Kein Rate Limiting | 150 Requests in 0,5 s, kein 429 | Prüfskript | **behoben** → 429 ab 120/min |
| 11 | API4 Resource Consumption | Keine Obergrenze für Ergebnislisten | `GET /music-items` liefert immer alles | Prüfskript | **behoben** → `limit` (Standard 200, max. 500) |
| 12 | API8 Misconfiguration | Keine Security-Header (nosniff, CSP, Cache-Control, Frame-Schutz) | auf allen Antworten | **ZAP (10021)** + Prüfskript | **behoben** |
| 13 | API8 Misconfiguration | Health-Check verrät DB-Version, Fehlertexte verraten Interna | `/health/db` → `PostgreSQL 16.15 (Ubuntu …)` | Prüfskript | **behoben** |
| 14 | API8 Misconfiguration | Fehlermeldungen spiegeln Eingaben (422 mit `input`, 401 mit Username) | `GET /music-items/abc<img src=x>` → Payload im JSON | Prüfskript | **behoben** |
| 15 | API8 / Injection | `javascript:`-Links als `external_url` speicherbar (Stored-XSS für Clients) | `external_url=javascript:alert(1)` → 201 | Prüfskript | **behoben** → nur http(s) |
| 16 | API3 BOPLA | Unbekannte Felder (z. B. `id`, `created_by_id`) wurden still ignoriert | 201 | Prüfskript | **verbessert** → 422 |
| 17 | API3 BOPLA | Benutzerliste inkl. Rollen ohne Anmeldung | `GET /users` → alle User + Rollen | Prüfskript | offen (Warnung) |
| 18 | API9 Inventory | `/docs` + `/openapi.json` öffentlich, nennt Testkonten | 200 | Prüfskript | abschaltbar: `DOCS_ENABLED=false` |
| – | API7 SSRF / API10 Unsafe Consumption | API ruft keine fremden URLs/APIs auf | – | Code-Review | nicht zutreffend |

### 3.6 Implementierungsfehler vs. Designfehler

* **Implementierungsfehler** – der Code macht etwas falsch (z. B. Absturz bei NUL-Zeichen, fehlende Header,
  keine Größenlimits). Diese Fehler lassen sich durch Härtung beheben – das ist geschehen (Nr. 7–16).
* **Design- bzw. Logikfehler** – eine Sicherheitsprüfung fehlt komplett. Die API fragt nie, *wer* eine
  Anfrage schickt und *ob* derjenige das darf; was nicht geprüft wird, lässt der Code einfach zu. Das betrifft
  die 6 offenen Lücken (Nr. 1–6). Sie sind kein Bug im engeren Sinn, sondern eine fehlende Funktion:
  echte Authentifizierung und Autorisierung.

### 3.7 Was ZAP nicht (zuverlässig) erkennen kann

ZAP sieht nur HTTP-Requests und -Antworten. Was „erlaubt“ ist, steht in unserer Fachlogik – die kennt ZAP nicht.

| OWASP 2023 | Warum ZAP es nicht findet | Bei uns |
|---|---|---|
| API1 BOLA | ZAP weiß nicht, wem ein Objekt gehört; eine 200-Antwort auf eine fremde `user_id` sieht „korrekt“ aus | Nr. 3–5, nur per Prüfskript nachweisbar |
| API2 Broken Authentication | ZAP behandelt `X-Username` wie jeden anderen Header; dass er frei wählbar ist, ist eine Designfrage | Nr. 1 |
| API3 BOPLA | Welche Felder sensibel sind (Rolle, E-Mail) oder nicht beschreibbar sein dürfen, ist Fachwissen | Nr. 16–17 |
| API5 BFLA | ZAP scannt mit *einer* Identität; die Rechte-Matrix User ↔ Admin ist ihm unbekannt | Nr. 2 |
| API6 Business Flows | Missbrauch gültiger Abläufe (Bewertungen pushen, Spam) besteht aus lauter erlaubten Requests | Nr. 5–6 |
| API4 Rate Limiting | ZAP misst keine Limits; Pagination/Größenlimits bewertet es nicht | Nr. 9–11 |
| API8 unbehandelte Fehler | 500er ohne Fehlertext werden im aktiven Scan nicht gemeldet (False Negative) | Nr. 7–8, siehe 3.3 |
| API9 Inventory | ZAP findet `/docs`, bewertet aber nicht, ob die Doku öffentlich sein darf | Nr. 18 |
| API10 Unsafe Consumption | Betrifft ausgehende Aufrufe des Servers – unsichtbar für einen Scanner von außen | nicht zutreffend |

Diese Punkte prüft `probe_logic_flaws.py` (Spalte „Von ZAP erkennbar?“ im Markdown-Report).
ZAP hätte für API1/API5 das *Access Control Testing*-Add-on – das braucht aber manuell gepflegte
User-Rollen und Zugriffsregeln je URL und echte Logins mehrerer User.

### 3.8 Umgesetzte Härtung

| Maßnahme | OWASP | Wo |
|---|---|---|
| Security-Header auf allen Antworten (`nosniff`, CSP, `X-Frame-Options`, `Cache-Control: no-store`, `Referrer-Policy`, CORP, Permissions-Policy, HSTS bei HTTPS) | API8 | `app/security.py` |
| Unerwartete Fehler → generisches `500 {"detail": "Interner Serverfehler"}`, Details nur ins Log | API8 | `app/security.py` |
| Validierungsfehler ohne Echo der Eingabe; DB-Datenfehler → 422, Integritätsfehler → 409 | API8 | `app/security.py` |
| NUL-Zeichen abgelehnt, unbekannte Felder abgelehnt (`extra="forbid"`) | API3, API8 | `InputModel` in `app/security.py` |
| Obergrenzen: Beschreibung 5000 Zeichen, Dauer ≤ 24 h, ≤ 500 Tracks, Suche ≤ 100 Zeichen, `limit` ≤ 500 | API4 | `app/main.py` |
| `external_url` nur `http://`/`https://` | Injection/Stored XSS | `app/main.py` |
| Rate Limiting pro Client-IP (`RATE_LIMIT_PER_MINUTE`, Standard 120) | API4 | `app/security.py`, `app/config.py` |
| Health-Check ohne DB-Version und ohne Fehlerdetails | API8 | `app/main.py` |
| 401 ohne Echo des Usernamens; 401/403/429 werden geloggt | API2, Logging | `app/main.py`, `app/security.py` |
| API-Doku abschaltbar (`DOCS_ENABLED=false`) | API9 | `app/main.py`, `app/config.py` |

**Bewusst nicht behoben (Ausblick):** Nr. 1–6. Die Ursache ist, dass es keine echte Authentifizierung gibt.
Die Lösung wäre z. B. OAuth2/OpenID Connect (Keycloak, Topic 1): Die API prüft ein signiertes JWT,
liest daraus User und Rolle, und `user_id`-Parameter für Kommentare/Bewertungen entfallen (der User
kommt aus dem Token). Zusätzlich fachliche Limits (z. B. max. Kommentare pro User und Minute).
Prüfen ließe sich das dann mit dem ZAP Access Control Add-on oder Burp Suite + Autorize (siehe Kapitel 5).

---

## 4. Fazit

* ZAP lief nach Anpassungen (Replacer-Header, echte Requests, mehr Docker-Speicher) passiv und aktiv gegen
  beide Stände. Er fand **einen echten Befund** (fehlender `nosniff`-Header), der behoben ist, und einen
  False Positive. Die **5 Abstürze**, die er beim alten Code selbst ausgelöst hat, meldete er nicht.
* Das eigene Prüfskript fand **13 Lücken**; nach der Härtung sind es **6**. Die verbleibenden 6 sind
  Design-/Logikfehler (fehlende Authentifizierung und Autorisierung), die sich nicht durch Härtung, sondern
  nur durch eine neue Funktion lösen lassen.
* **Ein grüner ZAP-Scan heißt nicht „sicher“.** DAST findet technische Fehler an der Oberfläche, aber keine
  Logik- und Berechtigungsfehler. Dafür braucht es Server-Logs, eigene Tests mit Fachwissen und Code-Review.

---

## 5. Zusätzliche Tools, um die Abdeckung zu erweitern

| Lücke im Scan | Tool | Art |
|---|---|---|
| Unsicherer Code, der nie per HTTP erreicht wird (z. B. `eval`, unsichere Defaults) | **Bandit**, **Semgrep** (OWASP-Regeln), CodeQL | SAST |
| Bekannte Schwachstellen in Abhängigkeiten (FastAPI, Starlette, Vite …) | **pip-audit**, OSV-Scanner, `npm audit`, Dependabot | SCA |
| Tieferes API-Fuzzing auf Basis der OpenAPI-Spezifikation (500er, Schema-Verstöße) – hätte die Abstürze aus 3.3 direkt als Fehler gemeldet | **Schemathesis**, RESTler | API-Fuzzing |
| BOLA/BFLA mit mehreren Usern | ZAP Access Control Add-on, Burp Suite + Autorize/AuthMatrix, eigene pytest-/Postman-Tests | Autorisierungstests |
| Rate Limiting, Lastverhalten | k6, Locust | Lasttests |
| Versehentlich committete Secrets (z. B. `.env`) | gitleaks, TruffleHog | Secret Scanning |
| Container/Infrastruktur | Trivy | Image-/IaC-Scan |
| Schutz im Betrieb | API-Gateway/WAF (Rate Limits, Schema-Validierung, TLS) | Runtime |

---

## 6. Tests

```bash
python -m unittest discover -s tests          # Unit-Tests inkl. Härtung, ohne Datenbank
python -m security.probe_logic_flaws          # Logik-Prüfung gegen den laufenden Dev-Server (Port 8000)
```

Die Logik-Prüfung legt kurz Testdaten an (Titel beginnen mit `[security-probe]`) und löscht sie am Ende
wieder. Trotzdem gilt auch hier: am besten gegen die Test-Datenbank laufen lassen.

Der letzte Test schickt 150 Requests auf einmal, um das Rate Limit auszulösen. Danach bekommt euer Rechner
bis zu 60 Sekunden lang HTTP 429 – auch das Frontend, weil im Dev-Betrieb alle Requests über den
Vite-Proxy von `127.0.0.1` kommen. Für eine Live-Demo direkt vor dem Frontend: `--burst 0` (Test überspringen)
oder kurz warten.