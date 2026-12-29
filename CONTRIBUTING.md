# Contributing

## Setup and checks

Follow "Verify" in `README.md`. Before a pull request, run from the repository root:

```bash
export PYTHONPATH=service-kit/vendor
bash -e <<'SH'                         # stops at the first failing check
ruff check src tests scripts service-kit
for gate in service-kit/gates/check_*.py; do python "$gate" || [ "$?" -eq 3 ]; done
pytest tests
bash scripts/check_service_iac.sh      # needs terraform or tofu on PATH
SH
```

A gate that exits 3 printed a named skip and is tolerated; any other non-zero exit
stops the run.

The merge check of a service fails when its tests got slower: run
`VERIFY_BUDGET=1 VERIFY_WORKERS=4 VERIFY_SECOND_PASS=readers bash service-kit/ci/verify.sh`. The
limits were measured with both switches; without them the second pass runs every test again and is
red on its limits. Two tests of this template also need `FOUNDRY_AGENT`, the path of a foundry-agent
checkout with its `.venv`; they skip without it, and a skip is red. `check-budget.json` holds the limits of each
test pass: CPU seconds, number of tests and slowest single test. A pass above one is red and is
named with its old and new time. Make it faster, or raise the limit in a pull request of its own
whose new `why` says the reason (`check_budget.py raised` refuses anything else); lower it when
the pass gets faster. The whole check has a limit too, the `ceiling`: it counts everything the
check starts, so a new step must fit under it, or its pull request says what it costs and raises it.

Every such run leaves a record on the `check-runs` branch: commit, steps, CPU
seconds, seconds waiting and running, tests, machine. `python3 service-kit/ci/check_runs.py report`
shows them. A pull request that makes a check faster adds its promise to `check-budget.json`
(`"promises": {"#123": {"step": "whole", "drop": "30%"}}`), and the report compares it with the
runs that held the change.

The tests use real PostgreSQL, Redis and AWS endpoints started through Docker Compose,
not mocks. A skipped test is not a pass: CI sets `REQUIRE_REAL_RESOURCES=1`, so fix the
missing resource instead of opening a pull request on a skip.

## Rules

- Keep the seven layers pointing one way; the gates in `service-kit/gates/` enforce
  the service module contract described in `README.md`.
- Changes to `service-kit/` reach every emitted service through `service-kit/sync.py`.
  Keep them generic: no product names, account IDs, hostnames or per-product code paths.
- After changing `requirements/*.in`, regenerate the matching lock with
  `pip-compile --generate-hashes`; never edit a lock by hand.
- Do not commit credentials, `.env` files, local databases or logs containing personal
  data. Examples use reserved names such as `example.com` and `example.invalid`.

## License

By contributing you agree that your contribution is licensed under the MIT License in
`LICENSE`.
