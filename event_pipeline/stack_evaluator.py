from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import time


PASS_STATES = {"support_bounce", "breakout", "breakout_retest"}
HARD_POLICY_DECISIONS = {"discard", "quarantine"}
POSITIVE_LOOKUP_LABELS = {"promote", "watch"}
NEGATIVE_LOOKUP_LABELS = {"suppress"}


class StackEvaluator:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.route_path = root / "user_data" / "signals" / "router" / "route_snapshot.json"
        self.key_levels_path = root / "user_data" / "signals" / "key_levels.json"
        self.cmc_signal_path = root / "user_data" / "signals" / "cmc_skill_signals.json"
        self.cmc_scanner_path = (
            root / "user_data" / "signals" / "cmc_skills" / "all_pairs_scanner.json"
        )
        self.fingerprint_db = root / "user_data" / "backtest_results" / "live_fingerprint_research.sqlite"
        self.output_path = root / "user_data" / "agent" / "stack_route_passports.json"

    def run(self, stacks: dict) -> dict:
        route_snapshot = self._read_json(self.route_path)
        key_levels = self._read_json(self.key_levels_path)
        cmc_signals = self._cmc_signals()
        generated_at = int(time.time())
        routes = route_snapshot.get("routes", {}) if isinstance(route_snapshot, dict) else {}
        passports = []
        for stack in stacks.get("stacks", []):
            if not isinstance(stack, dict) or not stack.get("enabled", False):
                continue
            for pair, pair_routes in sorted(routes.items()):
                passports.append(
                    self._passport(
                        stack=stack,
                        pair=pair,
                        pair_routes=pair_routes if isinstance(pair_routes, dict) else {},
                        route_timeframe=str(route_snapshot.get("timeframe", "5m")),
                        key_level=self._key_level_for_pair(key_levels, pair),
                        cmc_signals=cmc_signals,
                        generated_at=generated_at,
                    )
                )
        payload = {
            "schema_version": 1,
            "generated_at": generated_at,
            "route_generated_at": int(route_snapshot.get("generated_at", 0) or 0),
            "market_data_at": int(route_snapshot.get("market_data_at", 0) or 0),
            "timeframe": str(route_snapshot.get("timeframe", "")),
            "passport_count": len(passports),
            "action_counts": self._action_counts(passports),
            "stack_counts": self._stack_counts(passports),
            "passports": passports,
        }
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="ascii",
        )
        return payload

    def _passport(
        self,
        *,
        stack: dict,
        pair: str,
        pair_routes: dict,
        route_timeframe: str,
        key_level: dict,
        cmc_signals: dict,
        generated_at: int,
    ) -> dict:
        strategies = list(stack.get("strategies", []))
        if "RoutedEventStrategy" in strategies:
            strategies = sorted(set(strategies + list(pair_routes)))
        strategies = [strategy for strategy in strategies if strategy != "RoutedEventStrategy"]
        votes = [
            self._strategy_vote(pair, strategy, pair_routes.get(strategy, {}), route_timeframe)
            for strategy in strategies
            if strategy in pair_routes
        ]
        skill_confirmations = [
            cmc_signals[skill_id.replace("-", "_")]
            for skill_id in stack.get("skills", [])
            if skill_id.replace("-", "_") in cmc_signals
        ]
        conflicts = self._conflicts(stack, votes, key_level, skill_confirmations)
        policy = str(stack.get("conflict_policy", "consensus"))
        eligible_votes = [vote for vote in votes if vote["eligible"]]
        passed = self._passes_policy(policy, votes, eligible_votes) and not conflicts
        action = "suppress"
        if passed:
            action = "paper_candidate" if stack.get("mode") == "paper" else "live_candidate_preview"
        final_score = sum(float(vote.get("score", 0.0)) for vote in eligible_votes)
        if skill_confirmations:
            final_score += sum(float(row.get("confirmation_score", 0.0) or 0.0) for row in skill_confirmations) / len(skill_confirmations)
            final_score -= sum(float(row.get("risk_score", 0.0) or 0.0) for row in skill_confirmations) / len(skill_confirmations)
        passport_id = hashlib.sha256(
            f"{generated_at}|{stack.get('stack_id')}|{pair}|{action}".encode("ascii")
        ).hexdigest()[:20]
        return {
            "passport_id": passport_id,
            "generated_at": generated_at,
            "stack_id": stack.get("stack_id"),
            "stack_name": stack.get("name"),
            "mode": stack.get("mode"),
            "pair": pair,
            "action": action,
            "conflict_policy": policy,
            "conflicts": conflicts,
            "final_score": round(final_score, 8),
            "eligible_vote_count": len(eligible_votes),
            "vote_count": len(votes),
            "votes": votes,
            "key_level": self._key_level_summary(key_level),
            "skill_confirmations": skill_confirmations,
            "indicator_overrides": stack.get("indicator_overrides", {}),
            "execution_boundary": (
                "paper_simulation"
                if stack.get("mode") == "paper"
                else "twak_preview_only_requires_control_plane_authorization"
            ),
        }

    def _strategy_vote(self, pair: str, strategy: str, route: dict, timeframe: str) -> dict:
        lookup = self._fingerprint_lookup(pair, strategy, timeframe)
        route_action = str(route.get("action", "suppress"))
        policy_decision = str(route.get("policy_decision", "unrated"))
        matched_events = list(route.get("matched_event_names", []) or [])
        active_events = list(route.get("active_event_names", []) or [])
        price_action_occurrences = int(route.get("price_action_occurrences", 0) or 0)
        price_action_score = float(route.get("price_action_score", 0.0) or 0.0)
        final_score = float(route.get("final_score", 0.0) or 0.0)
        suppressions = []
        if route_action != "enable":
            suppressions.append(str(route.get("reason", "route_not_enabled")))
        if policy_decision in HARD_POLICY_DECISIONS:
            suppressions.append(f"policy_{policy_decision}")
        if price_action_score <= 0:
            suppressions.append("nonpositive_price_action_score")
        if price_action_occurrences < 10:
            suppressions.append("insufficient_price_action_occurrences")
        if not matched_events:
            suppressions.append("no_matched_event_names")
        if lookup.get("reaction_label") in NEGATIVE_LOOKUP_LABELS:
            suppressions.append("fingerprint_lookup_suppress")
        eligible = not suppressions
        return {
            "strategy": strategy,
            "action": route_action,
            "eligible": eligible,
            "suppressions": sorted(set(suppressions)),
            "score": round(final_score, 8),
            "context_score": float(route.get("context_score", 0.0) or 0.0),
            "price_action_score": price_action_score,
            "price_action_occurrences": price_action_occurrences,
            "confirmation_score": float(route.get("confirmation_score", 0.0) or 0.0),
            "matched_event_names": matched_events,
            "active_event_names": active_events,
            "policy_decision": policy_decision,
            "route_reason": str(route.get("reason", "")),
            "fingerprint_lookup": lookup,
        }

    def _conflicts(
        self,
        stack: dict,
        votes: list[dict],
        key_level: dict,
        skill_confirmations: list[dict],
    ) -> list[str]:
        conflicts = []
        if not votes:
            conflicts.append("no_strategy_votes")
        if not any(vote["eligible"] for vote in votes):
            conflicts.append("no_eligible_strategy_votes")
        confirmation = key_level.get("confirmation", {}) if isinstance(key_level, dict) else {}
        if not (
            confirmation.get("confirmed")
            and confirmation.get("direction") == "long"
            and confirmation.get("state") in PASS_STATES
        ):
            conflicts.append("key_level_unconfirmed")
        for vote in votes:
            if vote["fingerprint_lookup"].get("reaction_label") == "thin":
                conflicts.append("thin_fingerprint_lookup")
                break
        indicator_conflicts = self._indicator_conflicts(
            stack.get("indicator_overrides", {}),
            votes,
        )
        conflicts.extend(indicator_conflicts)
        if any(float(row.get("risk_score", 0.0) or 0.0) >= 0.75 for row in skill_confirmations):
            conflicts.append("high_skill_risk_score")
        return sorted(set(conflicts))

    def _indicator_conflicts(self, overrides: dict, votes: list[dict]) -> list[str]:
        conflicts = []
        event_names = {
            self._normalize_token(event)
            for vote in votes
            for event in vote.get("matched_event_names", []) + vote.get("active_event_names", [])
        }
        for name, settings in (overrides or {}).items():
            if settings.get("enabled") is False:
                continue
            token = self._normalize_token(name)
            if not any(token in event or event in token for event in event_names):
                conflicts.append(f"indicator_override_unconfirmed:{name}")
        return conflicts

    @staticmethod
    def _passes_policy(policy: str, votes: list[dict], eligible_votes: list[dict]) -> bool:
        if not votes or not eligible_votes:
            return False
        if policy == "any_confirmed":
            return True
        if policy == "ranked":
            return max(float(vote.get("score", 0.0)) for vote in eligible_votes) > 0
        if len(votes) == 1:
            return len(eligible_votes) == 1
        return len(eligible_votes) >= 2 and len(eligible_votes) >= max(1, len(votes) // 2)

    def _fingerprint_lookup(self, pair: str, strategy: str, timeframe: str) -> dict:
        if not self.fingerprint_db.exists():
            return {}
        query = """
            SELECT reaction_label, rank_score, weighted_score, avg_winrate_12,
                   total_occurrences, top_indicator_events
            FROM live_fingerprint_lookup
            WHERE pair = ? AND strategy_name = ? AND (? = '' OR timeframe = ?)
            ORDER BY
              CASE reaction_label
                WHEN 'promote' THEN 0
                WHEN 'watch' THEN 1
                WHEN 'suppress' THEN 2
                ELSE 3
              END,
              rank_score DESC
            LIMIT 1
        """
        try:
            with sqlite3.connect(self.fingerprint_db) as connection:
                connection.row_factory = sqlite3.Row
                row = connection.execute(query, (pair, strategy, timeframe, timeframe)).fetchone()
        except sqlite3.Error:
            return {}
        if row is None:
            return {}
        return {
            "reaction_label": row["reaction_label"],
            "rank_score": float(row["rank_score"] or 0.0),
            "weighted_score": float(row["weighted_score"] or 0.0),
            "avg_winrate_12": float(row["avg_winrate_12"] or 0.0),
            "total_occurrences": int(row["total_occurrences"] or 0),
            "top_indicator_events": [
                item for item in str(row["top_indicator_events"] or "").split(",") if item
            ],
            "positive_lookup": row["reaction_label"] in POSITIVE_LOOKUP_LABELS,
        }

    def _cmc_signals(self) -> dict:
        payload = self._read_json(self.cmc_signal_path)
        signals = {
            str(row.get("skill", "")): row
            for row in payload.get("signals", [])
            if isinstance(row, dict) and row.get("skill")
        }
        scanner = self._read_json(self.cmc_scanner_path)
        if scanner.get("skill"):
            signals[str(scanner["skill"])] = scanner
        return signals

    @staticmethod
    def _key_level_for_pair(payload: dict, pair: str) -> dict:
        for row in payload.get("pairs", []) if isinstance(payload, dict) else []:
            if row.get("pair") == pair:
                return row
        return {}

    @staticmethod
    def _key_level_summary(row: dict) -> dict:
        confirmation = row.get("confirmation", {}) if isinstance(row, dict) else {}
        return {
            "confirmed": bool(confirmation.get("confirmed", False)),
            "direction": confirmation.get("direction"),
            "state": confirmation.get("state"),
            "conviction": float(confirmation.get("conviction", 0.0) or 0.0),
            "current_price": row.get("current_price") if isinstance(row, dict) else None,
            "level_count": int(row.get("level_count", 0) or 0) if isinstance(row, dict) else 0,
            "market_data_at": int(row.get("market_data_at", 0) or 0) if isinstance(row, dict) else 0,
        }

    @staticmethod
    def _action_counts(passports: list[dict]) -> dict:
        counts: dict[str, int] = {}
        for passport in passports:
            action = str(passport.get("action", "unknown"))
            counts[action] = counts.get(action, 0) + 1
        return counts

    @staticmethod
    def _stack_counts(passports: list[dict]) -> dict:
        counts: dict[str, dict] = {}
        for passport in passports:
            stack_id = str(passport.get("stack_id", "unknown"))
            action = str(passport.get("action", "unknown"))
            counts.setdefault(stack_id, {})[action] = counts.setdefault(stack_id, {}).get(action, 0) + 1
        return counts

    @staticmethod
    def _normalize_token(value: str) -> str:
        return "".join(character for character in str(value).lower() if character.isalnum())

    @staticmethod
    def _read_json(path: Path) -> dict:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return payload if isinstance(payload, dict) else {}

