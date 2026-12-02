"""Bounded, process-local API measurements; these are not CloudWatch metrics."""

import math
from collections import deque


class ApiMetrics:
    def __init__(self):
        self.samples = deque(maxlen=1000)

    def record(self, tenant: str, milliseconds: float, status: int):
        self.samples.append((tenant, milliseconds, status))

    def snapshot(self, tenant: str) -> dict:
        rows = [r for r in self.samples if r[0] == tenant]
        ordered = sorted(r[1] for r in rows)
        return {
            "scope": "this API process, most recent 1000 requests across tenants",
            "samples": len(rows),
            "p95_ms": round(ordered[math.ceil(len(rows) * 0.95) - 1], 2)
            if rows
            else None,
            "error_rate": sum(r[2] >= 500 for r in rows) / len(rows) if rows else None,
        }
