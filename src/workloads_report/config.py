"""Settings from the environment (the CAI Application's env vars)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    """A setting is invalid."""


@dataclass(frozen=True)
class Settings:
    port: int = 8100
    # CAI API. Without CAI_API_KEY the app still starts, and the page says the key is missing.
    cai_base_url: str = ""
    cai_api_key: str = ""  # a dedicated MLAdmin API v2 key (CAI_API_KEY), never the injected CDSW_APIV2_KEY
    cai_ca_bundle: str = ""
    # an MLAdmin's legacy API v1 key (CAI_API_V1_KEY), optional: with it, project languages come from
    # every workload's runtime (sessions included) via /api/v1/projects/<owner>/<slug>/dashboards
    cai_api_v1_key: str = ""
    # SQLite file caching CAI API answers across restarts (WR_CACHE_DB); default .cache/ in the working directory
    cache_db: str = ".cache/cai_cache.sqlite3"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ) if env is None else env
        try:
            port = int(env.get("CDSW_APP_PORT") or env.get("WR_PORT") or 8100)
        except ValueError as e:
            raise ConfigError(f"invalid port: {e}") from e
        return cls(
            port=port,
            cai_base_url=_cai_base_url(env),
            cai_api_key=(env.get("CAI_API_KEY") or "").strip(),
            cai_ca_bundle=env.get("CAI_CA_BUNDLE") or "",
            cai_api_v1_key=(env.get("CAI_API_V1_KEY") or "").strip(),
            cache_db=str(Path(env.get("WR_CACHE_DB") or ".cache/cai_cache.sqlite3").resolve()),
        )


def _cai_base_url(env: dict[str, str]) -> str:
    """CAI_HOST, else https://$CDSW_DOMAIN; no trailing slash or /api suffix."""
    url = (env.get("CAI_HOST") or "").strip()
    if not url and env.get("CDSW_DOMAIN"):
        url = env["CDSW_DOMAIN"]
    url = url.rstrip("/")
    for suffix in ("/api/v1", "/api/v2"):
        url = url.removesuffix(suffix)
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url
