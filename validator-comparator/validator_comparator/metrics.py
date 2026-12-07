from prometheus_client import CollectorRegistry, Counter, Gauge, Info

from validator_publisher.feed import FeedStatus, SeriesValue

PREFIX = "validator_comparator"


class ComparatorMetrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.registry = registry
        self.build = Info(f"{PREFIX}_build", "Comparator build", registry=registry)
        self.price = Gauge(
            f"{PREFIX}_series_price",
            "Series price, set while the series is VALID",
            ["pair", "series"],
            registry=registry,
        )
        self.valid = Gauge(
            f"{PREFIX}_series_valid",
            "1 when the series is VALID",
            ["pair", "series"],
            registry=registry,
        )
        self.operators = Gauge(
            f"{PREFIX}_series_operators",
            "Operators contributing to the series",
            ["pair", "series"],
            registry=registry,
        )
        self.deviation = Gauge(
            f"{PREFIX}_series_deviation",
            "(series - against) / against",
            ["pair", "series", "against"],
            registry=registry,
        )
        self.input_price = Gauge(
            f"{PREFIX}_input_price",
            "Production median and independent reference",
            ["pair", "input"],
            registry=registry,
        )
        self.last_sample = Gauge(
            f"{PREFIX}_last_sample_timestamp",
            "Block timestamp of the last complete sample",
            registry=registry,
        )
        self.errors = Counter(
            f"{PREFIX}_errors",
            "Failed reads, per step",
            ["step"],
            registry=registry,
        )

    def record(
        self,
        pair: str,
        series: list[SeriesValue],
        decimals: int,
        production: float | None,
        reference: float | None,
    ) -> None:
        inputs = {"production": production, "reference": reference}
        for name, value in inputs.items():
            _set(self.input_price, value, pair, name)
        for s in series:
            labels = (pair, s.series.value)
            price = (
                s.value / 10**decimals
                if s.status == FeedStatus.VALID and s.value is not None
                else None
            )
            self.valid.labels(*labels).set(0 if price is None else 1)
            self.operators.labels(*labels).set(s.operators)
            _set(self.price, price, *labels)
            for against, base in inputs.items():
                deviation = (
                    (price - base) / base if price is not None and base else None
                )
                _set(self.deviation, deviation, *labels, against)


def _set(metric: Gauge, value: float | None, *labels: str) -> None:
    """A value that cannot be computed is dropped, not left at its last value."""
    if value is not None:
        metric.labels(*labels).set(value)
    elif tuple(labels) in metric._metrics:
        metric.remove(*labels)
