"""Signed L1 posture list shared by the review publisher and the device."""

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

POSTURES = {"stand_up", "sit_down", "stop", "balance_stand_mode", "move_mode", "lock_mode"}


@dataclass(frozen=True)
class Step:
    label: str
    value: str
    initial_modes: tuple[int, ...] = ()
    expected_modes: tuple[int, ...] = ()
    min_hold_s: float = 0.0


def read_modes(row, key):
    values = row.get(key)
    if (
        not isinstance(values, list)
        or not values
        or any(type(i) is not int or i < 0 for i in values)
    ):
        raise ValueError(f"{key} must list the signed L1 control-mode integers")
    return tuple(values)


@dataclass(frozen=True)
class Plan:
    steps: tuple[Step, ...]
    digest: str | None


def load_signed_plan(path: Path, project_id: str, device_id: str) -> Plan:
    raw = Path(path).read_bytes()
    doc = json.loads(raw)
    if not isinstance(doc, dict) or doc.get("approved") is not True:
        raise ValueError("site action manifest is unsigned")
    if (doc.get("project_id"), doc.get("device_id")) != (project_id, device_id):
        raise ValueError("manifest project/device do not match the test session")
    if not all(
        isinstance(doc.get(k), str) and doc[k].strip() for k in ("approved_by", "approved_at")
    ):
        raise ValueError("manifest needs the site approver and approval time")
    if datetime.fromisoformat(doc["approved_at"]).utcoffset() is None:
        raise ValueError("approved_at must include its timezone")
    rows = doc.get("actions")
    if not isinstance(rows, list) or len(rows) < 3:
        raise ValueError("at least three distinct approved actions are required")
    steps = []
    for row in rows:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(k), str) and row[k].strip()
            for k in ("id", "primitive", "path", "load")
        ):
            raise ValueError("each action needs an ID, L1 primitive, path and load conditions")
        if row["id"] in {"acquire", "release", "interrupt"}:
            raise ValueError("action ID is reserved for review control")
        if row["primitive"] not in POSTURES:
            raise ValueError(f"unsupported posture primitive: {row['primitive']}")
        hold = row.get("min_hold_s")
        if type(hold) not in (int, float) or not math.isfinite(hold) or hold <= 0:
            raise ValueError("min_hold_s must be the positive settling time signed on site")
        steps.append(
            Step(
                row["id"],
                row["primitive"],
                read_modes(row, "initial_modes"),
                read_modes(row, "expected_modes"),
                hold,
            )
        )
    if len({s.label for s in steps}) != len(steps) or len({s.value for s in steps}) != len(steps):
        raise ValueError("each action needs a distinct ID and distinct primitive")
    return Plan(tuple(steps), hashlib.sha256(raw).hexdigest())
