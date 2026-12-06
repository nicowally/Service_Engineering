"""
Sicherheits-Härtung der API (KV Service Engineering, Übung 3 – OWASP API Security).

Hier liegt alles, was nicht zur Fachlogik gehört, sondern die API robuster macht.
main.py bindet die Teile mit install_security(app) ein.

  SecurityHeadersMiddleware   Security-Header auf jeder Antwort, keine internen
                              Fehlerdetails, Logging von 401/403/500
                              (OWASP API8 Security Misconfiguration)
  RateLimitMiddleware         einfaches Rate Limiting pro Client-IP, loggt 429
                              (OWASP API4 Unrestricted Resource Consumption)
  install_exception_handlers  Validierungsfehler ohne Echo der Eingabe,
                              DB-Fehler als 409/422 statt 500
  InputModel, HttpUrlStr,     Eingabevalidierung für die DTOs in main.py:
  reject_nul                  keine NUL-Zeichen, keine unbekannten Felder,
                              Links nur mit http(s)

Wichtig: Die eigentliche Ursache der größten Lücken (BOLA, Broken Authentication,
Admin-Rechte per X-Username-Header) behebt diese Datei NICHT. Dafür braucht es
echte Authentifizierung (z. B. OAuth2/OpenID Connect mit Keycloak und JWT) –
siehe security/README.md.
"""

import logging
import time
from typing import Annotated

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints, field_validator
from sqlalchemy.exc import DataError, IntegrityError
from starlette.middleware.base import BaseHTTPMiddleware

# Meldungen erscheinen mit im uvicorn-Terminal (gleiches Format wie uvicorn selbst)
logger = logging.getLogger("uvicorn.error")

# Seiten der API-Dokumentation: Swagger UI / ReDoc laden Skripte von einem CDN,
# deshalb bekommen sie eine lockerere Content-Security-Policy als die JSON-API.
DOCS_PATHS = ("/docs", "/redoc")


# ===========================================================================
# 1. Eingabevalidierung (wird von den DTOs in main.py verwendet)
# ===========================================================================
def reject_nul(value: str | None) -> str | None:
    """PostgreSQL kann keine NUL-Zeichen (\\x00) speichern -> früher 500er, jetzt 422."""
    if value is not None and "\x00" in value:
        raise ValueError("NUL-Zeichen (\\x00) sind nicht erlaubt")
    return value


def require_http_url(value: str | None) -> str | None:
    """Links nur mit http:// oder https:// – verhindert z. B. 'javascript:'-Links,
    die ein Client später als anklickbaren Link ausgeben könnte (Stored XSS)."""
    if value is not None and not value.lower().startswith(("http://", "https://")):
        raise ValueError("Nur http:// oder https:// Links sind erlaubt")
    return value


# Typ für external_url: max. 1024 Zeichen (wie die DB-Spalte) und nur http(s)-Links.
# Die Längenprüfung steht bewusst VOR dem Validator, damit die Fehlermeldung stimmt.
HttpUrlStr = Annotated[str, StringConstraints(max_length=1024), AfterValidator(require_http_url)]


class InputModel(BaseModel):
    """Basisklasse für alle Request-Bodys.

    - extra="forbid": unbekannte Felder (z. B. "id", "created_by_id", "role")
      führen zu 422 statt still ignoriert zu werden -> Schutz vor Mass Assignment
      (OWASP API3 Broken Object Property Level Authorization)
    - kein Text-Feld darf NUL-Zeichen enthalten
    """

    model_config = ConfigDict(extra="forbid")

    @field_validator("*", mode="after")
    @classmethod
    def _no_nul_bytes(cls, value):
        return reject_nul(value) if isinstance(value, str) else value


# ===========================================================================
# 2. Security-Header + sichere Fehlerbehandlung
# ===========================================================================
API_HEADERS = {
    "X-Content-Type-Options": "nosniff",  # Browser darf JSON nicht als HTML "erraten"
    "X-Frame-Options": "DENY",  # kein Einbetten in fremde Seiten (Clickjacking)
    # form-action/frame-ancestors erben nicht von default-src und müssen extra gesetzt werden
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",  # persönliche Daten nicht in Browser-/Proxy-Caches
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=()",
}

