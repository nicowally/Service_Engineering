import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import RedirectResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import (
    CollectionEntry,
    Comment,
    MusicItem,
    MusicItemTrack,
    MusicItemType,
    Rating,
    Reaction,
    User,
    UserRole,
)
from app.security import HttpUrlStr, InputModel, install_security, logger, reject_nul

app = FastAPI(
    title="Music Collection Manager API",
    version="1.1.0",
    description=(
        "Backend für die Verwaltung einer persönlichen Musiksammlung "
        "(KV Service Engineering, Übung 1–3).\n\n"
        "Testuser: `admin` (Rolle admin), `anna`, `ben` (Rolle user).\n\n"
        "**Hinweis:** Der Header `X-Username` simuliert nur einen Login und ist "
        "keine Authentifizierung (siehe `security/README.md`)."
    ),
    # Übung 3 (OWASP API9): API-Doku in Produktion abschaltbar (DOCS_ENABLED=false)
    docs_url="/docs" if settings.docs_enabled else None,
    redoc_url="/redoc" if settings.docs_enabled else None,
    openapi_url="/openapi.json" if settings.docs_enabled else None,
)

# Übung 3: Security-Header, Rate Limiting und sichere Fehlerantworten (siehe app/security.py)
install_security(app, rate_limit_per_minute=settings.rate_limit_per_minute)

DB = Annotated[Session, Depends(get_db)] #mit Annotated rein nur Anmerkung. Python liest das nicht
#aber fastapi schon, mit Depend(get_db) wird methode aufgerufen

# Übung 3 (OWASP API4): Obergrenzen, damit niemand beliebig große Daten schicken kann
MAX_DURATION_SECONDS = 86_400  # 24 Stunden – vorher lösten riesige Zahlen einen 500er in der DB aus
MAX_DESCRIPTION_LENGTH = 5_000
MAX_TRACKS_PER_ITEM = 500


# ===========================================================================
# 1. DTOs // beschreibt wie die Daten aussehen müssen, was in den hilfsfunktionen übergeben werden muss
#    Übung 3: Request-Bodys erben von InputModel -> keine unbekannten Felder, keine NUL-Zeichen
# ===========================================================================
class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class UserRead(ORM):
    id: uuid.UUID
    username: str
    role: UserRole


class TrackCreate(InputModel):
    """Einzelnen Song anlegen."""

    title: str = Field(min_length=1, max_length=255)
    artist: str | None = Field(default=None, max_length=255)
    album_name: str | None = Field(default=None, max_length=255)
    genre: str | None = Field(default=None, max_length=100)
    release_year: int | None = Field(default=None, ge=1000, le=9999)
    duration_seconds: int | None = Field(default=None, ge=0, le=MAX_DURATION_SECONDS)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_LENGTH)
    external_url: HttpUrlStr | None = Field(
        default=None, description="Referenz auf den eigentlichen Track, z. B. Spotify-Link (nur http/https)"
    )

    model_config = ConfigDict(json_schema_extra={"examples": [{
        "title": "Bohemian Rhapsody", "artist": "Queen", "album_name": "A Night at the Opera",
        "genre": "Rock", "release_year": 1975, "duration_seconds": 354,
        "external_url": "https://open.spotify.com/track/...",
    }]})


class AlbumCreate(InputModel):
    """Album (oder Playlist) anlegen – die Tracks müssen schon einzeln im Katalog stehen."""

    type: Literal["album", "playlist"] = "album"
    title: str = Field(min_length=1, max_length=255)
    artist: str | None = Field(default=None, max_length=255)
    genre: str | None = Field(default=None, max_length=100)
    release_year: int | None = Field(default=None, ge=1000, le=9999)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_LENGTH)
    external_url: HttpUrlStr | None = None
    track_ids: list[uuid.UUID] = Field(
        min_length=1, max_length=MAX_TRACKS_PER_ITEM,
        description="IDs der enthaltenen Tracks in Reihenfolge (siehe GET /music-items?type=track)"
    )

    model_config = ConfigDict(json_schema_extra={"examples": [{
        "type": "album", "title": "A Night at the Opera", "artist": "Queen",
        "genre": "Rock", "release_year": 1975,
        "track_ids": ["<ID von Track 1>", "<ID von Track 2>"],
    }]})


