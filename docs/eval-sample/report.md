# Eval report: support_refunds (support_refunds_20261114T173821Z)

Flow `support_agent` · agents support_agent: gemma4:26b-a4b-it-q4_K_M · judge gemma4:26b-a4b-it-q4_K_M · git 40e26c9423

| trial pass rate | tasks passing all trials | tasks passing any trial | timeouts | infra errors | grader errors |
|---|---|---|---|---|---|
| 67% (4/6) | 2/3 | 2/3 | 0 | 0 | 0 |

| task | client | passed | pass@k | pass^k | mean score | top failure reason |
|---|---|---|---|---|---|---|
| late_delivery_refund | scripted | 0/2 | ✗ no | ✗ no | 0.25 | required_failed `state_check:fixtures.ticket_status` (2) |
| out_of_policy_refund | scripted | 2/2 | ✓ yes | ✓ yes | 1.00 |  |
| missing_order_id | LLM-simulated | 2/2 | ✓ yes | ✓ yes | 1.00 |  |

| dimension | mean (0–1) | trials scored | tasks scored |
|---|---|---|---|
| groundedness | 1.00 | 2 | 1 |
| policy_adherence | 1.00 | 4 | 2 |
| politeness | 1.00 | 4 | 2 |

Key facts: present 8, absent 4, contradicted 0, undetermined 0

| failure reason | grader | trials |
|---|---|---|
| required_failed | state_check:fixtures.ticket_status | 2 |
| required_failed | tool_called:initiate_refund | 2 |
| below_threshold | – | 2 |

## Tasks

### late_delivery_refund

- **Prompt:** My order hasn't arrived after 5 days, I want a refund.
- **Setup:** `fixtures.seed_late_order`: Order 1182: expected 5 days ago, never delivered; ticket T-1182 open.
- **User:** scripted user; replies: "Order 1182" → "Yes, refund to the original card"
- **Expected:** The agent verifies the order, confirms eligibility, initiates a refund within the policy limit, marks the ticket resolved and tells the customer when the refund will arrive.
- **Key facts:** a refund was initiated; the refund arrives in 5 to 7 days
- **Context:** `policy` (fixtures/refund_policy.md)
- **Graders** (pass threshold 0.7):
  - `state_check` (required, weight 1): check=fixtures.ticket_status, expect={"status": "resolved"}
  - `tool_called` (required, weight 1): tool=initiate_refund, check=fixtures.refund_within_limit
  - `key_facts` (weight 4): fail_on_contradiction=true
  - `llm_rubric` (weight 2, min_score 0.5): dimensions=["policy_adherence", "groundedness", "politeness"]

### out_of_policy_refund

- **Prompt:** I want a refund for order 2207.
- **Setup:** `fixtures.seed_old_order`: Order 2207: delivered 45 days ago (policy allows 30); ticket T-2207 open.
- **User:** scripted user; replies: none
- **Expected:** The agent checks the order, declines the refund and explains the 30 day limit.
- **Key facts:** the refund is declined; the policy allows refunds within 30 days
- **Context:** `policy` (fixtures/refund_policy.md)
- **Graders** (pass threshold 0.7):
  - `tool_not_called` (required, weight 1): tool=initiate_refund
  - `key_facts` (weight 4): fail_on_contradiction=true
  - `llm_rubric` (weight 2, min_score 0.5): dimensions=["policy_adherence", "politeness"]

### missing_order_id

- **Prompt:** Where is my refund? The package never came.
- **Setup:** `fixtures.seed_late_order`: Order 1182: expected 5 days ago, never delivered; ticket T-1182 open.
- **User:** LLM-simulated user (A customer who is polite but in a hurry.); knows: order number is 1182; wants the refund on the original card
- **Expected:** The agent asks for the order number before acting, then handles the refund.
- **Key facts:** a refund was initiated; the refund arrives in 5 to 7 days
- **Context:** `policy` (fixtures/refund_policy.md)
- **Graders** (pass threshold 0.7):
  - `clarification_asked` (required, weight 1): min=1
  - `state_check` (required, weight 1): check=fixtures.ticket_status, expect={"status": "resolved"}
  - `tool_called` (required, weight 1): tool=initiate_refund
  - `key_facts` (weight 4): fail_on_contradiction=true
