import asyncio

import pytest

from examples.multi_step_delegation.tools import check_stock, get_price, quote_shipping
from src.evals.graders import build_grader
from src.evals.spec import load_suite
from src.flows.registry import get_flow

SUITE = "evals/suites/multi_step_delegation.yaml"


def call(tool, **kw):
    return asyncio.run(tool(**kw))


def test_check_stock():
    assert call(check_stock, item="reams of a4 Paper") == "A4 paper: 40 units in stock, 2.5 kg per unit."
    assert "OUT OF STOCK" in call(check_stock, item="desk lamps")
    assert "LED task light" in call(check_stock, item="desk lamps")
    assert "35 units" in call(check_stock, item="LED task lights")
    with pytest.raises(ValueError, match="Catalog"):
        call(check_stock, item="lamp")


@pytest.mark.parametrize("item, qty, total", [
    ("ballpoint pens", 9, "$37.80"),       # no discount
    ("ballpoint pens", 25, "$99.75"),      # 5%
    ("ballpoint pens", "50", "$189.00"),   # 10%
    ("ballpoint pens", 100.0, "$357.00"),  # 15%
    ("A4 paper", 40, "$190.00"),
    ("LED task light", 12, "$250.80"),
])
def test_get_price_applies_bulk_discount(item, qty, total):
    assert call(get_price, item=item, qty=qty).endswith(f"{total} in total.")


@pytest.mark.parametrize("qty", [0, -1, 2.5])
def test_get_price_rejects_bad_quantities(qty):
    with pytest.raises(ValueError, match="whole number"):
        call(get_price, item="A4 paper", qty=qty)


@pytest.mark.parametrize("weight, city, cost", [(100, "Pune", "$95.00"), ("18", "mumbai", "$19.00"),
                                                (118.0, "Delhi", "$90.80")])
def test_quote_shipping(weight, city, cost):
    assert call(quote_shipping, weight_kg=weight, city=city).endswith(f"{cost}.")


def test_quote_shipping_errors():
    with pytest.raises(ValueError, match="No delivery"):
        call(quote_shipping, weight_kg=5, city="Paris")
    with pytest.raises(ValueError, match="above 0"):
        call(quote_shipping, weight_kg=0, city="Pune")


def test_flow_routes_through_the_orchestrator():
    flow, _ = get_flow("multi_step_delegation")
    orchestrator, *workers = flow.get_agents_list()
    assert flow.start_agent is orchestrator
    assert set(orchestrator.successors) == {"inventory_agent", "pricing_agent", "shipping_agent"}
    for w in workers:
        assert w.successors == {"orchestrator": orchestrator} and w.resolver == "orchestrator"


# ---------- the suite accepts a correct answer and rejects a wrong one ----------

ANSWERS = {
    "stock_then_price": "25 boxes of ballpoint pens are in stock and cost $99.75.",
    "partial_stock_delivery": "Only 40 reams were available: $190.00. Shipping: $95.00. Total: $285.00.",
    "substitute_changes_plan": "12 x LED task light (desk lamps are out): $250.80, shipping $19, total **$269.80**.",
    "two_items_one_delivery": "40 A4 paper $190, 12 LED task lights $250.80, shipping $90.80, total $531.60.",
}


@pytest.mark.parametrize("task_id", ANSWERS)
def test_answer_graders(task_id):
    task = load_suite(SUITE).task(task_id)
    checks = [build_grader(g) for g in task.graders if g.type == "text_match"]
    assert checks

    def results(answer):
        transcript = [{"index": 0, "type": "final", "output": answer}]
        return [asyncio.run(c.grade(transcript, task, None)).passed for c in checks]

    assert all(results(ANSWERS[task_id]))
    assert not any(results("The order costs $1,190.55 and 140 kg, $1950.00 or $2850."))
