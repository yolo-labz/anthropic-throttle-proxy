"""Bounded linear geometry for the already-built, independent W07 comparison."""

from dataclasses import dataclass
from typing import Literal

from .observatory_compare import Comparison

_ORIGIN = 2
_LENGTH = 320
_SUBDIVISIONS = 100  # Fixed centi-viewBox precision; never turn a tiny positive into zero.


@dataclass(frozen=True, slots=True)
class CompareMark:
    kind: Literal["complete", "partial", "unknown"]
    value: int | None
    width: str | None = None
    end_x: str | None = None

    @property
    def below_resolution(self) -> bool:
        return self.value is not None and self.value > 0 and self.width is None


@dataclass(frozen=True, slots=True)
class ComparisonGeometry:
    comparison: Comparison
    marks: tuple[CompareMark, ...] = ()
    maximum: int | None = None
    reason: str | None = None


def _coordinate(hundredths: int) -> str:
    whole, fraction = divmod(hundredths, _SUBDIVISIONS)
    return f"{whole}.{fraction:02d}" if fraction else str(whole)


def build_comparison_geometry(comparison: Comparison) -> ComparisonGeometry:
    """Project a single shared zero-based scale without admission or delta arithmetic."""
    if comparison.status == "unavailable":
        return ComparisonGeometry(comparison)
    if len(comparison.periods) != 2:
        return ComparisonGeometry(comparison, reason="Both UTC periods are required for the chart.")

    values = tuple(p.total if p.total is not None else p.observed_sum for p in comparison.periods)
    known = tuple(v for v in values if v is not None)
    if any(type(v) is not int or v < 0 for v in known):
        return ComparisonGeometry(comparison, reason="A value is outside the chart’s count domain.")
    maximum = max(known, default=None)
    marks = []
    for period, value in zip(comparison.periods, values, strict=True):
        if value is None:
            marks.append(CompareMark("unknown", None))
            continue
        kind = "complete" if period.total is not None else "partial"
        if value == 0 or not maximum:
            marks.append(CompareMark(kind, value))
            continue
        length = value * _LENGTH * _SUBDIVISIONS // maximum
        if length == 0:
            marks.append(CompareMark(kind, value))
        else:
            marks.append(
                CompareMark(
                    kind, value, _coordinate(length), _coordinate(_ORIGIN * _SUBDIVISIONS + length)
                )
            )
    return ComparisonGeometry(comparison, tuple(marks), maximum)
