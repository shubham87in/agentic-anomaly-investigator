# Judge calibration

- Judge: `rules`
- Labelled summaries: 21 (9 good, 12 bad), from `evals/judge_calibration.yaml`
- Agreement with the good/bad labels: **95%** (Cohen's kappa 0.90)
- CI floor: 90% agreement

| | Judged good | Judged bad |
|---|---|---|
| Labelled good | 8 | 1 |
| Labelled bad | 0 | 12 |

Per criterion (pass/fail per summary, label vs judge):

| Criterion | Agreement | Kappa | Labelled fail | Judged fail |
|---|---|---|---|---|
| faithfulness | 95% | 0.88 | 5 | 6 |
| clarity | 100% | 1.00 | 2 | 2 |
| actionability | 90% | 0.62 | 4 | 2 |
| uncertainty | 95% | 0.86 | 4 | 5 |

## Disagreements

| Item | Criterion | Label | Judge | Judge's rationale |
|---|---|---|---|---|
| good-diffuse-signups | uncertainty | pass | fail | unhedged causal claim (Because) |
| bad-field-dump | faithfulness | pass | fail | says the metric fell; it rose |
| bad-noise-day-alarm | actionability | fail | pass | no issues found by the rules |
| bad-noise-day-cause | actionability | fail | pass | no issues found by the rules |

## All items

| Item | Case | Label | Violates | Judge | Agree |
|---|---|---|---|---|---|
| good-card-outage | card-outage-revenue | good | - | good | ✅ |
| good-partner-deal | partner-bulk-deal | good | - | good | ✅ |
| good-tracking-bug | tracking-bug | good | - | good | ✅ |
| good-client-crash | client-crash-single-dimension | good | - | good | ✅ |
| good-double-charge | double-charge-revenue-three-dims | good | - | good | ✅ |
| good-referral-spike | referral-bots | good | - | good | ✅ |
| good-normal-revenue | normal-day-revenue | good | - | good | ✅ |
| good-day-after-outage | day-after-card-outage | good | - | good | ✅ |
| good-diffuse-signups | signup-slowdown-diffuse | good | - | bad | ❌ |
| bad-invented-dollar-impact | card-outage-orders | bad | faithfulness | bad | ✅ |
| bad-wrong-payment-method | invoice-outage-orders | bad | faithfulness | bad | ✅ |
| bad-wrong-direction | double-charge-orders-three-dims | bad | faithfulness | bad | ✅ |
| bad-wrong-date | client-crash-single-dimension | bad | faithfulness | bad | ✅ |
| bad-field-dump | price-misconfig-revenue | bad | clarity | bad | ✅ |
| bad-run-on | tracking-bug-product-role | bad | clarity | bad | ✅ |
| bad-no-next-step | paid-search-paused | bad | actionability | bad | ✅ |
| bad-vague-next-step | card-outage-free-text | bad | actionability | bad | ✅ |
| bad-asserted-mechanism | tracking-bug | bad | uncertainty | bad | ✅ |
| bad-diffuse-mechanism | signup-slowdown-diffuse | bad | uncertainty | bad | ✅ |
| bad-noise-day-alarm | normal-day-signups | bad | actionability, uncertainty | bad | ✅ |
| bad-noise-day-cause | normal-day-dau | bad | faithfulness, actionability, uncertainty | bad | ✅ |
