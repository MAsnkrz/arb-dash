from scrapers.central_cosmetics import CentralCosmeticsScraper

REGISTRY: dict = {"central_cosmetics": CentralCosmeticsScraper}


def get_scraper(scraper_key: str, config: dict = None):
    cls = REGISTRY.get(scraper_key)
    if not cls:
        raise ValueError(f"Unknown scraper: {scraper_key!r}")
    return cls(config or {})
