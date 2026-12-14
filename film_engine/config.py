"""Configuration from YAML and explicit environment overrides."""
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

ENV = {
    "username": "LETTERBOXD_USERNAME", "rss": "LETTERBOXD_RSS_URL", "timezone": "TIMEZONE",
    "sheets": "GOOGLE_SHEETS_ID", "registry": "GOOGLE_REGISTRY_ID", "drive_folder": "GOOGLE_DRIVE_FOLDER_ID",
    "google_oauth": "GOOGLE_OAUTH_JSON", "google_service_account": "GOOGLE_SERVICE_ACCOUNT_JSON",
    "backup_location": "DATABASE_BACKUP_LOCATION", "tmdb": "TMDB_API_READ_TOKEN",
    "database": "FILM_ENGINE_DATABASE", "exports": "FILM_ENGINE_EXPORTS",
}


def load(path):
    settings = yaml.safe_load(Path(path).read_text()) or {}
    for key, name in ENV.items():
        settings[key] = os.environ.get(name) or settings.get(key)
    settings["rss"] = settings["rss"] or f"https://letterboxd.com/{settings['username']}/rss/"
    ZoneInfo(settings["timezone"])
    weights = settings["weights"]
    if len(weights) != 5 or min(weights) < 0 or not sum(weights):
        raise ValueError("Affinity configuration requires five nonnegative weights with a positive sum")
    if settings["prior_strength"] <= 0 or settings["saturation"] <= 0 or not 0 <= settings["plus_adjustment"] <= 5:
        raise ValueError("Invalid preference or affinity parameters")
    actor_weights = settings.setdefault("actor_weights", [0.40, 0.10, 0.25, 0.10, 0.05])
    if len(actor_weights) == 6:
        actor_weights = settings["actor_weights"] = actor_weights[:5]
    if len(actor_weights) != 5 or min(actor_weights) < 0 or not sum(actor_weights):
        raise ValueError("Actor affinity requires five nonnegative weights with a positive sum")
    for key, default in (("actor_contemporary_years", 5),
                         ("actor_praise_bonus", 0.15)):
        settings.setdefault(key, default)
    if (settings["actor_contemporary_years"] < 1
            or not 0 <= settings["actor_praise_bonus"] <= 0.5):
        raise ValueError("Invalid actor evidence parameters")
    return settings
