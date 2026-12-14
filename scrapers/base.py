"""Base scraper interface. All site scrapers inherit from this."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class RawProduct:
    """What a scraper returns for each product it finds."""
    external_id: str          # unique ID on the source site (slug, SKU, product ID…)
    url:         str           # full product page URL
    title:       str = ""
    ean:         str = ""
    price_ex:    float = 0.0  # ex-VAT price in GBP


class BaseScraper(ABC):
    """Override fetch_products (and optionally fetch_all_products) in each subclass."""

    def __init__(self, config: dict):
        self.config = config
        self.progress = None   # optional callback(count_found_so_far)
        self.known_ean = None  # optional callback(external_id) -> EAN already stored

    def _report(self, count: int):
        if self.progress:
            try:
                self.progress(count)
            except Exception:
                pass

    @abstractmethod
    def fetch_new_arrivals(self) -> list[RawProduct]:
        """Return products from the site's new-arrivals / latest section."""
        ...

    def fetch_all_products(self) -> list[RawProduct]:
        """
        Return ALL products on the site.
        Default implementation calls fetch_new_arrivals — override for full scan.
        """
        return self.fetch_new_arrivals()

    @property
    def name(self) -> str:
        return self.__class__.__name__
