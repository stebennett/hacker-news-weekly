# Weekly publication reliability implementation plan

> For implementers: test first, observe the intended RED failure, implement the smallest safe change, run targeted GREEN and full regression gates. Source changes are human-reviewed and human-merged; never publish content or send email in this branch.

**Goal:** Remove the recurring policy-read ambiguity and post-merge verification budget failure while retaining strict GitHub protection, complete exact-byte production readback, immutable occurrence/email state, and bounded recovery.

**Architecture:** Keep the durable orchestrator as the only delivery owner. The publisher classifies failed policy reads separately from real rule mismatches and retries only transient read errors under its existing deadline. The production verifier uses one read-only scoped GitHub client, separates bounded readiness polling from a fully reserved exact-byte artifact pass, and fails early if its complete inventory cannot fit. Existing-issue recovery must never resubmit email; historical evidence is reconciled without pretending the original merge commit is the current production head. The obsolete 08:45 job is not activated or replaced until the reviewed source is installed.

**Toolchain/baseline:** `origin/main` e33cb17c911bee92b221266b5cff1ee198e4176d; pinned Node 22.23.5 at `/home/hermes/.hermes/tools/node-22.23.5/bin/node`, npm 12.0.2, Python 3.13.5. The unchanged baseline passed site check, 477 site tests, 216 runtime tests, 8 top-level tests, build, dist verification, reproducibility and clean source diff. Use `export PATH=/home/hermes/.hermes/tools/node-22.23.5/bin:$PATH` before site tests. Never invoke the live runtime's `resume`, `website-only`, email adapters, or publisher for testing.

### Task 1: Policy classification and bounded transient read retries

**Files:** `runtime/publisher.py`, `runtime/github_api.py` only if necessary, `tests/runtime/test_publisher.py` (confirm existing exact path).

1. Add a test that injects a transient 429/502/transport failure on effective rules or ruleset detail followed by a valid strict rule, and observes one successful guarded policy decision without any bypass. Run it and record RED.
2. Add tests for permanent invalid strict/no-bypass/integration identity, 403 authorization, malformed data and exhausted deadline; these must fail closed with safe stage/status classification rather than leak credential/API response data.
3. Implement bounded retries only for identified transient read failures (not policy mismatches or write/merge failures); preserve the same write-enabled publishing App identity and recheck policy immediately before merge. Provide diagnostic category/status/stage in safe exceptions while retaining the fail-closed external contract.
4. Run targeted policy tests and the full runtime suite. Commit independently.

### Task 2: Complete bounded production verification under delayed deployment

**Files:** `runtime/site_verify.py`, `tests/runtime/test_site_verify.py`, `tests/runtime/test_tagged_publication.py` where coverage belongs.

1. Test production-sized 47- and 58-story inventories, with at least one pending Cloudflare check and one stale live byte, preserving *all* affected tag boundary paths. Observe RED `production verification request budget exceeded` on unchanged code.
2. Test successful exact-byte/deployment verification with separate bounded poll and live-read accounting; test invalid caps, oversized inventories and repeated stale paths failing closed within the whole-stage deadline with required/available diagnostics. Observe RED where behavior is new.
3. Reuse a read-only scoped GitHub client across calls. Plan full live path inventory and enough complete attempts before fetching live bytes; do not silently drop tag paths, turn off TLS/redirect/commit checks, download dependencies or execute fetched source. Keep independent hard ceilings and explicit validated configuration.
4. Run targeted tests and the full runtime suite, then commit independently.

### Task 3: Historical reconciliation and website status observability

**Files:** `runtime/orchestrator.py`, `runtime/site_verify.py`, `tests/runtime/test_orchestrator.py` or exact existing suite, README/runbook.

1. Add a no-send test for website-only and historical verification after main advances: preserve original merge commit in durable state, verify the frozen issue against the *current* deployed main commit and exact canonical artifact bytes, and record both identities; reject changed issue bytes, wrong deployment, absent current source or moved branch. Observe RED.
2. Add a website-only status/alert contract that reports failed website independently of successful email without treating the email as unsent; do not change the email-primary `resume` semantics to enable a second sender. Observe RED.
3. Implement the minimal reconciliation and machine-readable website result. Keep existing edition/review/email evidence immutable. Run targeted and full runtime tests and commit.

### Task 4: Documentation, integration and delivery

1. Integrate Task 1–3 from isolated worktrees onto the reviewed base, resolve conflicts by tests and inspect the full diff. Update `runtime/README.md` and `runtime/SCHEDULED_JOB.md` with exact operator gates: human merge, exact-head CI/preview, paused installation and source gate, read-only doctor, website-only recovery for 2026-12-11, no email resend, current-production reconciliation of 2026-11-27/12-04, and only then disable/replace the obsolete 08:45 job.
2. Run pinned `npm run check`, `npm test`, both Python suites, `npm run build`, `npm run verify:dist`, `npm run verify:reproducible`, `git diff --check` and inspect generated-output tracking. Run independent specification, security and code-quality reviews; fix and rerun affected gates.
3. Push a source-only branch and create a PR for Steve's human merge. Verify the PR head, required `validate` check and Cloudflare preview on that exact head. Do not install an unmerged runtime, change cron, publish an issue, send mail or merge the source PR.

**Risks:** GitHub policy failure on 2026-12-11 lacks original HTTP status; classification fixes diagnosis/retry, not proof of that historical response. A strict historical readback must separate original merge SHA from a later production SHA without silently claiming they are identical. Request caps and deadlines must stay finite as inventories grow. Do not merge open PR #20's reduced remote tag sampling as a substitute for this fix.
