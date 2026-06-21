from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time

import pandas as pd

from event_pipeline.db import build_storage_backend
from event_pipeline.enrichment import JsonlConfirmationProvider, empty_confirmations
from event_pipeline.providers.base import IngestionProvider
from event_pipeline.providers.registry import build_provider
from event_pipeline.workers.event_ingestion import EventIngestionWorker
from event_pipeline.workers.fingerprint import PairEventFingerprintWorker, StrategyFingerprintWorker
from event_pipeline.workers.strategy_mapping import CurrentStrategyMapWorker, DynamicStrategyRouterWorker
from event_pipeline.trade_intents import (
    TradeIntent,
    build_trade_intents,
    load_competition_config,
)
from event_pipeline.skill_flow_policy import apply_skill_flow_policy
from event_pipeline.strategy_policy import load_strategy_policy


EVENT_COLUMNS = (
    "event_vwap_reclaim",
    "event_vwap_loss",
    "event_rsi_reclaim_30",
    "event_rsi_reclaim_50",
    "event_macd_bull_cross",
    "event_macd_bear_cross",
    "event_volume_impulse",
    "event_range_expansion",
    "event_range_breakout",
    "event_range_breakdown",
    "event_failed_range_breakdown_reclaim",
    "event_failed_range_breakout_rejection",
    "event_squeeze",
    "event_squeeze_release",
    "event_ema_bull_stack",
    "event_ema_bear_stack",
    "event_high_24h_break",
    "event_high_7d_break",
    "event_low_24h_reclaim",
    "event_pivot_reclaim",
    "event_failed_breakdown_reclaim",
    "event_bb_lower_reclaim",
    "rsi_40_reclaim",
    "vwap_touch",
    "ema_21_touch",
    "ema_50_reclaim",
    "sma_20_touch",
    "sma_50_reclaim",
)


