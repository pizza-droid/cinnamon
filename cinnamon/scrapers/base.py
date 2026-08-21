from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class ScraperResult:
    title: str
    m3u8_url: str
    referer: str | None = None
    user_agent: str | None = None
    subtitle_url: str | None = None
    hide_subs: bool = False

    def __post_init__(self):
        if not self.title:
            raise ValueError("ScraperResult.title is required")
        if not self.m3u8_url:
            raise ValueError("ScraperResult.m3u8_url is required")
        if not self.m3u8_url.startswith("http"):
            raise ValueError(f"ScraperResult.m3u8_url must be a valid URL, got: {self.m3u8_url}")


class BaseScraper(ABC):
    name: str = ""
    description: str = ""

    @abstractmethod
    def search(self, query: str) -> list[dict]: ...

    @abstractmethod
    def resolve(self, episode_info: dict) -> ScraperResult | None: ...
