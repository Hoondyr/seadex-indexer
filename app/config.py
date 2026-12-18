from pydantic_settings import BaseSettings

# Sent on every outgoing request so SeaDex / Nyaa / AniList maintainers can
# see where the traffic comes from (not configurable)
USER_AGENT = "seadex-indexer (+https://github.com/Hoondyr/seadex-indexer)"


class Settings(BaseSettings):
    # Server
    port: int = 3232
    log_level: str = "INFO"

    # Cache TTLs (seconds)
    result_cache_ttl: int = 7200         # 2 hours
    negative_cache_ttl: int = 7200       # 2 hours - for AniList IDs with no SeaDex entry

    # AniBridge mapping refresh interval (seconds)
    mapping_refresh_interval: int = 86400  # 24 hours

    # Nyaa scraping
    nyaa_batch_interval: float = 1.0    # minimum seconds between request starts
    nyaa_concurrency: int = 2           # max in-flight requests at once

    # Optional key the feeds and cache clear require (Prowlarr sends it as apikey)
    api_key: str = ""

    # AB (optional - only called when both are set)
    ab_username: str = ""
    ab_passkey: str = ""


settings = Settings()
