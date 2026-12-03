"""Deterministic long-only research accounting and opening-bar execution."""
from dataclasses import dataclass, field

from scripts.aegis_shadow.intelligence.lab import number


@dataclass
class Book:
    cash: float
    holdings: dict = field(default_factory=dict)
    fills: list = field(default_factory=list)

    def equity(self, marks):
        missing = self.holdings.keys() - marks.keys()
        if missing:
            raise ValueError(f"missing held price evidence: {', '.join(sorted(missing))}")
        return self.cash + sum(position["quantity"] * marks[key] for key, position in self.holdings.items())

    def exposures(self, marks):
        groups = {}
        for key, item in self.holdings.items():
            sector = item["sector"]
            groups[sector] = groups.get(sector, 0) + item["quantity"] * marks[key]
        return groups

    def execute(self, key, order, marks, session, cfg, room):
        if key not in marks or order.get("requires_exit") in self.holdings:
            return 0
        price = marks[key]
        mark_value = self.equity(marks)
        holding = self.holdings.get(key)
        quantity = holding["quantity"] if holding else 0
        cost = order["cost"] / 2
        if not number(cost) or not 0 <= cost < 1:
            raise ValueError("invalid per-side modeled execution cost")
        liquidity = order.get("liquidity")
        if not number(liquidity) or liquidity <= 0:
            return 0
        cap = min(room, liquidity * cfg["participation"])
        if order["side"] == "SELL":
            value = min(quantity * price * order["fraction"], cap)
            if value <= 0:
                return 0
            units = value / price
            fee = value * cost
            self.cash += value - fee
            holding["quantity"] -= units
            realized = value - fee - units * holding["basis"]
            if holding["quantity"] <= 1e-10:
                del self.holdings[key]
        else:
            lower, upper = order["zone"]
            if price <= order["invalidation"] or price < lower or (upper is not None and price > upper):
                return 0
            if not holding and len(self.holdings) >= cfg["max_positions"]:
                return 0
            sector = holding["sector"] if holding else order["sector"]
            desired = order["weight"] * mark_value
            sector_value = self.exposures(marks).get(sector, 0)
            # Headroom accounts for the fee reducing post-fill marked equity.
            value = min(cap, desired - quantity * price,
                        (mark_value * cfg["name_cap"] - quantity * price) / (1 + cost * cfg["name_cap"]),
                        (mark_value * cfg["sector_cap"] - sector_value) / (1 + cost * cfg["sector_cap"]),
                        (self.cash - cfg["cash_floor"] * mark_value) / (1 + cost * (1 - cfg["cash_floor"])))
            if value <= 0:
                return 0
            units = value / price
            fee = value * cost
            self.cash -= value + fee
            realized = None
            if holding:
                holding["basis"] = (quantity * holding["basis"] + value + fee) / (quantity + units)
                holding["quantity"] += units
                if order.get("completes_tranche") and holding["quantity"] * price >= desired - 1e-8:
                    holding["staged_target"] = None
            else:
                self.holdings[key] = {"quantity": units, "basis": (value + fee) / units,
                                      "entry_price": price, "entry_session": session, "peak": price, "trough": price,
                                      "stop": order["invalidation"], "target": price + 2 * order["atr"],
                                      "sector": sector, "cost": order["cost"], "liquidity": liquidity,
                                      "strategy": order.get("strategy") or "baseline", "forecast": order.get("forecast"),
                                      "selection_model": order.get("selection_model") or "baseline",
                                      "regime": order.get("regime"), "model_version": "conditional_empirical_net_return_v1",
                                      "staged_target": order.get("staged_target"), "booked": False}
            holding = self.holdings[key]
        self.fills.append({"session": session, "security_id": key, "side": order["side"], "price": price,
                           "quantity": units, "notional": value, "fees": fee, "realized_net": realized,
                           "reason": order["reason"], "strategy": holding["strategy"], "forecast": holding["forecast"],
                           "selection_model": holding.get("selection_model", "baseline"),
                           "target_weight": order.get("weight"), "entry_zone": order.get("zone"),
                           "regime": holding["regime"], "model_version": holding["model_version"],
                           "entry_price": holding["entry_price"], "close_peak": holding["peak"],
                           "close_trough": holding.get("trough", holding["entry_price"]),
                           "target_at_fill": holding["target"], "target_reached_on_close": holding.get("target_reached", False),
                           "entry_session": holding["entry_session"],
                           "entry_rationale": order.get("entry_rationale"), "entry_features": order.get("entry_features"),
                           "funding_exit": order.get("requires_exit"),
                           "sector": holding["sector"], "sector_regime": order.get("sector_regime"),
                           "stop": holding["stop"], "holdings_remaining": key in self.holdings})
        return value
