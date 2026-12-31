# Verified Pages artifact cleanup

The independent `Inspect completed EV Pages artifacts` workflow runs after `Collect and deploy EV data` completes on main. It does not dispatch collection, access provider APIs, restore or save collection caches, or share the production/minute concurrency group.

Automatic removal requires a successful first-attempt source run, successful build/deploy and named deployment/verification/receipt steps, matching source revision and artifact IDs, a clean same-input comparison, zero conflict/regression counts, verified audit checksums, and a separately uploaded audit retained for at least six more days. Missing or inconsistent evidence preserves the original. The apply job reads the current run, jobs and artifacts again immediately before deleting one exact `ev-data-1` ID.

Only the apply job has Actions write permission. Set repository variable `EV_PAGES_ARTIFACT_CLEANUP=disabled` to stop automatic removal while keeping read-only audits. The library function defaults to dry-run; the authorized workflow explicitly invokes apply after the plan succeeds.

Failed/cancelled/in-progress runs, reruns, missing receipts, failed comparisons and other workflow/branch sources are excluded. Minute trial artifacts, correction histories, station mappings and receipts are never selected for deletion. Their existing retention settings remain unchanged; exclusion from this cleanup does not make retention indefinite. Audits contain manifest, build metadata, per-file SHA-256/size and aggregate receipt fields only, retained for seven days. No API credentials, raw provider input or private collector state are copied.

The public byte check retains its existing scope (`verify-pages.mjs`); the audit does not claim an exhaustive public download. Local build checks and all 256 registry checks remain unchanged. If upload, evidence validation or cleanup fails, source collection is already finished and does not wait on this workflow.

Validation: `npm run check`, `python -m unittest discover -s tests`, YAML comparison excluding the two added display names in collect-and-deploy, and git diff confirming unchanged collector, scheduling, verification and minute workflow files. Cleanup unit tests inject the GitHub client and verify zero DELETE calls for every rejection case, exact ID selection, dry-run, changed attempts and error handling. After merge inspect the first completed maintenance run, source/remaining artifact IDs and subsequent production collection. An existing failed minute trial is not evidence of a cleanup regression.
