# UsedCarPricer contributor instructions

Develop and run this project in Codex Cloud and GitHub Actions. Use Python 3.12 and run `python -m unittest discover -s tests -v` before opening or updating a PR. Use synthetic fixtures and mocked HTTP for routine work. See [PROJECT.md](PROJECT.md) for the storage and API contracts and [PLAN.md](PLAN.md) for the feasibility gate.

- The current scope is Milestone 1. Keep live validation manual and review the findings before working on Milestone 2. Merge only with owner approval.
- Search for used passenger vehicles, model year 2023 or newer, asking up to $20,000, centered on ZIP 98034 with a 50-mile purchasing radius. Exclude roadsters. Keep distant inventory and unknown locations distinct from local inventory.
- Use Auto.dev v2 with the Actions secret `AUTODEV_API_KEY`. Reserve requests in the persistent ledger before calling the API. The ceiling is 950 requests per month, with at most 42 additional attempts across Milestone 1, including failures and retries.
- Keep credentials, original responses, VINs, listing URLs, and private data out of public commits, workflow artifacts, logs and PR descriptions. Publish aggregate findings only. Keep the SQLite state in the verified private repository.
- Append observations, deduplicate vehicles by VIN, and retain each seller's history. Treat absence as unknown availability. Keep provider timestamps distinct from observation time.
- Use free services and standard GitHub-hosted runners for the public project. Leave billing, paid upgrades and scheduled inventory collection disabled.
