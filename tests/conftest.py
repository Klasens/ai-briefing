from pathlib import Path

import pytest

from ainews.config import MonitoringConfig, load_config
from ainews.store import Store

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "test.db")
    yield s
    s.close()


@pytest.fixture
def shipped_config() -> MonitoringConfig:
    return load_config(ROOT / "config" / "monitoring.yaml")


@pytest.fixture
def small_config() -> MonitoringConfig:
    return MonitoringConfig.model_validate(
        {
            "companies": [
                {
                    "id": "anthropic",
                    "name": "Anthropic",
                    "keywords": ["Claude", "Anthropic"],
                    "x_handles": ["@AnthropicAI"],
                    "pages": [
                        {
                            "url": "https://example.com/news",
                            "category": "announcements",
                            "interval": "30m",
                        },
                        {"url": "https://example.com/pricing", "category": "pricing"},
                    ],
                }
            ],
            "web": {"check_interval": "6h"},
            "x": {
                "thresholds": {"min_likes": 500, "min_reposts": 100, "match": "any"},
                "topics": [{"name": "agents", "terms": ["AI agent", "agentic"]}],
            },
        }
    )
