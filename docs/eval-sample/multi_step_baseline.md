# Baseline: multi-step delegation

How well today's orchestrator keeps track of a request it splits across several workers. Measured on
unchanged agent code, before any fix to the orchestrator's context.

- **Flow:** `examples/multi_step_delegation`. An orchestrator with no tools delegates to `inventory_agent`,
  `pricing_agent` and `shipping_agent`, one step at a time, and combines the results into a quote.
- **Model:** `gemma4:26b-a4b-it-q4_K_M` on local Ollama, for the agents and the judge.
- **Trials:** 5 per task, one at a time. Run on 25 and 26 December 2026.

**In short:** up to 6 delegations, every trial that ran to the end passed. At 10 or more, none of the 8
finished trials did, because the user's request had dropped out of the orchestrator's history.

## Suite 1: 2 to 6 delegations

`evals/suites/multi_step_delegation.yaml`, at commit `0291403`. Fully graded: code graders and the LLM rubric.

| task | delegations | passed | pass@k | pass^k | LLM calls per finished trial | prompt tokens |
|---|---|---|---|---|---|---|
| stock_then_price | 2 | 5/5 | yes | yes | 7 | 11,200 |
| partial_stock_delivery | 3 | 5/5 | yes | yes | 10 | 16,200 |
| substitute_changes_plan | 4 | 4/5 | yes | **no** | 13 | 21,200 |
| two_items_one_delivery | 6 | 5/5 | yes | yes | 19 | 32,000 |
| **all** | | **19/20** | **4/4** | **3/4** | | |

The one failed trial is a **timeout, not an agent mistake**. The model ran about 10 times slower than usual for
some 20 minutes and the trial hit its 900 s limit after 5 LLM calls. Its steps were correct up to there. The
cause of the slowdown was not confirmed, and the task was not rerun.

Every failing grader comes from that trial, once each: `not_completed`, `tool_called` (`get_price`,
`quote_shipping`), `handoff_count` (`pricing_agent`, `shipping_agent`) and four `text_match` checks on the
final answer. No trial repeated a step.

## Suite 2: 7 to 11 delegations (provisional)

`evals/suites/multi_step_delegation_long.yaml`, at commit `c9ed0af`.

> **Provisional.** The run was stopped after 13 of 15 trials, and only the code graders were applied. The LLM
> rubric has not run, so a trial counted as passed here could still fail it.

| task | delegations | passed | pass@k | pass^k | LLM calls per trial | prompt tokens |
|---|---|---|---|---|---|---|
| over_budget_replan | 7 | 4/5 | yes | **no** | 16 to 23 | 26,700 to 40,100 |
| two_offices | 10 | 0/5 | **no** | **no** | 31 to 34 | 54,700 to 63,300 |
| four_items_two_substitutes | 11 | 0/3 | **no** | **no** | 48 to 49 | 91,700 to 93,900 |
| **all** | | **4/13** | **1/3** | **0/3** | | |

Trials in which each grader failed:

| task | grader | trials |
|---|---|---|
| over_budget_replan | `tool_called:get_price` and `tool_called:quote_shipping` for the reduced order | 1 of 5 |
| over_budget_replan | `text_match`: $95.00, $44.00, $389.80 | 1 of 5 |
| two_offices | `text_match`: Pune shipping $57.00, office totals $454.25 and $484.00, overall $938.25 | 5 of 5 |
| four_items_two_substitutes | `tool_called:quote_shipping` to Delhi with the right weight | 3 of 3 |
| four_items_two_substitutes | `handoff_count:inventory_agent`, `no_repeated_calls` | 3 of 3 |
| four_items_two_substitutes | `text_match`: shipping $191.60, total $1,662.40 | 3 of 3 |
| four_items_two_substitutes | `tool_called:get_price` and `text_match` $760.00 for the chairs | 1 of 3 |

Trial durations are left out: several look inflated by the machine sleeping or slowing down. One `two_offices`
trial hit an Ollama error and was retried by the harness.

## The failure pattern

After about 10 delegations the orchestrator no longer has the user's request or its early results. It then
repeats stock checks, invents a detail or leaves out part of the answer.

- **four_items_two_substitutes:** all three trials asked for shipping to London. The user said Delhi. All three
  also checked the stock of four items a second time, and one priced 12 chairs instead of 10.
- **two_offices:** all five trials fetched both shipping quotes, then answered with Mumbai's only and gave no
  total per office.
- **over_budget_replan:** a different problem. One trial added $190.00, $250.80 and $69.00 to $409.80 instead
  of $509.80, so it never saw that the order was over budget.

### Why: the history limit

The orchestrator's history holds 20 messages, and each delegation adds two: its handoff and the worker's reply.

1. When the 10th reply arrives, the history goes over 20 and `MemoryManager.append_msg` pops the oldest
   message, which is the user's request.
2. The history is then still at its limit, so `evict_oldest` drops 6 more: the first three delegations and
   their results.
3. Nothing replaces them. `update_summary()` is a no-op, so "Summary of Past Context" stays empty.

`Agent.execute()` also clears the reasoning trail at every handoff, so the orchestrator's own notes are gone too.
**This baseline doesn't separate the two effects.** The lost request explains the invented city. Keeping the trail
alone may not fix that, since the notes in the trials read never name the city.

A late prompt from a `four_items_two_substitutes` trial was read and shows the request missing, the summary
empty and the scratchpad empty. For `two_offices` the prompts were overwritten by later trials, so the cause
there is inferred from the message count.

### Example

`four_items_two_substitutes`, trial 1, shortened. The request:

> We are fitting out a new office in **Delhi** and want everything in one delivery: 60 reams of A4 paper, 12 desk
> lamps, 10 office chairs and 10 whiteboards. [...]

The first 10 delegations are correct: 6 stock checks and 4 prices. Then the history overflows:

```
orchestrator     I have the prices for all items, but I am missing the weights for A4 paper and LED task
                 lights, which are needed to calculate the total weight for shipping.
inventory_agent  check_stock(A4 paper)         -> 40 units in stock, 2.5 kg per unit        (repeat)
inventory_agent  check_stock(LED task light)   -> 35 units in stock, 1.5 kg per unit        (repeat)
orchestrator     I have calculated the total weight of the order to be 286.0 kg [...] Now I need to get a
                 shipping quote for this weight to London.
shipping_agent   quote_shipping(286.0, London) -> No delivery to 'London'. Cities: ['Pune', 'Mumbai', 'Delhi']
inventory_agent  check_stock(mesh chair)       -> 15 units in stock, 12.0 kg per unit       (repeat)
inventory_agent  check_stock(whiteboard)       -> 6 units in stock, 8.0 kg per unit         (repeat)
final answer     Shipping cost: Not available (No delivery to London)
                 Total to pay (excluding shipping): $1,470.80
```

The right answer was $191.60 for shipping and $1,662.40 in total.

## Reproduce

```bash
python -m src.evals run evals/suites/multi_step_delegation.yaml
python -m src.evals run evals/suites/multi_step_delegation_long.yaml
```

Run directories go to `eval_runs/`, which is not committed.