# Swagger UI lädt Skripte + CSS von cdn.jsdelivr.net und nutzt Inline-Skripte.
# Eine strenge CSP würde /docs kaputt machen; deshalb nur Schutz vor Einbetten & Formular-Umleitung.
# In Produktion /docs ganz abschalten: DOCS_ENABLED=false
DOCS_HEADERS = {
    **API_HEADERS,
    "Content-Security-Policy": "frame-ancestors 'none'; form-action 'none'; base-uri 'self'",
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Setzt Security-Header auf JEDE Antwort (auch 4xx/5xx) und
    fängt unerwartete Fehler ab, damit nie interne Details zum Client gelangen."""

    async def dispatch(self, request: Request, call_next):
        try:
            response = await call_next(request)
        except Exception:  # noqa: BLE001 – absichtlich: alles Unerwartete abfangen
            # Details (Stacktrace, SQL, Parameter) nur ins Server-Log, nie zum Client
            logger.exception("[security] Unerwarteter Fehler bei %s %s", request.method, request.url.path)
            response = JSONResponse(status_code=500, content={"detail": "Interner Serverfehler"})

        headers = DOCS_HEADERS if request.url.path.startswith(DOCS_PATHS) else API_HEADERS
        for name, value in headers.items():
            response.headers.setdefault(name, value)
        if request.url.scheme == "https":  # nur sinnvoll, wenn die API per TLS erreichbar ist
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

        # Security-relevante Ereignisse protokollieren (Monitoring / Nachvollziehbarkeit).
        # 429 protokolliert der Rate Limiter selbst (nur einmal pro Minute und Client).
        if response.status_code in (401, 403):
            client = request.client.host if request.client else "?"
            logger.warning("[security] %s %s %s von %s", response.status_code, request.method,
                           request.url.path, client)
        return response


def install_exception_handlers(app: FastAPI) -> None:
    """Fehlerantworten ohne interne Details und ohne Echo der Eingabe."""

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        # FastAPI schickt standardmäßig die komplette Eingabe zurück ("input", "ctx").
        # Das reflektiert Angreifer-Payloads und bläht Antworten auf -> nur Ort + Meldung.
        errors = [
            {"type": e.get("type"), "loc": list(e.get("loc", ())), "msg": e.get("msg")}
            for e in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": errors})

    @app.exception_handler(DataError)
    async def _data_error(request: Request, exc: DataError):
        # z. B. Zahl außerhalb des Wertebereichs der Spalte – Eingabe ungültig, kein Serverfehler
        logger.warning("[security] DB lehnt Eingabe ab bei %s %s: %s", request.method,
                       request.url.path, exc.orig)
        return JSONResponse(status_code=422, content={"detail": "Ungültige Eingabe"})

    @app.exception_handler(IntegrityError)
    async def _integrity_error(request: Request, exc: IntegrityError):
        # z. B. zwei gleichzeitige Requests verletzen einen Unique-Constraint
        logger.warning("[security] Integritätsfehler bei %s %s: %s", request.method,
                       request.url.path, exc.orig)
        return JSONResponse(status_code=409, content={"detail": "Konflikt mit bestehenden Daten"})


# ===========================================================================
# 3. Rate Limiting
# ===========================================================================
class RateLimitMiddleware(BaseHTTPMiddleware):
    """Max. `limit_per_minute` Requests pro Client-IP und Minute, danach 429.

    Bewusst einfach gehalten (Fixed Window, im Speicher dieses einen Prozesses):
    - mehrere uvicorn-Worker/Server zählen getrennt -> in Produktion Rate Limiting
      im API-Gateway / Reverse Proxy oder mit Redis lösen
    - hinter einem Proxy ist request.client die Proxy-IP (uvicorn --proxy-headers)
    - im Dev-Betrieb kommen alle Browser-Requests über den Vite-Proxy von 127.0.0.1
    - für DAST-Scans (ZAP) wird das Limit mit RATE_LIMIT_PER_MINUTE=0 abgeschaltet,
      sonst bekäme der Scanner fast nur 429-Antworten
    """

    WINDOW_SECONDS = 60.0

    def __init__(self, app, limit_per_minute: int):
        super().__init__(app)
        self.limit = limit_per_minute
        self._windows: dict[str, tuple[float, int]] = {}  # Client-IP -> (Fensterstart, Anzahl)

    async def dispatch(self, request: Request, call_next):
        if self.limit <= 0:
            return await call_next(request)

        now = time.monotonic()
        client = request.client.host if request.client else "unknown"
        start, count = self._windows.get(client, (now, 0))
        if now - start >= self.WINDOW_SECONDS:  # neues Minutenfenster
            start, count = now, 0
        count += 1
        self._windows[client] = (start, count)

        if len(self._windows) > 10_000:  # Speicher begrenzen: abgelaufene Fenster entfernen
            self._windows = {ip: w for ip, w in self._windows.items() if now - w[0] < self.WINDOW_SECONDS}

        if count > self.limit:
            if count == self.limit + 1:  # nur die erste Ablehnung loggen, sonst flutet ein Angriff das Log
                logger.warning("[security] Rate Limit (%s/min) überschritten von %s", self.limit, client)
            retry_after = max(1, int(self.WINDOW_SECONDS - (now - start)) + 1)
            return JSONResponse(
                status_code=429,
                content={"detail": "Zu viele Anfragen – bitte kurz warten."},
                headers={"Retry-After": str(retry_after)},
            )
        return await call_next(request)


# ===========================================================================
# 4. Alles zusammen einbinden
# ===========================================================================
def install_security(app: FastAPI, rate_limit_per_minute: int) -> None:
    install_exception_handlers(app)
    # Reihenfolge: zuletzt hinzugefügt = äußerste Schicht. Die Header-Middleware
    # liegt außen, damit auch 429-Antworten des Rate Limiters Security-Header bekommen.
    app.add_middleware(RateLimitMiddleware, limit_per_minute=rate_limit_per_minute)
    app.add_middleware(SecurityHeadersMiddleware)