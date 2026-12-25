import asyncio
import re

import pytest

from examples.multi_step_delegation.tools import check_stock, get_price, quote_shipping
from src.evals.graders import build_grader
from src.evals.spec import load_suite
from src.flows.registry import get_flow

SUITES = ["evals/suites/multi_step_delegation.yaml", "evals/suites/multi_step_delegation_long.yaml"]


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
    "over_budget_replan": "20 A4 paper $95.00, 12 LED task lights $250.80, shipping $44, total $389.80.",
    "two_offices": "Pune: pens $99.75, notebooks $297.5, shipping $57, total $454.25. Mumbai: paper $142.50, "
                   "whiteboards $270, shipping $71.50, total $484. Overall: $938.25.",
    "four_items_two_substitutes": "Paper $190, LED task light $250.80, mesh chairs $760.00, whiteboards $270, "
                                  "shipping $191.60. Total: $1,662.40",
}

# the tool calls of a correct run: (item, qty) to price, (city, kg) to ship
RUNS = {
    "stock_then_price": (["ballpoint pens"], [("ballpoint pens", 25)], []),
    "partial_stock_delivery": (["A4 paper"], [("A4 paper", 40)], [("Pune", 100)]),
    "substitute_changes_plan": (["desk lamp", "LED task light"], [("LED task light", 12)], [("Mumbai", 18)]),
    "two_items_one_delivery": (["A4 paper", "desk lamp", "LED task light"],
                               [("A4 paper", 40), ("LED task light", 12)], [("Delhi", 118)]),
    "over_budget_replan": (["A4 paper", "LED task light"],
                           [("A4 paper", 40), ("LED task light", 12), ("A4 paper", 20)],
                           [("Mumbai", 118), ("Mumbai", 68)]),
    "two_offices": (["ballpoint pens", "notebook", "A4 paper", "whiteboard"],
                    [("ballpoint pens", 25), ("notebook", 100), ("A4 paper", 30), ("whiteboard", 6)],
                    [("Pune", 52.5), ("Mumbai", 123)]),
    "four_items_two_substitutes": (["A4 paper", "desk lamp", "LED task light", "office chair", "mesh chair",
                                    "whiteboard"],
                                   [("A4 paper", 40), ("LED task light", 12), ("mesh chair", 10), ("whiteboard", 6)],
                                   [("Delhi", 286)]),
}


def find_task(task_id):
    return next(t for path in SUITES for t in load_suite(path).tasks if t.id == task_id)


@pytest.mark.parametrize("task_id", ANSWERS)
def test_answer_graders(task_id):
    task = find_task(task_id)
    checks = [build_grader(g) for g in task.graders if g.type == "text_match"]
    assert checks

    def results(answer):
        transcript = [{"index": 0, "type": "final", "output": answer}]
        return [asyncio.run(c.grade(transcript, task, None)).passed for c in checks]

    assert all(results(ANSWERS[task_id]))
    assert not any(results("The order costs $1,190.55 and 140 kg, $1950.00 or $2850."))


@pytest.mark.parametrize("task_id", RUNS)
def test_correct_run_passes_every_code_grader(task_id):
    """The real tool outputs add up to the numbers the suite expects, within its delegation and step caps."""
    task = find_task(task_id)
    stock, price, ship = RUNS[task_id]
    steps = ([("inventory_agent", check_stock, {"item": i}) for i in stock]
             + [("pricing_agent", get_price, {"item": i, "qty": q}) for i, q in price]
             + [("shipping_agent", quote_shipping, {"weight_kg": w, "city": c}) for c, w in ship])
    events, outputs = [], []
    for agent, tool, args in steps:
        outputs.append(call(tool, **args))
        events += [{"type": "llm_call"}, {"type": "handoff", "to_agent": agent}, {"type": "llm_call"},
                   {"type": "tool_call", "tool": tool.name, "args": args, "output": outputs[-1], "error": None},
                   {"type": "llm_call"}, {"type": "handoff", "to_agent": "orchestrator"}]
    events += [{"type": "llm_call"}, {"type": "final", "output": ANSWERS[task_id]}]
    transcript = [{"index": i, **e} for i, e in enumerate(events)]
    for g in task.graders:
        if g.type != "llm_rubric":
            result = asyncio.run(build_grader(g).grade(transcript, task, None))
            assert result.passed, f"{result.id}: {result.reason}"
    # the total in the answer is what the tools add up to, minus the over-budget first quote
    superseded = 190.00 + 69.00 if task_id == "over_budget_replan" else 0
    costs = [float(re.findall(r"\$(\d+\.\d\d)", o)[-1]) for o in outputs[len(stock):]]
    total = f"{sum(costs) - superseded:,.2f}"
    assert re.search(re.escape(total.removesuffix("0").removesuffix(".0")), ANSWERS[task_id]), total
