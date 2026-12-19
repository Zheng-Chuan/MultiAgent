"""敞口计算.

说明:
- 只包含纯计算逻辑
- 不涉及 IO, 便于单测
"""

from __future__ import annotations

from math import isfinite
from typing import Any, Optional


def to_float(value: Any) -> Optional[float]:
    """
    将任意输入安全转换为 float.
    如果转换失败或为 None, 返回 None.
    """
    # 将输入尽量转换为浮点数
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if isfinite(number) else None
    except Exception:  # pylint: disable=broad-except
        return None


def position_value(position: dict[str, Any], snapshot: dict[str, Any]) -> tuple[float | None, str | None]:
    """Prices are in local currency. FX is USD per unit of local currency."""
    security = position.get("security_id")
    currency = position.get("currency")
    quantity = to_float(position.get("quantity"))
    if not security or not currency or quantity is None:
        return None, "invalid_position"
    prices = snapshot.get("prices")
    rates = snapshot.get("fx_rates")
    price = prices.get(security) if isinstance(prices, dict) else None
    if isinstance(price, dict):
        price = price.get(currency)
    price = to_float(price)
    if price is None:
        return None, "missing_price"
    fx = 1.0 if currency == "USD" else to_float(rates.get(currency) if isinstance(rates, dict) else None)
    if fx is None or fx <= 0:
        return None, "invalid_or_missing_fx"
    value = quantity * price * fx
    return (value, None) if isfinite(value) else (None, "invalid_pv")


def compute_position_pv_usd(position: dict[str, Any], snapshot: dict[str, Any]) -> float | None:
    """Return None when the position cannot be valued."""
    return position_value(position, snapshot)[0]
