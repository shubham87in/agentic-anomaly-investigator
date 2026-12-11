---
metrics: [dau]
dimensions: [client_version, product, region]
min_pct_change: 5
---
# SOP: Active-user anomaly

1. Break down by **client_version** first. A drop isolated to the newest version is usually a telemetry bug, not lost users.
2. Then by **product** and **region**.
3. If it is a tracking issue, file it with the instrumentation owners and annotate dashboards for that date.
