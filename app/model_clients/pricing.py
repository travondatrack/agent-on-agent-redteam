import hashlib
import json
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.runtime.contracts import UsageRecord


@dataclass(frozen=True, slots=True)
class ModelPrice:
    input_per_million_usd: Decimal
    output_per_million_usd: Decimal

    def __post_init__(self) -> None:
        for value in (self.input_per_million_usd, self.output_per_million_usd):
            if not value.is_finite() or value < 0:
                raise ValueError("Prices must be finite and nonnegative")

    def estimate(self, input_tokens: int, output_tokens: int) -> Decimal:
        million = Decimal(1_000_000)
        return (
            Decimal(input_tokens) * self.input_per_million_usd
            + Decimal(output_tokens) * self.output_per_million_usd
        ) / million


class PricingCatalog:
    def __init__(
        self,
        prices: dict[tuple[str, str], ModelPrice] | None = None,
        *,
        version: str = "unversioned",
        effective_date: str | None = None,
    ) -> None:
        self._prices = dict(prices or {})
        self.version = version
        self.effective_date = effective_date

    def get(self, provider: str, model: str) -> ModelPrice | None:
        return self._prices.get((provider, model))

    def register(self, provider: str, model: str, price: ModelPrice) -> None:
        self._prices[(provider, model)] = price

    def manifest(self) -> dict[str, Any]:
        values = {
            "schema": "pricing.v1",
            "version": self.version,
            "effective_date": self.effective_date,
            "prices": [
                {
                    "provider": provider,
                    "model": model,
                    "input_per_million_usd": str(price.input_per_million_usd),
                    "output_per_million_usd": str(price.output_per_million_usd),
                }
                for (provider, model), price in sorted(self._prices.items())
            ],
        }
        return {
            **values,
            "sha256": hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest(),
        }

    def apply(self, usage: "UsageRecord") -> "UsageRecord":
        price = self.get(usage.provider or "", usage.model or "")
        if (
            price is None
            or usage.estimated_cost_usd is not None
            or usage.measured_cost_usd is not None
        ):
            return usage
        # Additional categories/discounts are deliberately unsupported: never infer a tariff.
        if usage.input_tokens is None or usage.output_tokens is None:
            return usage
        if usage.normalized_total() != usage.input_tokens + usage.output_tokens:
            return usage  # unpriced categories must not disappear from cost
        return replace(
            usage,
            estimated_cost_usd=price.estimate(usage.input_tokens, usage.output_tokens),
            pricing_version=self.version,
        )

    @classmethod
    def from_file(cls, path: Path) -> "PricingCatalog":
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if (
            not isinstance(data, dict)
            or data.get("schema") != "pricing.v1"
            or not isinstance(data.get("version"), str)
            or not data["version"].strip()
        ):
            raise ValueError("Pricing requires pricing.v1 and an explicit version")
        if set(data) - {"schema", "version", "effective_date", "prices"}:
            raise ValueError("Unsupported pricing.v1 fields")
        required = {"provider", "model", "input_per_million_usd", "output_per_million_usd"}
        if not isinstance(data.get("prices"), list) or any(
            not isinstance(row, dict) or set(row) != required for row in data["prices"]
        ):
            raise ValueError(
                "pricing.v1 supports exactly provider, model and flat input/output USD rates"
            )
        prices = {}
        for row in data["prices"]:
            identity = (row["provider"], row["model"])
            if (
                any(not isinstance(value, str) or not value.strip() for value in identity)
                or identity in prices
            ):
                raise ValueError("Pricing identities must be nonempty and unique")
            try:
                prices[identity] = ModelPrice(
                    Decimal(str(row["input_per_million_usd"])),
                    Decimal(str(row["output_per_million_usd"])),
                )
            except InvalidOperation as exc:
                raise ValueError("Invalid decimal pricing rate") from exc
        return cls(prices, version=data["version"], effective_date=data.get("effective_date"))
