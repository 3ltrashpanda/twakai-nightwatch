"""
Portfolio controller and daily qualification tracker.

Reads live wallet state from the TWAK CLI and tracks:
- current wallet value in USD
- reserve floor enforcement ($1.00 minimum by default)
- daily trade count toward competition qualification target
- hourly portfolio snapshots
- drawdown from peak

This module does not place trades. It is a read-only monitor that
feeds the dashboard and risk gate.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from control_plane.twak_adapter import TwakAdapter


@dataclass
class PortfolioSnapshot:
    snapshot_id: str
    created_at: int
    wallet_value_usd: float
    reserve_floor_usd: float
    reserve_ok: bool
    daily_trade_count: int
    daily_trade_target: int
    daily_target_met: bool
    drawdown_from_peak_pct: float
    peak_value_usd: float
    realized_pnl_today_usd: float
    open_positions: int
    source: str = "twak"  # twak | cached | unavailable

    def to_dict(self) -> dict:
        return asdict(self)


class PortfolioController:
    """
    Reads wallet state from TWAK and tracks daily competition progress.

    Snapshots are stored in user_data/agent/portfolio_snapshots.jsonl.
    Settled trades are appended to user_data/agent/settled_trades.jsonl.
    """

    def __init__(self, root: Path, *, reserve_floor_usd: float = 1.00) -> None:
        self.root = root
        self.agent_dir = root / "user_data" / "agent"
        self.snapshots_path = self.agent_dir / "portfolio_snapshots.jsonl"
        self.settled_trades_path = self.agent_dir / "settled_trades.jsonl"
        self.reserve_floor_usd = reserve_floor_usd
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self._twak = TwakAdapter(root)

    # ------------------------------------------------------------------
    # Live portfolio value
    # ------------------------------------------------------------------

    def wallet_value_usd(self) -> float:
        """Return current total wallet value in USD from TWAK, or 0.0 on error."""
        return self._twak.portfolio_value_usd()

    def reserve_ok(self, proposed_outflow_usd: float = 0.0) -> bool:
        """Return True if wallet value minus proposed outflow >= reserve floor."""
        value = self.wallet_value_usd()
        return value - proposed_outflow_usd >= self.reserve_floor_usd

    # ------------------------------------------------------------------
    # Daily trade qualification
    # ------------------------------------------------------------------

    def daily_trade_count(self) -> int:
        today = datetime.now(timezone.utc).date()
        count = 0
        for rec in self._read_jsonl(self.settled_trades_path):
            ts = int(rec.get("settled_at", 0))
            if datetime.fromtimestamp(ts, timezone.utc).date() == today:
                count += 1
        return count

    def record_settled_trade(
        self,
        *,
        tx_hash: str,
        pair: str,
        side: str,
        notional_usd: float,
        realized_pnl_usd: float,
        decision_id: str = "",
        position_id: str = "",
    ) -> dict:
        """Record a settled (BSC-verified) trade for daily qualification tracking."""
        import hashlib, uuid as _uuid
        now = int(time.time())
        trade_id = hashlib.sha256(
            f"{now}|{tx_hash}|{pair}|{_uuid.uuid4()}".encode()
        ).hexdigest()[:24]
        record = {
            "trade_id": trade_id,
            "tx_hash": tx_hash,
            "pair": pair,
            "side": side,
            "notional_usd": round(float(notional_usd), 6),
            "realized_pnl_usd": round(float(realized_pnl_usd), 6),
            "decision_id": decision_id,
            "position_id": position_id,
            "settled_at": now,
        }
        with self.settled_trades_path.open("a", encoding="ascii") as f:
            f.write(json.dumps(record, separators=(",", ":"), sort_keys=True))
            f.write("\n")
        return record

    def settled_trades(self, *, limit: int = 100) -> list[dict]:
        records = self._read_jsonl(self.settled_trades_path)
        return records[-limit:][::-1]

    def realized_pnl_today_usd(self) -> float:
        today = datetime.now(timezone.utc).date()
        total = 0.0
        for rec in self._read_jsonl(self.settled_trades_path):
            ts = int(rec.get("settled_at", 0))
            if datetime.fromtimestamp(ts, timezone.utc).date() == today:
                total += float(rec.get("realized_pnl_usd", 0.0))
        return round(total, 6)

    # ------------------------------------------------------------------
    # Drawdown tracking
    # ------------------------------------------------------------------

    def peak_value_usd(self) -> float:
        """Return the all-time peak portfolio value from snapshots."""
        peak = 0.0
        for snap in self._read_jsonl(self.snapshots_path):
            v = float(snap.get("wallet_value_usd", 0.0))
            if v > peak:
                peak = v
        return peak

    def drawdown_from_peak_pct(self, current_value: float) -> float:
        peak = self.peak_value_usd()
        if peak <= 0:
            return 0.0
        if current_value >= peak:
            return 0.0
        return round((peak - current_value) / peak * 100.0, 4)

    # ------------------------------------------------------------------
    # Snapshot
    # ------------------------------------------------------------------

    def snapshot(self, *, daily_trade_target: int = 1) -> PortfolioSnapshot:
        """Take a portfolio snapshot and append it to the log."""
        import hashlib, uuid as _uuid
        now = int(time.time())
        snap_id = hashlib.sha256(f"{now}|{_uuid.uuid4()}".encode()).hexdigest()[:16]

        wallet_value = self.wallet_value_usd()
        source = "twak" if wallet_value > 0 else "unavailable"
        peak = self.peak_value_usd()
        if wallet_value > peak:
            peak = wallet_value  # update peak immediately

        daily_count = self.daily_trade_count()
        snap = PortfolioSnapshot(
            snapshot_id=snap_id,
            created_at=now,
            wallet_value_usd=wallet_value,
            reserve_floor_usd=self.reserve_floor_usd,
            reserve_ok=wallet_value >= self.reserve_floor_usd,
            daily_trade_count=daily_count,
            daily_trade_target=daily_trade_target,
            daily_target_met=daily_count >= daily_trade_target,
            drawdown_from_peak_pct=self.drawdown_from_peak_pct(wallet_value),
            peak_value_usd=peak,
            realized_pnl_today_usd=self.realized_pnl_today_usd(),
            open_positions=0,  # filled in by caller if available
            source=source,
        )
        d = snap.to_dict()
        with self.snapshots_path.open("a", encoding="ascii") as f:
            f.write(json.dumps(d, separators=(",", ":"), sort_keys=True))
            f.write("\n")
        return snap

    def recent_snapshots(self, *, limit: int = 24) -> list[dict]:
        records = self._read_jsonl(self.snapshots_path)
        return records[-limit:][::-1]

    def current_status(self, *, daily_trade_target: int = 1) -> dict:
        """Return current portfolio status without writing a snapshot."""
        wallet_value = self.wallet_value_usd()
        daily_count = self.daily_trade_count()
        return {
            "wallet_value_usd": wallet_value,
            "reserve_floor_usd": self.reserve_floor_usd,
            "reserve_ok": wallet_value >= self.reserve_floor_usd,
            "daily_trade_count": daily_count,
            "daily_trade_target": daily_trade_target,
            "daily_target_met": daily_count >= daily_trade_target,
            "drawdown_from_peak_pct": self.drawdown_from_peak_pct(wallet_value),
            "peak_value_usd": self.peak_value_usd(),
            "realized_pnl_today_usd": self.realized_pnl_today_usd(),
            "checked_at": int(time.time()),
        }

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict]:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        rows = []
        for line in lines:
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return rows