class EventResearchPipeline:
    def __init__(
        self,
        data_dir: Path,
        database_url: str | None,
        output_dir: Path,
        provider_names: tuple[str, ...] = ("feather_ohlcv",),
        confirmation_file: Path | None = None,
        strategy_policy_file: Path | None = None,
        market_frame_rows: int | None = None,
        trade_intent_config: dict | None = None,
        competition_config_file: Path | None = None,
        market_data_max_age_seconds: int = 1800,
        skill_flow_file: Path | None = None,
        skill_registry_file: Path | None = None,
        router_profiles_file: Path | None = None,
        router_policy_proposals_file: Path | None = None,
        control_state_file: Path | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.database_url = database_url
        self.output_dir = output_dir
        self.providers: tuple[IngestionProvider, ...] = tuple(
            build_provider(
                name,
                data_dir=self.data_dir,
                max_rows=market_frame_rows,
            )
            for name in provider_names
        )
        self.ingestion_worker = EventIngestionWorker(EVENT_COLUMNS)
        self.pair_event_worker = PairEventFingerprintWorker()
        self.strategy_fingerprint_worker = StrategyFingerprintWorker()
        self.current_map_worker = CurrentStrategyMapWorker()
        self.dynamic_router_worker = DynamicStrategyRouterWorker()
        self.confirmation_provider = (
            JsonlConfirmationProvider(confirmation_file) if confirmation_file is not None else None
        )
        self.strategy_policy_file = strategy_policy_file
        self.trade_intent_config = trade_intent_config or {}
        self.competition_config = load_competition_config(competition_config_file)
        self.market_data_max_age_seconds = market_data_max_age_seconds
        self.skill_flow_file = skill_flow_file
        self.skill_registry_file = skill_registry_file
        self.router_profiles_file = router_profiles_file
        self.router_policy_proposals_file = router_policy_proposals_file
        self.control_state_file = control_state_file
        self.storage = build_storage_backend(database_url) if database_url else None

    def run(
        self,
        timeframe: str = "5m",
        pair_limit: int | None = None,
        pairs: set[str] | None = None,
    ) -> dict[str, Path]:
        if self.storage is None:
            raise RuntimeError("research pipeline requires a storage backend")
        frames = self._load_market_frames(timeframe=timeframe, pair_limit=pair_limit)
        if pairs:
            frames = {pair: frame for pair, frame in frames.items() if pair in pairs}
        if not frames:
            raise ValueError("no market frames matched the requested pairs")
        occurrences = pd.concat(
            [self.ingestion_worker.run(pair, timeframe, frame) for pair, frame in frames.items()],
            ignore_index=True,
        )
        pair_event_fingerprints = self.pair_event_worker.run(occurrences)
        regime_event_fingerprints = self.pair_event_worker.run_by_regime(occurrences)
        strategy_fingerprints = self.strategy_fingerprint_worker.run(pair_event_fingerprints)
        strategy_regime_fingerprints = self.strategy_fingerprint_worker.run_by_regime(regime_event_fingerprints)
        current_strategy_map = self.current_map_worker.run(frames, pair_event_fingerprints, timeframe)
        confirmations = (
            self.confirmation_provider.load()
            if self.confirmation_provider is not None
            else empty_confirmations()
        )
        strategy_policy = self._load_strategy_policy()
        routed_strategy_map = self.dynamic_router_worker.run(
            frames,
            strategy_regime_fingerprints,
            regime_event_fingerprints,
            confirmations,
            timeframe,
            strategy_policy,
        )
        routed_strategy_map = self._apply_skill_flow_policy(routed_strategy_map)
        market_data_at = min(
            int(pd.Timestamp(frame["date"].iloc[-1]).timestamp())
            for frame in frames.values()
        )
        return self._persist_outputs(
            occurrences,
            pair_event_fingerprints,
            regime_event_fingerprints,
            strategy_fingerprints,
            strategy_regime_fingerprints,
            current_strategy_map,
            confirmations,
            routed_strategy_map,
            market_data_at,
        )

    def route_latest(
        self,
        fingerprint_dir: Path,
        timeframe: str = "5m",
        pair_limit: int | None = None,
        pairs: set[str] | None = None,
    ) -> dict[str, Path]:
        frames = self._load_market_frames(timeframe=timeframe, pair_limit=pair_limit)
        if pairs:
            frames = {pair: frame for pair, frame in frames.items() if pair in pairs}
        if not frames:
            raise ValueError("no market frames matched the requested pairs")

        regime_event_fingerprints = pd.read_csv(
            fingerprint_dir / "regime_event_fingerprints.csv"
        )
        strategy_regime_fingerprints = pd.read_csv(
            fingerprint_dir / "strategy_regime_fingerprints.csv"
        )
        confirmations = (
            self.confirmation_provider.load()
            if self.confirmation_provider is not None
            else empty_confirmations()
        )
        routed_strategy_map = self.dynamic_router_worker.run(
            frames,
            strategy_regime_fingerprints,
            regime_event_fingerprints,
            confirmations,
            timeframe,
            self._load_strategy_policy(),
        )
        routed_strategy_map = self._apply_skill_flow_policy(routed_strategy_map)
        market_data_at = min(
            int(pd.Timestamp(frame["date"].iloc[-1]).timestamp())
            for frame in frames.values()
        )
        return self._persist_route_outputs(
            confirmations,
            routed_strategy_map,
            market_data_at,
        )

    def _load_strategy_policy(self) -> dict[str, dict]:
        return load_strategy_policy(self.strategy_policy_file)

    def _apply_skill_flow_policy(self, routed_strategy_map: pd.DataFrame) -> pd.DataFrame:
        return apply_skill_flow_policy(
            routed_strategy_map,
            skill_flow_file=self.skill_flow_file,
            skill_registry_file=self.skill_registry_file,
            router_profiles_file=self.router_profiles_file,
            router_policy_proposals_file=self.router_policy_proposals_file,
        )

    def _load_market_frames(self, timeframe: str, pair_limit: int | None) -> dict[str, pd.DataFrame]:
        frames: dict[str, pd.DataFrame] = {}
        for provider in self.providers:
            provider_frames = provider.load_frames(timeframe=timeframe, pair_limit=pair_limit)
            for pair, frame in provider_frames.items():
                enriched = self._add_strategy_specific_events(frame.copy())
                enriched["pair"] = pair
                enriched["timeframe"] = timeframe
                frames[pair] = enriched
        return frames

    def _add_strategy_specific_events(self, frame: pd.DataFrame) -> pd.DataFrame:
        shifted_close = frame["close"].shift(288)
        frame["pivot_24h"] = (frame["high_24h"] + frame["low_24h"] + shifted_close) / 3.0
        frame["event_pivot_reclaim"] = (
            (frame["close"].shift(1) <= frame["pivot_24h"].shift(1))
            & (frame["close"] > frame["pivot_24h"])
        )
        frame["event_failed_breakdown_reclaim"] = (
            (frame["low"] < frame["low_24h"])
            & (frame["close"] > frame["low_24h"])
            & (frame["rsi"] > frame["rsi"].shift(1))
        )
        frame["event_bb_lower_reclaim"] = (
            (frame["close"].shift(1) <= frame["bb_lower"].shift(1))
            & (frame["close"] > frame["bb_lower"])
        )
        frame["rsi_40_reclaim"] = (frame["rsi"].shift(1) <= 40) & (frame["rsi"] > 40)
        frame["vwap_touch"] = (
            (frame["low"] <= frame["rolling_vwap"] * 1.003)
            & (frame["low"].shift(1) > frame["rolling_vwap"].shift(1) * 1.003)
            & (frame["close"] > frame["rolling_vwap"])
        )
        frame["ema_21_touch"] = (
            (frame["low"] <= frame["ema_21"] * 1.006)
            & (frame["low"].shift(1) > frame["ema_21"].shift(1) * 1.006)
            & (frame["close"] > frame["ema_21"])
        )
        frame["ema_50_reclaim"] = (
            (frame["close"].shift(1) <= frame["ema_50"].shift(1))
            & (frame["close"] > frame["ema_50"])
        )
        frame["sma_20"] = frame["close"].rolling(20, min_periods=20).mean()
        frame["sma_50"] = frame["close"].rolling(50, min_periods=50).mean()
        frame["sma_20_touch"] = (
            (frame["low"] <= frame["sma_20"] * 1.006)
            & (frame["low"].shift(1) > frame["sma_20"].shift(1) * 1.006)
            & (frame["close"] > frame["sma_20"])
        )
        frame["sma_50_reclaim"] = (
            (frame["close"].shift(1) <= frame["sma_50"].shift(1))
            & (frame["close"] > frame["sma_50"])
        )
        return frame

    def _persist_outputs(
        self,
        occurrences: pd.DataFrame,
        pair_event_fingerprints: pd.DataFrame,
        regime_event_fingerprints: pd.DataFrame,
        strategy_fingerprints: pd.DataFrame,
        strategy_regime_fingerprints: pd.DataFrame,
        current_strategy_map: pd.DataFrame,
        confirmations: pd.DataFrame,
        routed_strategy_map: pd.DataFrame,
        market_data_at: int,
    ) -> dict[str, Path]:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.storage.replace_table("event_occurrences", occurrences)
        self.storage.replace_table("pair_event_fingerprints", pair_event_fingerprints)
        self.storage.replace_table("regime_event_fingerprints", regime_event_fingerprints)
        self.storage.replace_table("strategy_fingerprints", strategy_fingerprints)
        self.storage.replace_table("strategy_regime_fingerprints", strategy_regime_fingerprints)
        self.storage.replace_table("current_strategy_map", current_strategy_map)
        self.storage.replace_table("market_confirmations", confirmations)
        self.storage.replace_table("routed_strategy_map", routed_strategy_map)

        outputs = {
            "event_occurrences_csv": self.output_dir / "event_occurrences.csv",
            "pair_event_fingerprints_csv": self.output_dir / "pair_event_fingerprints.csv",
            "regime_event_fingerprints_csv": self.output_dir / "regime_event_fingerprints.csv",
            "strategy_fingerprints_csv": self.output_dir / "strategy_fingerprints.csv",
            "strategy_regime_fingerprints_csv": self.output_dir / "strategy_regime_fingerprints.csv",
            "current_strategy_map_csv": self.output_dir / "current_strategy_map.csv",
            "current_strategy_map_md": self.output_dir / "current_strategy_map.md",
            "strategy_regime_map_md": self.output_dir / "strategy_regime_map.md",
            "market_confirmations_csv": self.output_dir / "market_confirmations.csv",
            "routed_strategy_map_csv": self.output_dir / "routed_strategy_map.csv",
            "routed_strategy_map_md": self.output_dir / "routed_strategy_map.md",
            "route_snapshot_json": self.output_dir / "route_snapshot.json",
            "trade_intents_jsonl": self.output_dir / "trade_intents.jsonl",
            "trade_intents_md": self.output_dir / "trade_intents.md",
        }
        occurrences.to_csv(outputs["event_occurrences_csv"], index=False)
        pair_event_fingerprints.sort_values(["pair", "score"], ascending=[True, False]).to_csv(
            outputs["pair_event_fingerprints_csv"], index=False
        )
        regime_event_fingerprints.sort_values(["pair", "score"], ascending=[True, False]).to_csv(
            outputs["regime_event_fingerprints_csv"], index=False
        )
        strategy_fingerprints.sort_values(["pair", "weighted_score"], ascending=[True, False]).to_csv(
            outputs["strategy_fingerprints_csv"], index=False
        )
        strategy_regime_fingerprints.sort_values(["weighted_score"], ascending=False).to_csv(
            outputs["strategy_regime_fingerprints_csv"], index=False
        )
        current_strategy_map.to_csv(outputs["current_strategy_map_csv"], index=False)
        confirmations.to_csv(outputs["market_confirmations_csv"], index=False)
        routed_strategy_map.to_csv(outputs["routed_strategy_map_csv"], index=False)
        self._write_current_map_markdown(current_strategy_map, outputs["current_strategy_map_md"])
        self._write_strategy_regime_markdown(
            strategy_regime_fingerprints,
            outputs["strategy_regime_map_md"],
        )
        self._write_routed_map_markdown(routed_strategy_map, outputs["routed_strategy_map_md"])
        generated_at = int(time.time())
        trade_intents = self._build_fresh_trade_intents(
            routed_strategy_map,
            confirmations,
            market_data_at,
            generated_at,
        )
        self._write_trade_intents(outputs["trade_intents_jsonl"], trade_intents)
        self._write_trade_intents_markdown(outputs["trade_intents_md"], trade_intents)
        self._write_route_snapshot(
            routed_strategy_map,
            outputs["route_snapshot_json"],
            market_data_at,
            generated_at,
            trade_intents,
        )
        return outputs

    def _persist_route_outputs(
        self,
        confirmations: pd.DataFrame,
        routed_strategy_map: pd.DataFrame,
        market_data_at: int,
    ) -> dict[str, Path]:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        outputs = {
            "market_confirmations_csv": self.output_dir / "market_confirmations.csv",
            "routed_strategy_map_csv": self.output_dir / "routed_strategy_map.csv",
            "routed_strategy_map_md": self.output_dir / "routed_strategy_map.md",
            "route_snapshot_json": self.output_dir / "route_snapshot.json",
            "trade_intents_jsonl": self.output_dir / "trade_intents.jsonl",
            "trade_intents_md": self.output_dir / "trade_intents.md",
        }
        confirmations.to_csv(outputs["market_confirmations_csv"], index=False)
        routed_strategy_map.to_csv(outputs["routed_strategy_map_csv"], index=False)
        self._write_routed_map_markdown(
            routed_strategy_map,
            outputs["routed_strategy_map_md"],
        )
        generated_at = int(time.time())
        trade_intents = self._build_fresh_trade_intents(
            routed_strategy_map,
            confirmations,
            market_data_at,
            generated_at,
        )
        self._write_trade_intents(outputs["trade_intents_jsonl"], trade_intents)
        self._write_trade_intents_markdown(outputs["trade_intents_md"], trade_intents)
        self._write_route_snapshot(
            routed_strategy_map,
            outputs["route_snapshot_json"],
            market_data_at,
            generated_at,
            trade_intents,
        )
        return outputs

    def _build_fresh_trade_intents(
        self,
        routed_strategy_map: pd.DataFrame,
        confirmations: pd.DataFrame,
        market_data_at: int,
        generated_at: int,
    ) -> list[TradeIntent]:
        if (
            market_data_at <= 0
            or generated_at - market_data_at > self.market_data_max_age_seconds
        ):
            return []
        gated_config = self._risk_gated_trade_intent_config()
        if gated_config is None:
            return []
        return build_trade_intents(
            routed_strategy_map,
            confirmations,
            market_data_at=market_data_at,
            generated_at=generated_at,
            config=gated_config,
            competition_config=self.competition_config,
        )

    def _risk_gated_trade_intent_config(self) -> dict | None:
        config = json.loads(json.dumps(self.trade_intent_config))
        settings = config.setdefault("trade_intents", {})
        mode = str(settings.get("mode", "paper")).lower()
        control_state = self._read_json(self.control_state_file)
        risk = control_state.get("risk", {}) if isinstance(control_state, dict) else {}
        configured_slippage = int(settings.get("max_slippage_bps", 50) or 50)
        risk_slippage = int(risk.get("max_slippage_bps", configured_slippage) or configured_slippage)
        settings["max_slippage_bps"] = min(configured_slippage, risk_slippage)
        gate = {
            "stage": "risk_gate",
            "mode": mode,
            "status": "passed",
            "checks": ["market_freshness", "skill_flow", "route_policy", "risk_state"],
        }
        if mode == "live":
            failures = []
            if not control_state:
                failures.append("missing_control_state")
            if control_state.get("emergency_stop", True):
                failures.append("emergency_stop_active")
            if not control_state.get("live_execution_authorized", False):
                failures.append("live_execution_not_authorized")
            if str(control_state.get("autonomy_level", "observe")).lower() != "execute":
                failures.append("autonomy_not_execute")
            if str(control_state.get("execution_provider", "")) != "twak":
                failures.append("execution_provider_not_twak")
            if str(control_state.get("chain", "")) != str(settings.get("chain", "bsc")):
                failures.append("control_chain_mismatch")
            if failures:
                return None
            gate["checks"].extend(
                [
                    "emergency_stop_clear",
                    "live_execution_authorized",
                    "autonomy_execute",
                    "twak_execution_provider",
                ]
            )
        config["_risk_gate"] = gate
        return config

    def _write_route_snapshot(
        self,
        routed_map: pd.DataFrame,
        path: Path,
        market_data_at: int,
        generated_at: int | None = None,
        trade_intents: list[TradeIntent] | None = None,
    ) -> None:
        routes: dict[str, dict[str, dict]] = {}
        for row in routed_map.to_dict(orient="records"):
            pair = str(row["pair"])
            strategy = str(row["strategy_name"])
            routes.setdefault(pair, {})[strategy] = {
                "action": str(row["route_action"]),
                "reason": str(row["route_reason"]),
                "final_score": float(row["final_score"]),
                "context_score": float(row["context_score"]),
                "price_action_score": float(row["price_action_score"]),
                "confirmation_score": float(row["confirmation_score"]),
                "active_events": int(row["active_events"]),
                "active_event_names": [
                    name for name in str(row["active_event_names"]).split(",") if name
                ],
                "matched_event_names": [
                    name for name in str(row["matched_event_names"]).split(",") if name
                ],
                "price_action_occurrences": int(row["price_action_occurrences"]),
                "policy_decision": str(row["policy_decision"]),
                "policy_total_profit": float(row["policy_total_profit"]),
                "policy_total_trades": int(row["policy_total_trades"]),
                "skill_flow_mode": str(row.get("skill_flow_mode", "")),
                "skill_flow_stage": str(row.get("skill_flow_stage", "")),
                "skill_flow_rank": int(row.get("skill_flow_rank", 0) or 0),
                "skill_flow_profile": str(row.get("skill_flow_profile", "")),
                "skill_flow_reason": str(row.get("skill_flow_reason", "")),
                "skill_flow_entry_stage": bool(row.get("skill_flow_entry_stage", False)),
            }
        payload = {
            "generated_at": generated_at if generated_at is not None else int(time.time()),
            "market_data_at": market_data_at,
            "timeframe": str(routed_map["timeframe"].iloc[0]) if not routed_map.empty else "unknown",
            "trade_intent_count": len(trade_intents or []),
            "routes": routes,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="ascii",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump(payload, handle, separators=(",", ":"), sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary_path.replace(path)

    def _write_trade_intents(self, path: Path, trade_intents: list[TradeIntent]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="ascii",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            for intent in trade_intents:
                json.dump(intent.to_dict(), handle, separators=(",", ":"), sort_keys=True)
                handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary_path.replace(path)

    def _write_trade_intents_markdown(
        self,
        path: Path,
        trade_intents: list[TradeIntent],
    ) -> None:
        header = [
            "# Trade Intents",
            "",
            "| Pair | Strategy | Side | Chain | Mode | Score | Risk | Max notional | Contract |",
            "| --- | --- | --- | --- | --- | ---: | ---: | ---: | --- |",
        ]
        lines = header + [
            (
                f"| {intent.pair} | {intent.strategy_name} | {intent.side} | "
                f"{intent.chain} | {intent.mode} | {intent.final_score:.6f} | "
                f"{intent.risk_score:.4f} | {intent.max_notional_usd:.2f} | "
                f"{intent.token_contract or '-'} |"
            )
            for intent in trade_intents
        ]
        path.write_text("\n".join(lines) + "\n", encoding="ascii")

    def _write_current_map_markdown(self, current_map: pd.DataFrame, path: Path) -> None:
        top_rows = current_map.groupby("pair", as_index=False).head(3)
        header = [
            "# Current Strategy Map",
            "",
            "| Pair | Strategy | Live score | Active events | Supporting events |",
            "| --- | --- | ---: | ---: | ---: |",
        ]
        lines = header + [
            f"| {row.pair} | {row.strategy_name} | {row.live_score:.6f} | {row.active_events} | {row.supporting_events} |"
            for row in top_rows.itertuples(index=False)
        ]
        path.write_text("\n".join(lines) + "\n", encoding="ascii")

    def _write_routed_map_markdown(self, routed_map: pd.DataFrame, path: Path) -> None:
        selected = routed_map[
            routed_map["route_action"].isin(["enable", "watch"])
        ].sort_values(["pair", "route_action", "final_score"], ascending=[True, True, False])
        header = [
            "# Dynamic Strategy Routes",
            "",
            "| Pair | Strategy | Action | Reason | Policy | Context | Price action | Confirmation | Final | Matched events | Samples | Cycle | Trend | Harmonic |",
            "| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- | ---: | --- | --- | --- |",
        ]
        lines = header + [
            (
                f"| {row.pair} | {row.strategy_name} | {row.route_action} | {row.route_reason} | "
                f"{row.policy_decision} | {row.context_score:.6f} | {row.price_action_score:.6f} | "
                f"{row.confirmation_score:.4f} | {row.final_score:.6f} | "
                f"{row.matched_event_names or '-'} | {row.price_action_occurrences} | "
                f"{row.cycle_context} | {row.trending_identifier} | {row.harmonic_context} |"
            )
            for row in selected.itertuples(index=False)
        ]
        path.write_text("\n".join(lines) + "\n", encoding="ascii")

    def _write_strategy_regime_markdown(self, regime_map: pd.DataFrame, path: Path) -> None:
        filtered = regime_map[regime_map["total_occurrences"] >= 50].sort_values(
            ["weighted_score", "total_occurrences"],
            ascending=[False, False],
        ).head(40)
        header = [
            "# Strategy Regime Map",
            "",
            "| Strategy | Pair | Cycle | Cycle context | Trend | Volatility | Volume | Regression | Harmonic context | Score | Events | Occurrences |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | ---: | ---: | ---: |",
        ]
        lines = header + [
            (
                f"| {row.strategy_name} | {row.pair} | {row.cycle_phase} | {row.cycle_context} | {row.trending_identifier} | "
                f"{row.volatility_regime} | {row.volume_regime} | {row.regression_trend} | {row.harmonic_context} | "
                f"{row.weighted_score:.6f} | "
                f"{row.supporting_events} | {row.total_occurrences} |"
            )
            for row in filtered.itertuples(index=False)
        ]
        path.write_text("\n".join(lines) + "\n", encoding="ascii")

    @staticmethod
    def _read_json(path: Path | None):
        if path is None:
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
