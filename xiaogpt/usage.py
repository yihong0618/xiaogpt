"""Persistent per-model token usage accounting and quota checks."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from xiaogpt.security import atomic_write_text, secure_permissions

USAGE_SCOPES = ("daily", "weekly", "monthly", "total")
LIMIT_FIELDS = {
    "daily": "token_limit_daily",
    "weekly": "token_limit_weekly",
    "monthly": "token_limit_monthly",
    "total": "token_limit_total",
}


def limits_from_config(config: Any) -> dict[str, int]:
    result = {}
    for scope, field in LIMIT_FIELDS.items():
        try:
            value = int(getattr(config, field, 0) or 0)
        except (TypeError, ValueError):
            value = 0
        result[scope] = max(0, value)
    return result


class UsageStore:
    """Stores token counts per model and per local calendar day."""

    def __init__(self, path: Optional[str | os.PathLike[str]] = None):
        self.path = Path(path) if path else None
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {"version": 1, "models": {}}
        self._load()

    def _load(self) -> None:
        if not self.path or not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("models"), dict):
                self._data = {"version": 1, "models": raw["models"]}
        except (OSError, ValueError, json.JSONDecodeError):
            self._data = {"version": 1, "models": {}}

    def _save(self) -> None:
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                self.path, json.dumps(self._data, ensure_ascii=False, indent=2)
            )
            secure_permissions(self.path)
        except OSError:
            pass

    @staticmethod
    def _day_key(ts: Optional[float] = None) -> str:
        return datetime.fromtimestamp(ts if ts is not None else time.time()).strftime(
            "%Y-%m-%d"
        )

    def record(
        self,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        reasoning_tokens: int = 0,
        cached_tokens: int = 0,
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        total = max(0, int(input_tokens or 0)) + max(0, int(output_tokens or 0))
        if not model or total <= 0:
            return {}
        with self._lock:
            models = self._data.setdefault("models", {})
            entry = models.setdefault(model, {"total": 0, "days": {}})
            entry["total"] = int(entry.get("total", 0)) + total
            day = self._day_key(now)
            bucket = entry.setdefault("days", {}).setdefault(
                day, {"total": 0, "input": 0, "output": 0, "requests": 0}
            )
            bucket["total"] = int(bucket.get("total", 0)) + total
            bucket["input"] = int(bucket.get("input", 0)) + max(
                0, int(input_tokens or 0)
            )
            bucket["output"] = int(bucket.get("output", 0)) + max(
                0, int(output_tokens or 0)
            )
            bucket["requests"] = int(bucket.get("requests", 0)) + 1
            bucket["reasoning"] = int(bucket.get("reasoning", 0)) + max(
                0, int(reasoning_tokens or 0)
            )
            bucket["cached"] = int(bucket.get("cached", 0)) + max(
                0, int(cached_tokens or 0)
            )
            # Keep about 400 days of daily buckets.
            if len(entry["days"]) > 400:
                for old in sorted(entry["days"])[:-400]:
                    entry["days"].pop(old, None)
            entry["updated_at"] = datetime.fromtimestamp(
                now if now is not None else time.time()
            ).isoformat(timespec="seconds")
            self._save()
            return {"model": model, "delta": total, "day": day}

    def summary(
        self,
        model: str,
        limits: Optional[dict[str, int]] = None,
        now: Optional[float] = None,
        override: bool = False,
    ) -> dict[str, Any]:
        limits = {
            scope: int((limits or {}).get(scope, 0) or 0) for scope in USAGE_SCOPES
        }
        current = now if now is not None else time.time()
        today = datetime.fromtimestamp(current).date()
        week_start = today - timedelta(days=today.weekday())
        month_start = today.replace(day=1)
        with self._lock:
            entry = self._data.get("models", {}).get(model) or {"total": 0, "days": {}}
            days = entry.get("days") or {}
            used = {
                "daily": 0,
                "weekly": 0,
                "monthly": 0,
                "total": int(entry.get("total", 0)),
            }
            for day_key, bucket in days.items():
                try:
                    day = datetime.strptime(day_key, "%Y-%m-%d").date()
                except ValueError:
                    continue
                amount = int(bucket.get("total", 0) or 0)
                if day >= today - timedelta(days=0) and day == today:
                    used["daily"] += amount
                if day >= week_start:
                    used["weekly"] += amount
                if day >= month_start:
                    used["monthly"] += amount
            today_bucket = days.get(self._day_key(current), {})
            models = [
                {
                    "model": name,
                    "total": int(info.get("total", 0) or 0),
                    "daily": int(
                        (info.get("days") or {})
                        .get(self._day_key(current), {})
                        .get("total", 0)
                        or 0
                    ),
                    "requests": int(
                        (info.get("days") or {})
                        .get(self._day_key(current), {})
                        .get("requests", 0)
                        or 0
                    ),
                }
                for name, info in self._data.get("models", {}).items()
            ]
        models.sort(key=lambda item: item["total"], reverse=True)
        reason = None
        exceeded_scope = None
        for scope in USAGE_SCOPES:
            limit = limits.get(scope, 0)
            if limit > 0 and used[scope] >= limit:
                reason = f"{scope} 限额已达上限（{used[scope]}/{limit} tokens）"
                exceeded_scope = scope
                break
        next_day = (today + timedelta(days=1)).isoformat()
        next_week = (week_start + timedelta(days=7)).isoformat()
        if month_start.month == 12:
            next_month = month_start.replace(year=month_start.year + 1, month=1)
        else:
            next_month = month_start.replace(month=month_start.month + 1)
        return {
            "model": model,
            "used": used,
            "limits": limits,
            "requests_today": int(today_bucket.get("requests", 0) or 0),
            "blocked": bool(reason),
            "reason": reason,
            "exceeded_scope": exceeded_scope,
            "override": bool(override),
            "resets": {
                "daily": next_day,
                "weekly": next_week,
                "monthly": next_month.isoformat(),
            },
            "models": models,
            "updated_at": datetime.fromtimestamp(current).isoformat(timespec="seconds"),
        }
