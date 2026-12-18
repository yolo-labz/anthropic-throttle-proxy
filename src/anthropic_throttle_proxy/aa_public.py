"""Strict, no-key refresh of an explicitly configured AA public-page cohort.

Only ordinary official model pages are read. HTML scripts are never evaluated.
The complete requested cohort publishes atomically or the old snapshot remains
unchanged with a typed failed-refresh marker. This is not the complete API feed.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .aa_catalog import SnapshotError, atomic_write, digest, validate_snapshot

MAX_HTML_BYTES = 5 * 1024 * 1024


def official_url(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != "artificialanalysis.ai"
        or parts.username
        or parts.password
        or parts.port not in (None, 443)
        or parts.query
        or parts.fragment
        or not re.fullmatch(r"/models/[a-z0-9-]+", parts.path)
    ):
        raise SnapshotError("public_url_outside_configured_official_surface")
    return url


class _Visible(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skipped = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self.skipped += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self.skipped:
            self.skipped -= 1

    def handle_data(self, data):
        if not self.skipped:
            self.parts.append(data)


def parse_public_page(raw: bytes, spec: dict, *, observed_at: float) -> tuple[list[dict], str]:
    url = official_url(spec["url"])
    name, efforts = spec.get("model_name"), spec.get("efforts")
    if not isinstance(name, str) or not name or not isinstance(efforts, list) or not efforts:
        raise SnapshotError("public_page_binding_invalid")
    if (
        len(efforts) != len(set(efforts))
        or any(
            e not in {None, "none", "off", "low", "medium", "high", "xhigh", "max"} for e in efforts
        )
        or (None in efforts and efforts != [None])
    ):
        raise SnapshotError("public_page_effort_invalid")
    try:
        parser = _Visible()
        parser.feed(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as error:
        raise SnapshotError("public_html_invalid") from error
    text = " ".join(" ".join(parser.parts).split())
    versions = set(
        re.findall(r"Artificial Analysis Intelligence Index\s+v(\d+\.\d+(?:\.\d+)?)\b", text)
    )
    if len(versions) != 1:
        raise SnapshotError("public_methodology_missing_or_ambiguous")
    escaped = re.escape(name)
    clauses = re.findall(
        escaped + r" scores (.{1,800}?) on the Artificial Analysis Intelligence Index\.", text
    )
    mappings = []
    for clause in clauses:
        pairs = re.findall(r"(\d+(?:\.\d+)?)\s*\(([^()]+)\)", clause)
        parsed = {effort.strip().lower(): float(score) for score, effort in pairs}
        if len(parsed) != len(pairs):
            raise SnapshotError("public_effort_scores_ambiguous")
        mappings.append(parsed)
    if not any(mappings) and efforts != [None]:
        named = re.findall(
            escaped + r" \(([^()]+)\) scores (\d+(?:\.\d+)?) "
            r"on the Artificial Analysis Intelligence Index[.,]",
            text,
        )
        mapping = {effort.lower(): float(score) for effort, score in named}
        if not mapping:
            raise SnapshotError("public_intelligence_faq_missing")
        if len(mapping) != len(named):
            raise SnapshotError("public_effort_scores_ambiguous")
        mappings = [mapping]
    if efforts == [None]:
        single = set(
            re.findall(
                escaped
                + r" scores (\d+(?:\.\d+)?) on the Artificial Analysis Intelligence Index[.,]",
                text,
            )
        )
        if len(single) != 1:
            raise SnapshotError("public_unlabelled_score_missing_or_ambiguous")
        mappings = [{None: float(next(iter(single)))}]
    if any(mapping != mappings[0] for mapping in mappings[1:]):
        raise SnapshotError("public_intelligence_faq_conflict")
    scores = mappings[0]
    if any(effort not in scores for effort in efforts):
        raise SnapshotError("public_requested_effort_missing")
    price_pattern = (
        r"What is "
        + escaped
        + r" API pricing\? "
        + escaped
        + r" costs \$(\d+(?:\.\d+)?) per 1M input tokens and \$(\d+(?:\.\d+)?) per 1M output tokens"
    )
    prices = set(re.findall(price_pattern, text))
    if len(prices) != 1:
        raise SnapshotError("public_pricing_faq_missing_or_ambiguous")
    input_price, output_price = (float(value) for value in next(iter(prices)))
    task_cost_pairs = re.findall(
        r"On average, it costs \$(\d+(?:\.\d+)?) per task to evaluate "
        + escaped
        + r" \(([^()]+)\) on the Intelligence Index\.",
        text,
    )
    task_costs = {effort.lower(): float(cost) for cost, effort in task_cost_pairs}
    if len(task_costs) != len(task_cost_pairs):
        raise SnapshotError("public_benchmark_cost_ambiguous")
    deprecated = "This model is deprecated." in text
    source = {"url": url, "sha256": hashlib.sha256(raw).hexdigest(), "hash_scope": "raw_html_bytes"}
    rows = []
    for effort in efforts:
        rows.append(
            {
                "id": url,
                "name": name,
                "reasoning_setting": effort,
                "intelligence": scores[effort],
                "comparison_only": spec.get("comparison_only", False),
                "capabilities": {},
                "pricing": {
                    "input": input_price,
                    "output": output_price,
                    "cache_hit": None,
                    "cache_write": None,
                },
                "performance": {
                    "output_tokens_per_second": None,
                    "time_to_first_token_seconds": None,
                    "time_to_first_answer_token_seconds": None,
                },
                "benchmark_cost": {
                    "total_cost_usd": None,
                    "cost_per_task_usd": task_costs.get(effort),
                },
                "source": source,
                "lifecycle": {
                    "status": "deprecated" if deprecated else "current",
                    "verified": True,
                    "observed_at": observed_at,
                    "source": source,
                    "observation_rule": "exact model FAQ and explicit deprecation banner check",
                },
                "parse_evidence": {
                    "score_scope": "exact named effort FAQ"
                    if effort
                    else "single FAQ score; effort unknown",
                    "deprecation_banner_present": deprecated,
                },
            }
        )
    return rows, next(iter(versions))


def _fetch(url: str) -> bytes:
    current = official_url(url)
    for _ in range(4):
        parts = urlsplit(current)
        connection = HTTPSConnection("artificialanalysis.ai", timeout=30)
        try:
            connection.request(
                "GET",
                parts.path,
                headers={"Accept": "text/html", "User-Agent": "aa-model-policy/1"},
            )
            response = connection.getresponse()
            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location")
                if not location:
                    raise SnapshotError("public_redirect_location_missing")
                current = official_url(urljoin(current, location))
                continue
            if response.status != 200:
                raise SnapshotError(f"public_http_{response.status}")
            raw = response.read(MAX_HTML_BYTES + 1)
            if len(raw) > MAX_HTML_BYTES:
                raise SnapshotError("public_html_too_large")
            return raw
        except (HTTPException, OSError, TimeoutError) as error:
            raise SnapshotError("public_transport_error") from error
        finally:
            connection.close()
    raise SnapshotError("public_redirect_limit")


def refresh_public_snapshot(
    config: dict,
    output: str | Path,
    *,
    fetcher: Callable[[str], bytes] | None = None,
    now: float | None = None,
) -> dict:
    observed = time.time() if now is None else now
    status_path = Path(str(output) + ".status.json")
    try:
        if config.get("schema") != "aa-public-refresh-config/1":
            raise SnapshotError("public_config_schema")
        pages = config.get("pages")
        if not isinstance(pages, list) or not 1 <= len(pages) <= 20:
            raise SnapshotError("public_config_page_limit")
        urls = [official_url(page["url"]) for page in pages]
        if len(urls) != len(set(urls)):
            raise SnapshotError("public_config_duplicate_page")
        rows, sources, versions = [], [], set()
        for spec in pages:
            raw = (fetcher or _fetch)(spec["url"])
            models, version = parse_public_page(raw, spec, observed_at=observed)
            rows.extend(models)
            sources.append(models[0]["source"])
            versions.add(version)
        if len(versions) != 1:
            raise SnapshotError("public_cohort_methodology_changed")
        snapshot = {
            "schema": "aa-model-snapshot/1",
            "source_kind": "public_page",
            "coverage": "partial",
            "observed_at": observed,
            "methodology_version": next(iter(versions)),
            "source": {
                "url": "https://artificialanalysis.ai/models",
                "sha256": digest(sources),
                "hash_scope": "canonical_raw_html_source_manifest",
            },
            "refresh_config_sha256": digest(config),
            "requested_pages": len(pages),
            "models": rows,
        }
        validate_snapshot(snapshot)
        atomic_write(output, snapshot)
        atomic_write(
            status_path,
            {
                "schema": "aa-refresh-status/1",
                "state": "ok",
                "observed_at": observed,
                "snapshot_sha256": digest(snapshot),
                "coverage": "partial",
            },
        )
        return snapshot
    except (SnapshotError, OSError, KeyError, TypeError, ValueError) as error:
        reason = (
            error.code if isinstance(error, SnapshotError) else "public_config_or_source_invalid"
        )
        atomic_write(
            status_path,
            {
                "schema": "aa-refresh-status/1",
                "state": "failed",
                "observed_at": observed,
                "reason": reason,
                "last_good_retained": Path(output).exists(),
            },
        )
        raise SnapshotError(reason) from error


def load_snapshot(path: str | Path) -> dict:
    """Attach refresh health without modifying retained last-good snapshot bytes."""
    document = json.loads(Path(path).read_text())
    status_path = Path(str(path) + ".status.json")
    if status_path.exists():
        status = json.loads(status_path.read_text())
        if status.get("state") == "ok" and status.get("snapshot_sha256") != digest(document):
            status = {"state": "failed", "reason": "refresh_status_snapshot_mismatch"}
        document["refresh_status"] = status
    return document


def public_timer_units(python: str, script: str, config: str, output: str) -> dict[str, str]:
    """Render a distinct six-hour metadata refresh; does not install or start it."""

    def quoted(value: str) -> str:
        if not Path(value).is_absolute() or any(
            character in value for character in ("\n", "\r", "\x00")
        ):
            raise SnapshotError("timer_absolute_path_required")
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'

    argv = " ".join(quoted(value) for value in (python, script))
    argv += " refresh-public --config " + quoted(config) + " --output " + quoted(output)
    service = (
        "[Unit]\nDescription=Refresh configured Artificial Analysis public model metadata\n"
        "[Service]\nType=oneshot\nExecStart=" + argv + "\nUMask=0077\nNice=10\n"
        "NoNewPrivileges=true\n"
    )
    timer = (
        "[Unit]\nDescription=Refresh AA model metadata every six hours\n"
        "[Timer]\nOnBootSec=5min\nOnCalendar=*-*-* 00,06,12,18:00:00\n"
        "RandomizedDelaySec=10min\nPersistent=true\nUnit=aa-model-public-refresh.service\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    return {"aa-model-public-refresh.service": service, "aa-model-public-refresh.timer": timer}
