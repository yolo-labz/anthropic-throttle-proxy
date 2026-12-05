"""Bind a physical Fable attempt to its provider log without retaining either message."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat

from . import credit_cycle, usage_ledger
from .credit_quote import digest

_REQUEST = re.compile(r"req_[a-zA-Z0-9]{8,64}")


def receipt_name(attempt):
    return hashlib.sha256(attempt.encode()).hexdigest() + ".json"


def response_binding(upstream, captured, error, account):
    """The independent verifier checks terminal usage, price and the Console log."""
    if (
        upstream.status != 200
        or error is not None
        or not captured
        or not upstream.content.at_eof()
        or upstream.headers.get("anthropic-organization-id") != account
        or str(upstream.url).split("?")[0] != "https://api.anthropic.com/v1/messages"
    ):
        return None
    request_id = upstream.headers.get("request-id", "")
    if not _REQUEST.fullmatch(request_id):
        return None
    observed = usage_ledger._settlement(bytes(captured), None)
    identity = observed["response_id_hash"]
    if not identity or not observed["terminal_seen"] or observed["stream_error_seen"]:
        return None
    return {
        "request_id": request_id,
        "response_id_hash": identity,
    }


def confirmed(path, directory, pending):
    """Only an external read-only mount can acknowledge a settlement in production."""
    if not (os.statvfs(directory).f_flag & os.ST_RDONLY):
        return {}
    accepted = {}
    with credit_cycle._locked(path) as locked:
        entries = credit_cycle._read(locked)["entries"]
        for attempt, (reserved, request_id) in pending.items():
            row = entries.get(attempt, {})
            if row.get("state") != "bounded" or row.get("reserved") != reserved:
                continue
            if (row.get("response") or {}).get("request_id") != request_id:
                continue
            try:
                fd = os.open(
                    directory / receipt_name(attempt), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                )
            except FileNotFoundError:
                continue
            with os.fdopen(fd, "rb") as f:
                st = os.fstat(f.fileno())
                if (
                    not stat.S_ISREG(st.st_mode)
                    or st.st_uid != os.geteuid()
                    or st.st_mode & 0o077
                    or st.st_size > 1500
                ):
                    continue
                ack = json.load(f)
            if (
                digest(row.get("proof"))
                and ack
                == {
                    "attempt": attempt,
                    "request_id": request_id,
                    "upper": row["upper"],
                    "proof": row["proof"],
                }
                and 0 <= row["upper"] <= reserved
            ):
                accepted[attempt] = reserved - row["upper"]
    return accepted
