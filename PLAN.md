# Milestone 1

## Progress and evidence

- Reviewed the repository, existing workflows, first run and Auto.dev v2 documentation on 2026-12-16. The first successful run attempted eight requests. It returned 53 Jettas and 76 Compasses, all distinct VINs, and zero rows for the Mazda3 spelling it used. [Run 49721570590](https://github.com/konste/UsedCarPricer/actions/runs/49721570590)
- The recovered artifact had coordinates within 50 miles for 53 Jettas and 75 Compasses. One Compass had no usable location. The sample contained 39 distinct dealer IDs. Dealer IDs were present on 115 of 129 rows and dealer names on all 129. The largest Compass dealer sample accounted for 33 of the 76 Compass rows.
- All 129 records had `createdAt` and a detail URL. None had `updatedAt`. At observation, 119 creation timestamps were more than seven days old. Creation age cannot establish how recently a listing was refreshed. Only 27 of the 129 URLs contained the VIN, so VIN absence in a URL is a poor rejection rule. Three representative marketplace or seller HTTPS links were checked with HEAD, producing two HTTP 200 responses and one HTTP 403. These responses leave vehicle-level availability and the blocked page unverified.
- The revised workflow normally makes up to 35 first attempts. Seven slots remain at that maximum for retries. A durable ceiling of 42 additional attempts applies across reruns. The implementation made zero additional Auto.dev requests in Codex Cloud. The three detail-page checks did not call Auto.dev.
- Mocked tests cover persistent limits, failures, retry accounting, stale-runner protection, geographic classification, roadster exclusion, pagination, dealer and price history, baseline import and aggregate reporting. Replaying the existing artifact privately populated 129 vehicles and passed SQLite's integrity check.

## Acceptance and review gate

| Acceptance criterion | Status |
| --- | --- |
| Cloud-only code and tests, with one manually triggered v2 validation workflow | Implemented and tested with mock HTTP |
| Persistent limits of 950 per rolling 31 days and 42 additional attempts for this milestone | Tested, including reopening state and refusing a stale checkpoint |
| Preserve per-seller history, VIN identity, and separation of local, distant and unknown results | Tested with synthetic data and privately replayed baseline |
| Zero credentials or listing payloads published by the new workflow | Aggregate-only reporting and private storage implemented. Legacy key revocation is pending with the provider account owner. |
| Mazda naming, radius accuracy, freshness, seller breadth, VIN queries and detail URL behavior evaluated | Baseline measured. New live matrix awaits the configured manual dispatch. |
| Feasibility findings reviewed before any recurring collection or Milestone 2 work | Pending owner review |

The manual run should establish which Mazda3 labels and local counts Auto.dev returns, whether tighter radius results agree with the independent coordinate check, and how much missing-photo or missing-URL filtering changes coverage. Review how often an update timestamp appears, whether dealer IDs are concentrated, and whether the two VIN listing routes agree on detail links and removal markers. With the bounded sample, private-party coverage, selling status, inventory completeness, shipping terms and continuing seller-page availability may remain unknown.
