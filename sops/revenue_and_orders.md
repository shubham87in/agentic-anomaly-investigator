---
metrics: [revenue, orders]
dimensions: [region, payment_method, channel, product]
min_pct_change: 5
---
# SOP: Revenue or orders anomaly

1. Confirm the move is real: compare against the same weekday over the previous four weeks.
2. Check **region** first: regional payment or tax incidents are the most common cause.
3. Check **payment_method**: a drop isolated to one method usually means a provider outage.
4. Check **channel**: spikes in `partner` or `sales` are often bulk deals; confirm with Sales Ops before alerting.
5. Escalate to the Payments on-call if a single payment method in one region explains most of a drop.
