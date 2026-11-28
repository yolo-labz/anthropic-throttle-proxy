"""Bind only the already-loaded W17 summary to the production WorkspaceFlow input."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..usage_summary import ADDITIVE_CLASSES, Row, Summary
from .observatory_evidence import Coverage, Evidence, summary_evidence
from .observatory_flow import FlowObservation

if TYPE_CHECKING:
    from .routes import ObservatoryInputs

SUMMARY_SELECTION_KEY = "_summary_selection"


@dataclass(frozen=True)
class SummarySelection:
    """Private live view context; objects come from the exact table projection."""

    summary: Summary
    selected: Mapping[str, str]
    rows: tuple[Row, ...]
    unknown_values: int


def make_summary_resolver() -> Callable[[SummarySelection | None], ObservatoryInputs]:
    """Install a pure default, not another loader or a source-admission hook."""
    from .routes import ObservatoryFlowInput, ObservatoryInputs

    def resolve(binding: SummarySelection | None) -> ObservatoryInputs:
        if binding is None or binding.summary.loaded_sha256 is None:
            return ObservatoryInputs()
        measure = binding.selected["measure"]
        filters = tuple(
            (key, binding.selected[key])
            for key in ("provider", "model", "role")
            if binding.selected[key]
        )
        try:
            evidence = summary_evidence(
                binding.summary,
                measure=measure,
                filters=filters,
                unknown_values=binding.unknown_values,
            )
        except ValueError:
            # A v1 label can pass the loader yet fail stricter Scope validation.
            # Reject the flow envelope without narrowing, relabeling or hiding the table.
            evidence = Evidence(
                None,
                None,
                None,
                None,
                None,
                Coverage("rejected", ("summary_scope_unavailable",)),
            )
            return ObservatoryInputs(workspace=ObservatoryFlowInput(evidence, ()))
        # IDs are only disjoint within this batch. Pane labels are not identity keys.
        observations = (
            tuple(FlowObservation(str(i), row.value(measure)) for i, row in enumerate(binding.rows))
            if measure in ADDITIVE_CLASSES
            else ()
        )
        return ObservatoryInputs(workspace=ObservatoryFlowInput(evidence, observations))

    return resolve
