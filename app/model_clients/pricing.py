from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class ModelPrice:
    input_per_million_usd: Decimal
    output_per_million_usd: Decimal

    def estimate(self, input_tokens: int, output_tokens: int) -> Decimal:
        million = Decimal(1_000_000)
        return (
            Decimal(input_tokens) * self.input_per_million_usd
            + Decimal(output_tokens) * self.output_per_million_usd
        ) / million


class PricingCatalog:
    def __init__(self, prices: dict[tuple[str, str], ModelPrice] | None = None) -> None:
        self._prices = dict(prices or {})

    def get(self, provider: str, model: str) -> ModelPrice | None:
        return self._prices.get((provider, model))

    def register(self, provider: str, model: str, price: ModelPrice) -> None:
        self._prices[(provider, model)] = price
