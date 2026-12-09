"""Configuration: typed settings and the loader that builds them."""

from hotel_agent.config.loader import ConfigError, load_settings
from hotel_agent.config.settings import Settings

__all__ = ["ConfigError", "Settings", "load_settings"]
