from datetime import datetime
from typing import Optional
from sqlalchemy import Index
from sqlalchemy.orm import Mapped, mapped_column
from database import Base


class SpotifySession(Base):
    """One signed-in visitor's Spotify tokens, held server-side so the browser
    only ever carries a random session id (the cookie) and never a token.

    A new table, so lifespan()'s create_all() makes it on first start; the
    _ensure_* guards in main.py exist only for *columns* added to old tables
    (played_tracks, and spotify_sessions.scope).
    No expiry sweep. A re-sign-in replaces the browser's previous row (see
    spotify_callback), so rows only outlive their use when a visitor clears
    cookies; with at most 5 people able to sign in (Spotify Development Mode
    cap), that stays a handful of rows.
    """
    __tablename__ = "spotify_sessions"

    # secrets.token_urlsafe(32), not an autoincrement: a guessable id would let
    # anyone walk other visitors' sessions by counting.
    id:            Mapped[str]      = mapped_column(primary_key=True)
    access_token:  Mapped[str]
    refresh_token: Mapped[str]
    # Naive UTC, like played_tracks.started_at: asyncpg rejects a tz-aware
    # datetime for a plain TIMESTAMP column (see tests/conftest.py).
    expires_at:    Mapped[datetime]
    created_at:    Mapped[datetime]
    # Space-separated scopes Spotify granted. NULL for rows from before KAN-13,
    # which spotify.has_required_scopes treats as stale (needs re-consent).
    scope:         Mapped[Optional[str]] = mapped_column(default=None)


class PlayedTrack(Base):
    __tablename__ = "played_tracks"

    id:              Mapped[int]           = mapped_column(primary_key=True)
    title:           Mapped[str]
    artist:          Mapped[str]
    album:           Mapped[Optional[str]]
    station:         Mapped[Optional[str]] = mapped_column(default=None)
    started_at:      Mapped[datetime]
    spotify_url:     Mapped[Optional[str]]
    apple_music_url: Mapped[Optional[str]]
    deezer_url:      Mapped[Optional[str]]

    # Both indexes serve reads that were full table scans before.
    #
    # started_at: /api/track-history is ORDER BY started_at DESC LIMIT 50, which
    # without an index sorts the whole table to return 50 rows. Declared
    # ascending on purpose — a btree can be walked in either direction, so
    # Postgres and SQLite both satisfy a DESC ORDER BY from it with a backward
    # scan. A DESC index would only earn its keep for a mixed-direction
    # multi-column sort, which nothing here does.
    #
    # (artist, title): the "heard this before" lookup counts plays of one exact
    # track. Column order matters — this index also serves a query filtering on
    # artist alone (leftmost prefix), but not one filtering on title alone.
    __table_args__ = (
        Index("ix_played_tracks_started_at", "started_at"),
        Index("ix_played_tracks_artist_title", "artist", "title"),
    )
