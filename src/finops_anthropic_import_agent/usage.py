"""Token totals of usage report pages, used to split the usage request and to check that the parts add up."""

from collections import Counter
from typing import Any

from finops_anthropic_import_agent.anthropic import USAGE_DETAIL_GROUP_BY, USAGE_REPORT, USAGE_SPLIT_GROUP_BY
from finops_anthropic_import_agent.errors import ANTHROPIC_REQUEST_FAILED, ANTHROPIC_UNAVAILABLE, RunError

DIMENSIONS = frozenset(USAGE_SPLIT_GROUP_BY + USAGE_DETAIL_GROUP_BY)

Combination = tuple[str, ...]


def _unreadable() -> RunError:
    return RunError(ANTHROPIC_UNAVAILABLE, f"GET {USAGE_REPORT} returned a page the agent cannot read")


def _add_numbers(totals: Counter[str], row: dict[str, Any], prefix: str = "") -> None:
    """Adds every integer in `row` except the dimensions, nested objects as dotted names."""
    for name, value in row.items():
        if not prefix and name in DIMENSIONS:
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            totals[prefix + name] += value
        elif isinstance(value, dict):
            _add_numbers(totals, value, f"{prefix}{name}.")


def _combination(row: dict[str, Any]) -> Combination:
    values = []
    for name in USAGE_SPLIT_GROUP_BY:
        value = row.get(name)
        if not isinstance(value, str) or not value:
            raise RunError(
                ANTHROPIC_REQUEST_FAILED,
                f"GET {USAGE_REPORT} returned usage without a {name} value, which no filter can select",
            )
        values.append(value)
    return tuple(values)


class UsageMismatchError(RunError):
    """The filtered usage requests do not add up to the grouped one; usage can change between the requests."""

    def __init__(self, message: str) -> None:
        super().__init__(ANTHROPIC_UNAVAILABLE, message)


class UsageTotals:
    """Numbers summed per day and per combination of USAGE_SPLIT_GROUP_BY values."""

    def __init__(self) -> None:
        self.sums: dict[tuple[str, Combination], Counter[str]] = {}

    def add_page(self, page: dict[str, Any], combination: Combination | None = None) -> None:
        """Adds a page grouped by USAGE_SPLIT_GROUP_BY, or, with `combination`, a page filtered to it."""
        buckets = page.get("data")
        if not isinstance(buckets, list):
            raise _unreadable()
        for bucket in buckets:
            if not isinstance(bucket, dict) or not isinstance(bucket.get("results"), list):
                raise _unreadable()
            day = str(bucket.get("starting_at"))
            for row in bucket["results"]:
                if not isinstance(row, dict):
                    raise _unreadable()
                key = (day, combination if combination is not None else _combination(row))
                _add_numbers(self.sums.setdefault(key, Counter()), row)

    def combinations(self) -> list[Combination]:
        return sorted({combination for _, combination in self.sums})


def check_parts(grouped: UsageTotals, parts: UsageTotals) -> None:
    """Fails when the filtered requests do not add up to the grouped one, day by day and combination by combination."""
    for key in sorted(set(grouped.sums) | set(parts.sums)):
        expected = +grouped.sums.get(key, Counter())
        actual = +parts.sums.get(key, Counter())
        if expected != actual:
            day, combination = key
            raise UsageMismatchError(
                f"GET {USAGE_REPORT} filtered to {'/'.join(combination)} does not add up to the grouped request"
                f" for the bucket starting {day}",
            )
