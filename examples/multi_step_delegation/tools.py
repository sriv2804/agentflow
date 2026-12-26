"""
Local, deterministic tools for the office supplies order. No network and no state:
the same arguments always give the same answer.
"""
import re
from typing import Optional

from src.tools.common import tool, ToolContext

# item -> units in stock, weight per unit, price per unit, substitute when out of stock
CATALOG = {
    "ballpoint pens": {"stock": 120, "weight_kg": 0.5, "price": 4.20, "substitute": None},
    "A4 paper": {"stock": 40, "weight_kg": 2.5, "price": 5.00, "substitute": None},
    "desk lamp": {"stock": 0, "weight_kg": 1.8, "price": 25.00, "substitute": "LED task light"},
    "LED task light": {"stock": 35, "weight_kg": 1.5, "price": 22.00, "substitute": None},
    "office chair": {"stock": 0, "weight_kg": 14.0, "price": 95.00, "substitute": "mesh chair"},
    "mesh chair": {"stock": 15, "weight_kg": 12.0, "price": 80.00, "substitute": None},
    "whiteboard": {"stock": 6, "weight_kg": 8.0, "price": 45.00, "substitute": None},
    "notebook": {"stock": 200, "weight_kg": 0.4, "price": 3.50, "substitute": None},
}
# (minimum quantity, percent off), best first
DISCOUNTS = [(100, 15), (50, 10), (10, 5)]
# city -> (base fee, fee per kg)
SHIPPING = {"pune": (15.00, 0.80), "mumbai": (10.00, 0.50), "delhi": (20.00, 0.60)}


def _words(text) -> set:
    return {w.rstrip("s") for w in re.findall(r"[a-z0-9]+", str(text).lower())}


def find_item(name) -> str:
    """The catalog item whose words all appear in name, so "reams of A4 paper" finds "A4 paper"."""
    wanted = _words(name)
    for item in CATALOG:
        if _words(item) <= wanted:
            return item
    raise ValueError(f"Unknown item {name!r}. Catalog: {list(CATALOG)}")


def discount_percent(qty: int) -> int:
    return next((percent for minimum, percent in DISCOUNTS if qty >= minimum), 0)


@tool(name="check_stock", description="Units in stock, weight per unit, and the suggested substitute when out of stock")
async def check_stock(item: str, _ctx: Optional[ToolContext] = None) -> str:
    """
    Args:
        item: one item name, e.g. "A4 paper"
    """
    name = find_item(item)
    data = CATALOG[name]
    if data["stock"] == 0:
        return f"{name}: OUT OF STOCK (0 units). Suggested substitute: {data['substitute']}."
    return f"{name}: {data['stock']} units in stock, {data['weight_kg']} kg per unit."


@tool(name="get_price", description="Price of a quantity of one item, with the bulk discount applied")
async def get_price(item: str, qty: int, _ctx: Optional[ToolContext] = None) -> str:
    """
    Args:
        item: one item name, e.g. "A4 paper"
        qty: number of units, a whole number above 0
    """
    name = find_item(item)
    if float(qty) != int(float(qty)) or float(qty) <= 0:
        raise ValueError(f"qty must be a whole number above 0, got {qty!r}")
    qty = int(float(qty))
    unit, percent = CATALOG[name]["price"], discount_percent(qty)
    total = unit * qty * (100 - percent) / 100
    return f"{qty} x {name} at ${unit:.2f} each, {percent}% bulk discount: ${total:.2f} in total."


@tool(name="quote_shipping", description="Shipping cost for one delivery of a given total weight to a city")
async def quote_shipping(weight_kg: float, city: str, _ctx: Optional[ToolContext] = None) -> str:
    """
    Args:
        weight_kg: total weight of the delivery in kg
        city: destination city, e.g. "Pune"
    """
    weight = float(weight_kg)
    if weight <= 0:
        raise ValueError("weight_kg must be above 0")
    rate = SHIPPING.get(str(city).strip().lower())
    if rate is None:
        raise ValueError(f"No delivery to {city!r}. Cities: {[c.title() for c in SHIPPING]}")
    base, per_kg = rate
    return f"Shipping {weight:g} kg to {str(city).strip().title()}: ${base + per_kg * weight:.2f}."
