from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class MockTools:
    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self._kb_articles = self._load_json("kb_articles.json")
        self._users = self._index_by_id(self._load_json("user_directory.json"))
        self._service_status = self._load_json("service_status.json")
        self._auth_events = self._load_json("auth_events.json")
        self._team_signals = self._load_json("team_signals.json")
        self._resolution_history = self._load_json("resolution_history.json")
        self._policy_rules = self._load_json("policy_rules.json")

    def _load_json(self, filename: str) -> Any:
        path = self.data_dir / filename
        # Accept UTF-8 files with or without BOM.
        with path.open("r", encoding="utf-8-sig") as f:
            return json.load(f)

    @staticmethod
    def _index_by_id(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return {r["id"]: r for r in records}

    def get_user_profile(self, user_id: str) -> dict[str, Any]:
        user = self._users.get(user_id)
        if not user:
            raise KeyError(f"Unknown user: {user_id}")
        return user

    def search_kb(self, intent: str) -> list[dict[str, Any]]:
        intent_key = intent.strip().lower()
        return [
            article
            for article in self._kb_articles
            if intent_key in [str(tag).lower() for tag in article.get("tags", [])]
        ]

    def get_service_status(self, service: str, region: str) -> dict[str, Any]:
        service_key = service.strip().lower()
        service_data = self._service_status.get(service_key, {})
        return {
            "service": service_key,
            "global": service_data.get("global", "unknown"),
            "regional": service_data.get("regions", {}).get(region, "unknown"),
            "incident_id": service_data.get("incident_id"),
        }

    def get_auth_events(self, user_id: str, service: str) -> list[dict[str, Any]]:
        service_key = service.strip().lower()
        return [
            event
            for event in self._auth_events
            if event.get("user_id") == user_id
            and str(event.get("service", "")).lower() == service_key
        ]

    def get_team_signals(self, team: str, service: str) -> dict[str, Any]:
        service_key = service.strip().lower()
        for signal in self._team_signals:
            if signal.get("team") == team and str(signal.get("service", "")).lower() == service_key:
                return signal
        return {"team": team, "service": service_key, "affected_users": 0, "window": "24h"}

    def get_resolution_signal(self, service: str, region: str, intent: str) -> dict[str, Any]:
        service_key = service.strip().lower()
        intent_key = intent.strip().lower()
        records = [
            item
            for item in self._resolution_history
            if str(item.get("service", "")).lower() == service_key
            and item.get("region") == region
            and str(item.get("intent", "")).lower() == intent_key
        ]
        case_count = len(records)
        escalated = sum(1 for item in records if item.get("outcome") == "escalated")
        unresolved_rate = (escalated / case_count) if case_count else 0.0
        return {
            "service": service_key,
            "region": region,
            "intent": intent_key,
            "case_count": case_count,
            "escalated_count": escalated,
            "unresolved_rate": round(unresolved_rate, 2),
        }

    def get_policy_rules(self, intent: str) -> list[dict[str, Any]]:
        intent_key = intent.strip().lower()
        rules = [rule for rule in self._policy_rules if str(rule.get("intent", "")).lower() == intent_key]
        return sorted(rules, key=lambda r: r.get("order", 999))
