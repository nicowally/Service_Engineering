from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Liest die Konfiguration aus Umgebungsvariablen bzw. der .env-Datei."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    database_url: str
    sql_echo: bool = False

    # --- Sicherheit (Übung 3) -------------------------------------------------
    # Max. Requests pro Client-IP und Minute (OWASP API4). 0 = aus, z. B. für ZAP-Scans.
    rate_limit_per_minute: int = Field(default=120, ge=0)
    # Swagger UI (/docs), ReDoc (/redoc) und /openapi.json ausliefern?
    # In der Entwicklung praktisch, in Produktion abschalten (OWASP API9).
    docs_enabled: bool = True


settings = Settings()
"fertiges objekt, welches den Inhalt von Settings() für andere Files speichert und abgerufen wird"