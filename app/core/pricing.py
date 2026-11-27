from __future__ import annotations

from typing import Any

from app.core.config import PricingConfig
from app.core.logging import get_logger

logger = get_logger(__name__)


class PricingTable:
    """Estimate call cost in CNY from raw usage; unknown models cost 0 with a warning."""

    def __init__(self, config: PricingConfig) -> None:
        self._models = config.models

    def estimate_cost_cny(self, model: str, usage: dict[str, Any]) -> float:
        price = self._models.get(model)
        if price is None:
            logger.warning("no price entry for model; cost recorded as 0", model=model)
            return 0.0
        token_keys = ("input_tokens", "output_tokens", "cache_read_tokens")
        if any(key in usage for key in token_keys):
            cost = (
                float(usage.get("input_tokens", 0)) / 1e6 * price.input_cny_per_mtok
                + float(usage.get("output_tokens", 0)) / 1e6 * price.output_cny_per_mtok
                + float(usage.get("cache_read_tokens", 0)) / 1e6 * price.cache_read_cny_per_mtok
                + float(usage.get("thinking_tokens", 0)) / 1e6 * price.thinking_cny_per_mtok
            )
            return round(cost, 6)
        seconds = usage.get("seconds", usage.get("duration_s"))
        if seconds is not None and price.per_second_cny:
            return round(float(seconds) * price.per_second_cny, 6)
        return price.per_call_cny
