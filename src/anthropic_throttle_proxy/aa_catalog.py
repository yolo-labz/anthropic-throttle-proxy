"""Artificial Analysis v2 snapshots. No prompts are sent to this data API.

Refresh is all-or-nothing. Public imports remain explicitly partial. The free
API does not expose a reasoning setting; only an explicit verified binding can
add one. A name/slug is never used to guess a runtime identity or effort.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any

FREE_ENDPOINT = "https://artificialanalysis.ai/api/v2/language/models/free"
SCHEMA = "aa-model-snapshot/1"
LEGACY_INDICES = frozenset(
    {"artificial_analysis_coding_index", "artificial_analysis_agentic_index"}
)
MAX_PAGES = 1000
MAX_PAGE_BYTES = 20 * 1024 * 1024


class SnapshotError(ValueError):
    """A typed refusal that never includes a credential or HTTP response body."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def epoch(value: Any) -> float:
    if isinstance(value, bool):
        raise SnapshotError("invalid_timestamp")
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise SnapshotError("timestamp_timezone_required")
            return parsed.timestamp()
        except ValueError as error:
            raise SnapshotError("invalid_timestamp") from error
    raise SnapshotError("invalid_timestamp")


def _number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SnapshotError("invalid_numeric_field")
    if not math.isfinite(value) or value < 0:
        raise SnapshotError("invalid_numeric_field")
    return float(value)


def _source(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("url"), str)
        and value["url"].startswith("https://")
        and isinstance(value.get("sha256"), str)
        and len(value["sha256"]) == 64
        and all(c in "0123456789abcdef" for c in value["sha256"].lower())
    )


def validate_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    if snapshot.get("schema") != SCHEMA:
        raise SnapshotError("snapshot_schema")
    kind = snapshot.get("source_kind")
    if kind not in {"aa_v2_api", "aa_public_manual", "public_page"}:
        raise SnapshotError("snapshot_source_kind")
    if kind == "aa_v2_api" and snapshot.get("coverage") != "complete":
        raise SnapshotError("api_snapshot_incomplete")
    if kind in {"aa_public_manual", "public_page"} and snapshot.get("coverage") != "partial":
        raise SnapshotError("public_import_must_remain_partial")
    epoch(snapshot.get("observed_at"))
    if not snapshot.get("methodology_version") or not _source(snapshot.get("source")):
        raise SnapshotError("snapshot_provenance")
    models = snapshot.get("models")
    if not isinstance(models, list) or not models:
        raise SnapshotError("snapshot_models_empty")
    seen: set[tuple[str, str | None]] = set()
    for row in models:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            raise SnapshotError("model_stable_identity_missing")
        setting = row.get("reasoning_setting")
        if setting is not None and (not isinstance(setting, str) or not setting):
            raise SnapshotError("model_reasoning_setting_invalid")
        identity = (row["id"], setting)
        if identity in seen:
            raise SnapshotError("duplicate_model_identity")
        seen.add(identity)
        _number(row.get("intelligence"))
        for group in ("capabilities", "pricing", "performance", "benchmark_cost"):
            values = row.get(group, {})
            if not isinstance(values, dict):
                raise SnapshotError("model_metrics_invalid")
            for value in values.values():
                _number(value)
        if row.get("source") is not None and not _source(row["source"]):
            raise SnapshotError("model_provenance")
    return snapshot


def normalize_model(
    raw: dict[str, Any], variant_bindings: Mapping[str, dict] | None = None
) -> dict:
    model_id = raw.get("id")
    if not isinstance(model_id, str) or not model_id:
        raise SnapshotError("api_model_id_missing")
    evaluations = raw.get("evaluations") or {}
    pricing = raw.get("pricing") or {}
    performance = raw.get("performance_v3") or {}
    benchmark_cost = raw.get("artificial_analysis_intelligence_index_cost") or {}
    if not all(
        isinstance(value, dict) for value in (evaluations, pricing, performance, benchmark_cost)
    ):
        raise SnapshotError("api_metrics_shape")
    row = {
        "id": model_id,
        "name": raw.get("name"),
        "slug": raw.get("slug"),
        "reasoning_setting": None,
        "intelligence": _number(evaluations.get("artificial_analysis_intelligence_index")),
        "capabilities": {
            key: _number(value)
            for key, value in evaluations.items()
            if key.endswith("_index")
            and key != "artificial_analysis_intelligence_index"
            and key not in LEGACY_INDICES
        },
        "pricing": {
            target: _number(pricing.get(source))
            for target, source in {
                "input": "price_1m_input_tokens",
                "output": "price_1m_output_tokens",
                "cache_hit": "price_1m_cache_hit_tokens",
                "cache_write": "price_1m_cache_write_tokens",
            }.items()
        },
        "performance": {
            target: _number(performance.get(source))
            for target, source in {
                "output_tokens_per_second": "mean_output_tokens_per_second",
                "time_to_first_token_seconds": "mean_time_to_first_token_seconds",
                "time_to_first_answer_token_seconds": "mean_time_to_first_answer_token_seconds",
            }.items()
        },
        "benchmark_cost": {
            "total_cost_usd": _number(benchmark_cost.get("total_cost")),
            "cost_per_task_usd": _number(
                (benchmark_cost.get("cost_per_task") or {}).get("total_cost")
            ),
        },
    }
    binding = (variant_bindings or {}).get(model_id)
    if binding is not None:
        if (
            binding.get("verified") is not True
            or not isinstance(binding.get("reasoning_setting"), str)
            or not binding["reasoning_setting"]
            or not binding.get("source")
        ):
            raise SnapshotError("variant_binding_unverified")
        row["reasoning_setting"] = binding["reasoning_setting"]
        row["variant_binding"] = binding
    return row