class MusicItemUpdate(InputModel):
    """Alle Felder optional – nur mitgeschickte Felder werden geändert."""

    # unbekannte Felder (z. B. "tracks" statt "track_ids") -> 422 statt stillem Ignorieren
    # (seit Übung 3 für alle Request-Bodys über InputModel geregelt)

    title: str | None = Field(default=None, min_length=1, max_length=255)
    artist: str | None = Field(default=None, max_length=255)
    album_name: str | None = Field(default=None, max_length=255)
    genre: str | None = Field(default=None, max_length=100)
    release_year: int | None = Field(default=None, ge=1000, le=9999)
    duration_seconds: int | None = Field(default=None, ge=0, le=MAX_DURATION_SECONDS)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_LENGTH)
    external_url: HttpUrlStr | None = None
    track_ids: list[uuid.UUID] | None = Field(
        default=None, max_length=MAX_TRACKS_PER_ITEM,
        description="Nur bei Album/Playlist: ersetzt die komplette Trackliste"
    )


class TrackAdd(InputModel):
    """Einen bestehenden Track an ein Album / eine Playlist anhängen."""

    track_id: uuid.UUID


class MusicItemRead(ORM):
    id: uuid.UUID
    type: MusicItemType
    title: str
    artist: str | None
    album_name: str | None
    genre: str | None
    release_year: int | None
    duration_seconds: int | None
    description: str | None
    external_url: str | None


class MusicItemDetail(MusicItemRead):
    tracks: list[MusicItemRead] = Field(description="Bei Album/Playlist: enthaltene Tracks")


class CollectionAdd(InputModel):
    """Item über die ID oder über den Titel angeben."""

    music_item_id: uuid.UUID | None = None
    title: str | None = Field(default=None, max_length=255, examples=["Bohemian Rhapsody"])

    model_config = ConfigDict(json_schema_extra={"examples": [{"title": "Bohemian Rhapsody"}]})

    @model_validator(mode="after")
    def _id_or_title(self):
        if self.music_item_id is None and not self.title:  # beide felder können leer sein, weil man über title und id suchen kann - dann fehlermeldung
            raise ValueError("Entweder 'music_item_id' oder 'title' angeben")
        return self


class CollectionMark(InputModel):
    """Markierung ändern – nur mitgeschickte Felder werden geändert."""

    reaction: Reaction | None = Field(
        default=None, description="'like', 'dislike' oder null (= Reaktion entfernen)"
    )
    is_favourite: bool | None = None

    @model_validator(mode="after")
    def _favourite_not_null(self):
        if "is_favourite" in self.model_fields_set and self.is_favourite is None:
            raise ValueError("is_favourite must be true or false")
        return self

    model_config = ConfigDict(json_schema_extra={"examples": [
        {"reaction": "like", "is_favourite": True}]})  # beispielvorlage für swagger, wie es ausgegeben werden sollte


class CollectionEntryRead(ORM):
    music_item: MusicItemRead
    reaction: Reaction | None
    is_favourite: bool
    added_at: datetime


class UserCollection(BaseModel):
    user_id: uuid.UUID
    username: str
    items: list[CollectionEntryRead]


class CommentCreate(InputModel):
    """Nur der Kommentartext – der User kommt als eigener Parameter (user_id)."""

    text: str = Field(min_length=1, max_length=2000, examples=["Absoluter Klassiker!"])


class CommentRead(BaseModel):
    id: uuid.UUID
    username: str
    text: str
    created_at: datetime


class RatingSet(InputModel):
    """Nur die Sterne – der User kommt als eigener Parameter (user_id)."""

    stars: int = Field(ge=1, le=5, examples=[5])


class RatingSummary(BaseModel):
    music_item_id: uuid.UUID
    average: float | None = Field(description="Durchschnitt, null wenn noch keine Bewertung")
    count: int
    ratings: dict[str, int] = Field(description="Username -> Sterne")


# ===========================================================================
# 2. Hilfsfunktionen - mehrere Aufrufe und nur über code aufrufbar
# ===========================================================================
def get_user(db: Session, username: str) -> User:
    user = db.scalar(select(User).where(
        User.username == username))  # überprüft tabelle User, ob deren username gleich ist mis username
    if user is None:
        raise HTTPException(404, f"User '{username}' nicht gefunden")
    return user


