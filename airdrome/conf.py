from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, PostgresDsn, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    db_dsn: PostgresDsn
    db_echo: bool = False

    library_dir: Path = Field(
        description="Airdrome-organized library path. Must be empty for a fresh install."
    )

    # The owner's decisions live in the DB, which is disposable; this overrides where their durable
    # mirror is kept. Unset means under the library — see `decisions_file`. `DUPLICATES_FILEPATH`, the
    # name from when the file held only dedup decisions, is still accepted.
    decisions_filepath: Path | None = Field(
        default=None, validation_alias=AliasChoices("decisions_filepath", "duplicates_filepath")
    )

    # Music folders the MCP `search` tool walks (JSON list in .env); unset means the library only.
    search_dirs: list[Path] = Field(default_factory=list)

    # navidrome
    navidrome_db_dsn: str | None = None
    navidrome_user: str | None = None
    navidrome_port: int = 4533
    # How playlists reach the player (#91): `sqlite` writes its database (Navidrome stopped), `subsonic`
    # talks to the running player through its API at NAVIDROME_URL as NAVIDROME_USER. The password is a
    # secret — never print or log it. The music root is where the player sees airdrome's `Library/`.
    navidrome_playlists: Literal["sqlite", "subsonic"] = "sqlite"
    navidrome_url: str | None = None
    navidrome_password: SecretStr | None = None
    navidrome_music_root: str = "/music"

    # How often `airdrome mcp` rebuilds the playlist mirrors in the player, in hours; unset means never on its
    # own (`sync` and the AI tools still run them). Needs NAVIDROME_PLAYLISTS=subsonic.
    mirror_period_hours: float | None = Field(default=None, gt=0)

    # ListenBrainz account the live play pull reads (`sync listenbrainz`); the token is the user token from
    # the ListenBrainz settings page — never print or log it. Both unset disables the pull.
    listenbrainz_user: str | None = None
    listenbrainz_user_token: SecretStr | None = None

    # AcoustID application key for fingerprint lookups; unset disables the lookup rung.
    acoustid_client_key: SecretStr | None = None

    # MCP server: the token is the secret path segment (`/mcp/<token>`) — never print or log it.
    airdrome_mcp_token: SecretStr | None = None
    airdrome_mcp_port: int = 8765

    # Where MusicBrainz answers are kept (the gaps, #56); unset means under the library (`musicbrainz_cache`).
    musicbrainz_cache_dir: Path | None = None

    # The tagging workspace (#66): the Picard executable `tag stage` sends `-e LOAD` to.
    picard_bin: str = "picard"

    @property
    def tagging_dir(self) -> Path:
        """The tagging workspaces, one folder per artist; under `.airdrome/`, which Navidrome never mounts."""
        return self.library_dir / ".airdrome" / "tagging"

    @property
    def musicbrainz_cache(self) -> Path:
        """The MusicBrainz answer cache: beside the decisions mirror, so it travels with its library."""
        return self.musicbrainz_cache_dir or self.library_dir / ".airdrome" / "musicbrainz"

    @property
    def search_roots(self) -> list[Path]:
        """Where `search` looks on disk: the configured music folders plus the library."""
        return [*self.search_dirs, self.library_dir]

    @property
    def decisions_file(self) -> Path:
        """Where the decisions mirror is written — under the library unless overridden.

        Colocating it with the library it describes makes it per-library by
        construction (two libraries cannot clobber each other's canons), and makes
        it travel and back up with that library instead of with the checkout.
        Reading also falls back to the old `duplicates.json` beside it (`mirror.readable_mirror`).
        """
        return self.decisions_filepath or self.library_dir / ".airdrome" / "decisions.json"


settings = Settings()