def fetch_snapshot(
    fetch_page: Callable[[int], dict],
    *,
    observed_at: float | None = None,
    variant_bindings: Mapping[str, dict] | None = None,
) -> dict:
    """Fetch all pages into memory, validate, then return one complete snapshot."""
    pages: list[dict] = []
    rows: list[dict] = []
    seen: set[str] = set()
    expected: tuple[Any, Any, int, int] | None = None
    page = 1
    while True:
        data = fetch_page(page)
        if not isinstance(data, dict) or not isinstance(data.get("pagination"), dict):
            raise SnapshotError("pagination_missing")
        pagination = data["pagination"]
        total, size = pagination.get("total_pages"), pagination.get("page_size")
        if (
            type(total) is not int
            or not 1 <= total <= MAX_PAGES
            or type(size) is not int
            or size < 1
            or pagination.get("page") != page
            or type(pagination.get("has_more")) is not bool
            or pagination["has_more"] != (page < total)
        ):
            raise SnapshotError("pagination_inconsistent")
        version = data.get("intelligence_index_version")
        if (
            isinstance(version, bool)
            or not isinstance(version, (int, float))
            or not math.isfinite(version)
        ):
            raise SnapshotError("methodology_version_missing")
        current = (data.get("tier"), version, total, size)
        if not isinstance(current[0], str) or not current[0]:
            raise SnapshotError("tier_missing")
        if expected is None:
            expected = current
        elif current != expected:
            raise SnapshotError("pagination_snapshot_changed")
        batch = data.get("data")
        if (
            not isinstance(batch, list)
            or not batch
            or len(batch) > size
            or (page < total and len(batch) != size)
        ):
            raise SnapshotError("pagination_data_invalid")
        for raw in batch:
            if not isinstance(raw, dict):
                raise SnapshotError("api_model_shape")
            row = normalize_model(raw, variant_bindings)
            if row["id"] in seen:
                raise SnapshotError("pagination_duplicate_model")
            seen.add(row["id"])
            rows.append(row)
        pages.append(data)
        if page == total:
            break
        page += 1
    assert expected is not None
    snapshot = {
        "schema": SCHEMA,
        "source_kind": "aa_v2_api",
        "observed_at": time.time() if observed_at is None else observed_at,
        "methodology_version": str(expected[1]),
        "coverage": "complete",
        "tier": expected[0],
        "pagination": {
            "pages_received": len(pages),
            "total_pages": expected[2],
            "models": len(rows),
        },
        "source": {
            "url": FREE_ENDPOINT,
            "sha256": digest(pages),
            "hash_scope": "canonical_api_page_responses",
        },
        "models": rows,
    }
    return validate_snapshot(snapshot)


def credential_status(
    env: Mapping[str, str] | None = None, credential_file: str | None = None
) -> dict:
    """Presence metadata only. The file's contents are not read by this method."""
    env = os.environ if env is None else env
    for name in ("ARTIFICIAL_ANALYSIS_API_KEY", "AA_API_KEY"):
        if env.get(name):
            return {"available": True, "source": "environment", "variable": name}
    path = credential_file or env.get("ARTIFICIAL_ANALYSIS_API_KEY_FILE")
    if path:
        try:
            available = Path(path).is_file() and Path(path).stat().st_size > 0
        except OSError:
            available = False
        return {"available": available, "source": "file"}
    return {"available": False, "source": "missing"}


def _credential(env: Mapping[str, str], credential_file: str | None) -> str:
    key = env.get("ARTIFICIAL_ANALYSIS_API_KEY") or env.get("AA_API_KEY")
    if not key:
        path = credential_file or env.get("ARTIFICIAL_ANALYSIS_API_KEY_FILE")
        if not path:
            raise SnapshotError("credential_unavailable")
        try:
            key = Path(path).read_text().strip()
        except OSError as error:
            raise SnapshotError("credential_unavailable") from error
    if not key or any(character.isspace() for character in key):
        raise SnapshotError("credential_invalid")
    return key


def refresh_snapshot(
    output: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    credential_file: str | None = None,
    variant_bindings: Mapping[str, dict] | None = None,
    transport: Callable[[int, str], dict] | None = None,
) -> dict:
    """Only publishes after the complete pagination passes validation."""
    key = _credential(os.environ if env is None else env, credential_file)

    def remote(page: int) -> dict:
        if transport is not None:
            return transport(page, key)
        connection = HTTPSConnection("artificialanalysis.ai", timeout=30)
        try:
            connection.request(
                "GET",
                f"/api/v2/language/models/free?page={page}",
                headers={"x-api-key": key, "Accept": "application/json"},
            )
            response = connection.getresponse()
            # HTTPSConnection never follows redirects or forwards the key.
            if response.status != 200:
                raise SnapshotError(f"api_http_{response.status}")
            raw = response.read(MAX_PAGE_BYTES + 1)
            if len(raw) > MAX_PAGE_BYTES:
                raise SnapshotError("api_response_too_large")
            return json.loads(raw)
        except (HTTPException, OSError, TimeoutError, json.JSONDecodeError) as error:
            raise SnapshotError("api_transport_or_json_error") from error
        finally:
            connection.close()

    snapshot = fetch_snapshot(remote, variant_bindings=variant_bindings)
    atomic_write(output, snapshot)
    return snapshot


def atomic_write(path: str | Path, document: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=f".{target.name}.", delete=False
        ) as output:
            name = output.name
            output.write(canonical_bytes(document) + b"\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, target)
        name = None
        directory = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if name:
            Path(name).unlink(missing_ok=True)