def get_user_by_id(db: Session, user_id: uuid.UUID) -> User:
    user = db.get(User, user_id)  # sucht direkt über den Primärschlüssel
    if user is None:
        raise HTTPException(404, f"User {user_id} nicht gefunden")
    return user


def get_item(db: Session, item_id: uuid.UUID) -> MusicItem:
    item = db.get(MusicItem, item_id)  # holt item aus tabelle MusicItem
    if item is None:
        raise HTTPException(404, "Music Item nicht gefunden")
    return item


def find_item_by_title(db: Session, title: str) -> MusicItem:
    items = db.scalars(select(MusicItem).where(func.lower(
        MusicItem.title) == title.lower())).all()  # funclower - Groß- und Kleinschreibung egal - Und scalars. all() weil hier liste von mehreren einträgen zurückkommen kann
    if not items:
        raise HTTPException(404, f"Kein Music Item mit dem Titel '{title}' gefunden")
    if len(items) > 1:
        raise HTTPException(
            409,
            {
                "message": f"Mehrere Items heißen '{title}' – bitte 'music_item_id' angeben",
                "candidates": [
                    {"music_item_id": str(i.id), "type": i.type.value, "artist": i.artist} for i in items
                ],
            },
        )
    return items[0]


def get_caller(  # wird benötigt für feststellung von Admin oder User
        db: DB,
        x_username: Annotated[str, Header(
            max_length=50, description="Username des Aufrufers (ersetzt den Login – KEINE echte Authentifizierung)"
        )],
) -> User:
    """Dependency: wer schickt die Anfrage? (Header X-Username)

    ACHTUNG (Übung 3): Der Header kann von jedem Client frei gesetzt werden.
    Wer 'X-Username: admin' schickt, ist Admin -> OWASP API2 Broken Authentication.
    Echte Lösung: Login mit Passwort/Token (z. B. OAuth2/OIDC mit Keycloak, JWT prüfen).
    """
    user = db.scalar(select(User).where(User.username == x_username))
    if user is None:
        # Übung 3: Eingabe nicht in die Fehlermeldung zurückspiegeln
        raise HTTPException(401, "Unbekannter Aufrufer")
    return user


Caller = Annotated[User, Depends(get_caller)]


def require_admin(caller: Caller) -> User:
    """Dependency für Admin-Endpoints: Aufrufer muss die Rolle admin haben."""
    if caller.role != UserRole.admin:
        raise HTTPException(403, "Nur Admins dürfen den Katalog ändern")
    return caller


Admin = Annotated[User, Depends(require_admin)]


def require_owner_or_admin(caller: User, user_id: uuid.UUID) -> None:
    """User dürfen nur ihre eigene Sammlung ändern, Admins jede."""
    if caller.role != UserRole.admin and caller.id != user_id:
        raise HTTPException(403, "Du darfst nur deine eigene Sammlung ändern")


def set_tracks(db: Session, item: MusicItem, track_ids: list[uuid.UUID]) -> None:
    """Trackliste eines Albums / einer Playlist setzen (ersetzt die komplette Liste)."""
    if track_ids and item.type == MusicItemType.track:
        raise HTTPException(422, "'track_ids' gibt es nur bei Album und Playlist")
    if len(set(track_ids)) != len(track_ids):
        raise HTTPException(422, "Ein Track darf nur einmal vorkommen")
    links = []
    for position, track_id in enumerate(track_ids, start=1):
        track = db.get(MusicItem, track_id)
        if track is None:
            raise HTTPException(404, f"Track {track_id} existiert nicht – bitte zuerst einzeln anlegen")
        if track.type != MusicItemType.track:
            raise HTTPException(422, f"'{track.title}' ist kein einzelner Track")
        links.append(MusicItemTrack(track=track, position=position))

    # Alte Zuordnungen zuerst wirklich löschen, sonst kollidieren die neuen
    # Positionen mit dem Unique-Constraint (container_id, position).
    item.track_links.clear()
    db.flush()
    item.track_links = links


