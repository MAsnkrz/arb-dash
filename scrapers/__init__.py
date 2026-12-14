from scrapers.central_cosmetics import CentralCosmeticsScraper
from scrapers.very_cosmetics import VeryCosmeticsScraper

REGISTRY: dict = {
    "central_cosmetics": CentralCosmeticsScraper,
    "very_cosmetics":    VeryCosmeticsScraper,
}


def get_scraper(scraper_key: str, config: dict = None):
    cls = REGISTRY.get(scraper_key)
    if not cls:
        raise ValueError(f"Unknown scraper: {scraper_key!r}")
    return cls(config or {})
