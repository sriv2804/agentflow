"""
Reference example for multi-step delegation: an orchestrator fills an office
supplies order through three workers (stock, pricing, shipping) whose local tools
return fixed data. Each step needs earlier results: the quantity comes from stock,
the price needs the quantity, shipping needs the total weight.
Suite: evals/suites/multi_step_delegation.yaml.
"""
from examples.multi_step_delegation import agents  # noqa: F401 — triggers register_flow()