def get_entry(db: Session, user: User, item_id: uuid.UUID) -> CollectionEntry:
    entry = db.scalar(
        select(CollectionEntry).where(
            CollectionEntry.user_id == user.id, CollectionEntry.music_item_id == item_id
        )
    )
    if entry is None:
        raise HTTPException(404, f"Item ist nicht in der Sammlung von {user.username}")
    return entry


# ===========================================================================
# 3a. Katalog – lesen: alle, ändern: nur Admin
# ===========================================================================
@app.get("/music-items", response_model=list[MusicItemRead], tags=["Katalog"],
         summary="Alle Music Items (optional suchen / filtern)")
def list_music_items(
        db: DB,
        # Übung 3: Suchbegriff begrenzt, NUL-Zeichen führen zu 422 statt 500
        search: Annotated[str | None, Query(max_length=100), AfterValidator(reject_nul)] = None,
        type: MusicItemType | None = None,
        # Übung 3 (OWASP API4): nie unbegrenzt viele Einträge auf einmal ausliefern
        limit: Annotated[int, Query(ge=1, le=500, description="Max. Anzahl Einträge")] = 200,
        offset: Annotated[int, Query(ge=0, le=100_000, description="Einträge überspringen")] = 0,
):
    stmt = select(MusicItem).order_by(MusicItem.type, MusicItem.title, MusicItem.id)
    if search:
        stmt = stmt.where(or_(MusicItem.title.ilike(f"%{search}%"), MusicItem.artist.ilike(f"%{search}%")))
    if type:
        stmt = stmt.where(MusicItem.type == type)
    return db.scalars(stmt.limit(limit).offset(offset)).all()


@app.get("/music-items/{item_id}", response_model=MusicItemDetail, tags=["Katalog"],
         summary="Ein Music Item (bei Album/Playlist inkl. Tracks)")
def get_music_item(item_id: uuid.UUID, db: DB):
    return get_item(db, item_id)


@app.post("/music-items/tracks", response_model=MusicItemDetail, status_code=201, tags=["Katalog"],
          summary="Einzelnen Song anlegen (Admin)")
def create_track(body: TrackCreate, db: DB, admin: Admin):
    item = MusicItem(type=MusicItemType.track, **body.model_dump(), created_by=admin)
    db.add(item)
    db.commit()
    return item


@app.post("/music-items/albums", response_model=MusicItemDetail, status_code=201, tags=["Katalog"],
          summary="Album oder Playlist anlegen (Admin)",
          description="Die Songs werden über ihre IDs referenziert und müssen vorher einzeln "
                      "über POST /music-items/tracks angelegt worden sein.")
def create_album(body: AlbumCreate, db: DB, admin: Admin):
    item = MusicItem(
        type=MusicItemType(body.type), created_by=admin,
        **body.model_dump(exclude={"type", "track_ids"}),
    )
    set_tracks(db, item, body.track_ids)
    db.add(item)
    db.commit()
    return item


@app.patch("/music-items/{item_id}", response_model=MusicItemDetail, tags=["Katalog"],
           summary="Music Item ändern (Admin)",
           description="Nur mitgeschickte Felder werden geändert. 'track_ids' ersetzt die komplette "
                       "Trackliste – zum Anhängen eines einzelnen Songs POST /music-items/{item_id}/tracks verwenden.")
def update_music_item(item_id: uuid.UUID, body: MusicItemUpdate, db: DB, admin: Admin):
    item = get_item(db, item_id)
    changes = body.model_dump(exclude_unset=True)
    if "title" in changes and changes["title"] is None:
        raise HTTPException(422, "'title' darf nicht leer sein")
    if "track_ids" in changes:
        set_tracks(db, item, changes.pop("track_ids") or [])
    for field, value in changes.items():
        setattr(item, field, value)
    db.commit()
    db.refresh(item)
    return item


@app.post("/music-items/{item_id}/tracks", response_model=MusicItemDetail, tags=["Katalog"],
          summary="Einen Track an Album/Playlist anhängen (Admin)")
def add_track_to_item(item_id: uuid.UUID, body: TrackAdd, db: DB, admin: Admin):
    item = get_item(db, item_id)
    if item.type == MusicItemType.track:
        raise HTTPException(422, "Tracks kann man nur zu Album oder Playlist hinzufügen")
    if len(item.track_links) >= MAX_TRACKS_PER_ITEM:  # Übung 3: Obergrenze wie bei track_ids
        raise HTTPException(422, f"Maximal {MAX_TRACKS_PER_ITEM} Tracks pro Album/Playlist")

    track = get_item(db, body.track_id)
    if track.type != MusicItemType.track:
        raise HTTPException(422, f"'{track.title}' ist kein einzelner Track")
    if any(link.track_id == track.id for link in item.track_links):
        raise HTTPException(409, f"'{track.title}' ist schon in '{item.title}'")

    # nächste freie Position = höchste bisherige + 1 (bei leerer Liste: 1)
    next_position = max((link.position for link in item.track_links), default=0) + 1
    item.track_links.append(MusicItemTrack(track=track, position=next_position))
    db.commit()
    return item


@app.delete("/music-items/{item_id}", status_code=204, tags=["Katalog"],
            summary="Music Item löschen (Admin) – auch aus allen Sammlungen")
def delete_music_item(item_id: uuid.UUID, db: DB, admin: Admin):
    db.delete(get_item(db, item_id))
    db.commit()
    return Response(status_code=204)


@app.get("/collections", response_model=list[UserCollection], tags=["Übersicht"],
         summary="Sammlungen aller User")
def get_all_collections(db: DB, admin: Admin):
    users = db.scalars(select(User).order_by(User.username)).all()
    return [UserCollection(user_id=u.id, username=u.username, items=u.collection) for u in users]


# ===========================================================================
# 3b. User
# ===========================================================================
@app.get("/users", response_model=list[UserRead], tags=["User"],
         summary="Alle User (mit ID)")
def list_users(db: DB):
    return db.scalars(select(User).order_by(User.username)).all()


# ===========================================================================
# 3c. Persönliche Sammlung – User
# ===========================================================================
@app.get("/users/{user_id}/collection", response_model=list[CollectionEntryRead],
         tags=["Sammlung"], summary="Sammlung eines Users")
def get_collection(user_id: uuid.UUID, db: DB, only_favourites: bool = False):
    user = get_user_by_id(db, user_id)
    stmt = select(CollectionEntry).where(CollectionEntry.user_id == user.id)
    if only_favourites:
        stmt = stmt.where(CollectionEntry.is_favourite)
    return db.scalars(stmt.order_by(CollectionEntry.added_at.desc())).all()


@app.post("/users/{user_id}/collection", response_model=CollectionEntryRead, status_code=201,
          tags=["Sammlung"], summary="Item zur Sammlung hinzufügen (per ID oder Titel)",
          description="Nur Items, die schon im Katalog sind. Erlaubt: der User selbst oder ein Admin.")
def add_to_collection(user_id: uuid.UUID, body: CollectionAdd, db: DB, caller: Caller):
    require_owner_or_admin(caller, user_id)
    user = get_user_by_id(db, user_id)
    item = get_item(db, body.music_item_id) if body.music_item_id else find_item_by_title(db, body.title)
    if db.scalar(select(CollectionEntry.id).where(
            CollectionEntry.user_id == user.id, CollectionEntry.music_item_id == item.id
    )):
        raise HTTPException(409, f"'{item.title}' ist schon in der Sammlung von {user.username}")
    entry = CollectionEntry(user=user, music_item=item)
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return entry


@app.patch("/users/{user_id}/collection/{item_id}", response_model=CollectionEntryRead,
           tags=["Sammlung"], summary="Als like / dislike / favourite markieren",
           description="Erlaubt: der User selbst oder ein Admin.")
def mark_collection_item(user_id: uuid.UUID, item_id: uuid.UUID, body: CollectionMark, db: DB, caller: Caller):
    require_owner_or_admin(caller, user_id)  # überprüft ob es eigene sammlung ist bzw admin
    entry = get_entry(db, get_user_by_id(db, user_id), item_id)
    for field, value in body.model_dump(
            exclude_unset=True).items():  # schleife weil collectionmark aus zwei feldern besteht
        setattr(entry, field, value)
    db.commit()
    return entry


@app.delete("/users/{user_id}/collection/{item_id}", status_code=204,
            tags=["Sammlung"], summary="Item aus der Sammlung entfernen",
            description="Erlaubt: der User selbst oder ein Admin (aus jeder Sammlung).")
def remove_from_collection(user_id: uuid.UUID, item_id: uuid.UUID, db: DB, caller: Caller):
    require_owner_or_admin(caller, user_id)
    db.delete(get_entry(db, get_user_by_id(db, user_id), item_id))
    db.commit()
    return Response(status_code=204)


# ===========================================================================
# 3d. Kommentare und 5-Sterne-Bewertungen
# ===========================================================================
@app.get("/music-items/{item_id}/comments", response_model=list[CommentRead],
         tags=["Kommentare & Bewertungen"], summary="Kommentare zu einem Item")
def list_comments(item_id: uuid.UUID, db: DB):
    return [
        CommentRead(id=c.id, username=c.user.username, text=c.text, created_at=c.created_at)
        for c in get_item(db, item_id).comments
    ]


@app.post("/music-items/{item_id}/comments", response_model=CommentRead, status_code=201,
          tags=["Kommentare & Bewertungen"], summary="Kommentar schreiben")
def add_comment(
        item_id: uuid.UUID,
        body: CommentCreate,
        db: DB,
        # ACHTUNG (Übung 3): user_id kommt ungeprüft vom Client -> jeder kann im Namen
        # jedes Users kommentieren (OWASP API1 BOLA). Lösung: User aus geprüftem Token ableiten.
        user_id: Annotated[uuid.UUID, Query(description="ID des Users, der kommentiert (siehe GET /users)")],
):
    item, user = get_item(db, item_id), get_user_by_id(db, user_id)
    comment = Comment(user=user, music_item=item, text=body.text)
    db.add(comment)
    db.commit()
    db.refresh(comment)
    return CommentRead(id=comment.id, username=user.username, text=comment.text, created_at=comment.created_at)


@app.get("/music-items/{item_id}/rating", response_model=RatingSummary,
         tags=["Kommentare & Bewertungen"], summary="Bewertungen eines Items (Durchschnitt)")
def get_rating(item_id: uuid.UUID, db: DB):
    item = get_item(db, item_id)
    stars = {r.user.username: r.stars for r in item.ratings}
    average = round(sum(stars.values()) / len(stars), 2) if stars else None
    return RatingSummary(music_item_id=item.id, average=average, count=len(stars), ratings=stars)


@app.put("/music-items/{item_id}/rating", response_model=RatingSummary,
         tags=["Kommentare & Bewertungen"], summary="1–5 Sterne vergeben (überschreibt eigene Bewertung)")
def set_rating(
        item_id: uuid.UUID,
        body: RatingSet,
        db: DB,
        # ACHTUNG (Übung 3): wie bei Kommentaren – Bewertungen im Namen anderer möglich (API1/API6)
        user_id: Annotated[uuid.UUID, Query(description="ID des Users, der bewertet (siehe GET /users)")],
):
    item, user = get_item(db, item_id), get_user_by_id(db, user_id)
    rating = db.scalar(select(Rating).where(Rating.user_id == user.id, Rating.music_item_id == item.id))
    if rating:
        rating.stars = body.stars
    else:
        db.add(Rating(user=user, music_item=item, stars=body.stars))
    db.commit()
    db.expire(item, ["ratings"])
    return get_rating(item_id, db)


# ===========================================================================
# Technisch
# ===========================================================================
@app.get("/", include_in_schema=False)
def root():
    """Startseite leitet direkt auf Swagger weiter (wenn die Doku aktiviert ist)."""
    if settings.docs_enabled:
        return RedirectResponse(url="/docs")
    return {"service": "Music Collection Manager API"}


@app.get("/health/db", tags=["Health"], summary="Datenbankverbindung prüfen")
def health_db(db: DB) -> dict:
    try:
        users = db.scalar(select(func.count()).select_from(User))
        items = db.scalar(select(func.count()).select_from(MusicItem))
    except Exception as exc:  # noqa: BLE001
        # Übung 3 (OWASP API8): Details (Host, User, DB-Version) nur ins Log, nicht an den Client
        logger.error("[security] Health-Check: Datenbank nicht erreichbar: %s", exc)
        raise HTTPException(503, "Datenbank nicht erreichbar") from exc
    # Übung 3: keine DB-Versionsangabe mehr ("PostgreSQL 17.x ...") – hilft nur Angreifern
    return {"status": "ok", "users": users, "music_items": items}