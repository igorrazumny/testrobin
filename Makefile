.PHONY: deploy test rollback-openai publish-extension lifecycle-status wake hold sleep

# Default prod deploy. cloudrun-env.yaml is the source of truth for
# AGENT_PROVIDER / AGENT_MODEL — change those two lines + `make deploy`
# to swap providers (Qwen, Kimi, full Qwen, back to OpenAI, etc.). No
# parallel revisions, no extension changes — testrobin.9robots.ai always
# serves whatever model is currently in the YAML.
deploy:
	@BRANCH=$$(git rev-parse --abbrev-ref HEAD); \
	if [ "$$BRANCH" != "main" ]; then \
		echo "ERROR: Deploy only from main branch (currently on $$BRANCH)"; \
		echo "Merge your changes to main first, then deploy."; \
		exit 1; \
	fi
	@if [ -n "$$(git status --porcelain)" ]; then \
		echo "ERROR: Working directory not clean. Commit or stash changes first."; \
		exit 1; \
	fi
	bash deploy/deploy-cloudrun.sh

# REQ-434: emergency rollback if Qwen3-VL underperforms. Routes 100%
# traffic to the last GPT-5.4 revision (testrobin-00152-lkw). Does NOT
# redeploy — Cloud Run holds 100 revisions of history, so this is
# instant and reversible. Update REVISION as needed if the GPT-5.4
# baseline moves.
rollback-openai:
	@: "$${RUNROBIN_PROJECT_ID:?set RUNROBIN_PROJECT_ID to the Google Cloud project id}"
	@REVISION="testrobin-00152-lkw"; \
	echo "Routing 100% traffic to $$REVISION (last GPT-5.4 revision)"; \
	gcloud run services update-traffic testrobin \
		--project="$$RUNROBIN_PROJECT_ID" \
		--region=us-central1 \
		--to-revisions="$$REVISION=100" 2>&1 | tail -5; \
	echo ""; \
	echo "Note: cloudrun-env.yaml still configures AGENT_PROVIDER=redpill."; \
	echo "Next 'make deploy' will produce a Qwen revision again."; \
	echo "To permanently switch back: edit cloudrun-env.yaml + make deploy."

test:
	cd backend && python -m pytest tests/ -q

# REQ-531: publish the extension as a signed CRX to the auto-update GCS
# bucket. Independent of `deploy` (lets you ship extension-only fixes
# without touching the backend, or backend fixes without re-signing the
# extension). Branch + clean-tree guards mirror the deploy target's
# discipline.
publish-extension:
	@BRANCH=$$(git rev-parse --abbrev-ref HEAD); \
	if [ "$$BRANCH" != "main" ]; then \
		echo "ERROR: Publish extension only from main branch (currently on $$BRANCH)"; \
		echo "Merge to main first, then publish."; \
		exit 1; \
	fi
	@# Also block if the publish script itself is uncommitted —
	@# ensures the script that signs+ships the CRX is the merged main-branch
	@# version, not an untracked local edit that nobody reviewed.
	@if [ -n "$$(git status --porcelain extension/ scripts/publish-extension.sh)" ]; then \
		echo "ERROR: extension/ or scripts/publish-extension.sh has uncommitted changes. Commit + merge first."; \
		exit 1; \
	fi
	bash scripts/publish-extension.sh

# REQ-592: static website -> AWS Amplify Hosting (git-less zip deploy + verification)
deploy-website:
	cd website && npm ci && npm run build
	bash deploy/aws/deploy-website.sh

# REQ-587: the app -> AWS ECS Fargate (deploy/aws/deploy-fargate.sh), from a clean main only.
# ARGS passes the script's options, e.g. make deploy-app ARGS=--build; make deploy-app ARGS=--settle (REQ-594 b2.4).
# (`make deploy` above is the retired Cloud Run path.)
deploy-app:
	@BRANCH=$$(git rev-parse --abbrev-ref HEAD); \
	if [ "$$BRANCH" != "main" ]; then echo "ERROR: Deploy only from main (currently on $$BRANCH)"; exit 1; fi
	@if [ -n "$$(git status --porcelain)" ]; then echo "ERROR: Working directory not clean. Commit or stash changes first."; exit 1; fi
	bash deploy/aws/deploy-fargate.sh $(ARGS)

# REQ-064: the release agent hands TestRobin a test through A2A and follows it. The key comes
# from SSM into the environment, never the command line. ARGS passes the script's options,
# e.g. make a2a-release-check ARGS="--steps my-test.txt"
a2a-release-check:
	@TESTROBIN_A2A_KEY="$$(aws ssm get-parameter --name /testrobin/TESTROBIN_A2A_KEY --with-decryption --region us-east-2 --query Parameter.Value --output text)" \
	  .venv/bin/python scripts/a2a_release_agent.py $(ARGS)

# REQ-592 criterion 4: app.testrobin.ai -> the current load balancer over HTTPS, verified.
# A new public name: run only with authorization. Way back: make setup-app-domain ARGS=--remove
setup-app-domain:
	bash deploy/aws/setup-app-domain.sh $(ARGS)

# REQ-574 phase A: app.testrobin.ai behind TestRobin's CloudFront distribution with AWS WAF.
# No ARGS builds and checks the edge and changes nothing users reach. ARGS=--switch (needs approval, an
# hour he picks) moves app.testrobin.ai and locks the load balancer; ARGS=--block after the 3-day
# count-mode review; ARGS=--status reads only; the way back: make setup-edge ARGS=--back
# REQ-594 step 6 part 5, the route: ARGS="--to-origin | --to-alb | --to-alb --retry --id <id> | --to-alb --without-owner
# <id|new> --approved '<reference>' | --cancel <id> | --route-status" (deploy/aws/edge_commands.py; each live run when approved)
setup-edge:
	bash deploy/aws/setup-edge.sh $(ARGS)

# REQ-597 clause 3: the role that starts the app reads and decrypts TestRobin's own settings only.
# Sets that policy, reads it back and proves it with IAM's simulator; changes nothing else.
# ARGS=--print shows the policy only. (Never re-run setup-aws.sh for this: it reopens port 80.)
exec-role-policy:
	bash deploy/aws/exec-role-policy.sh $(ARGS)

# REQ-594 phase 2 step 3b: the lifecycle reconciler in dry run (its table, role, function, schedule and the
# controller's credential). Every minute it records what it would do and changes nothing users reach. Safe to
# repeat. ARGS=--status reads only; the way back: make setup-lifecycle ARGS=--remove (table and credential stay).
setup-lifecycle:
	bash deploy/aws/setup-lifecycle.sh $(ARGS)

# REQ-594 clause 6 (certificate plan sections 3, 4 and 9): the certificate function testrobin-cert, its role (proved),
# its bundle and its 12-hour schedule, then one checked run. The mode is always named: make setup-cert ARGS=staging
# first, then ARGS=production. ARGS=--status reads only; the way back: ARGS=--remove (the parameters and the item stay).
setup-cert:
	bash deploy/aws/setup-cert.sh $(ARGS)

# REQ-594 clause 6 (the origin name plan): the origin name's routing record, a TXT record
# at origin.app.testrobin.ai (revision 0, parked) and no address. It creates only when nothing is at the name and
# refuses anything else there. ARGS=--status reads only; the way back: ARGS=--remove (the exact record only).
setup-origin-name:
	python3 -I deploy/aws/setup_origin_name.py $(ARGS)

# REQ-594 clause 6 (the step 6 plan, part 1): the origin door, the one rule that lets
# CloudFront's origin-facing addresses reach the task on 8443. It only creates, and refuses anything else on that port.
# Nothing users reach changes. ARGS=--status reads only; the way back: ARGS=--remove (refused while the edge uses the door).
setup-origin-door:
	python3 -I deploy/aws/setup_origin_door.py $(ARGS)

# REQ-594 clause 6 (the step 6 plan, part 2): the origin name's mover, by hand, for the
# controlled check before the cutover. ARGS=--status reads only. ARGS=--live proves the service's one task on 8443 and
# points origin.app.testrobin.ai at it; ARGS=--park takes the address away again. The first change hands the name over
# (it writes /testrobin/origin/handed-over). Each needs approval. Once the lifecycle owner is active it only reads.
origin:
	python3 -I deploy/aws/origin.py $(ARGS)

# REQ-594 clause 6 (the step 6 plan, part 3): the controlled check's one change to the
# production distribution. ARGS=--add gives it one more origin (the origin name on 8443) and one behaviour for the exact
# path /assets/icon-32.png; ARGS=--remove takes exactly those two away; ARGS=--status reads only. Needs approval.
# While they are there, make setup-edge refuses to build.
edge-check:
	python3 -I deploy/aws/edge_check.py $(ARGS)

# REQ-594 clause 6 (the step 6 plan, part 3): the controlled check's measuring, through
# app.testrobin.ai. ARGS=--baseline before make edge-check ARGS=--add; --compare after it and after --remove; --park and
# --live each change the origin name once and observe the one path from before the change to after it; --wrong-header;
# --status reads only. Attended, with approval.
edge-measure:
	python3 -I deploy/aws/edge_measure.py $(ARGS)

# REQ-594 clause 6 (the step 6 plan, part 3, the disposable half): one run's own inert
# function and one CloudFront distribution without an alternate name in front of it, for showing the custom error
# responses. ARGS=--create makes them, ARGS=--status reads only, ARGS=--remove takes all of it away. Needs approval.
# Nothing of app.testrobin.ai is touched.
edge-fixture:
	python3 -I deploy/aws/edge_fixture_run.py $(ARGS)

# REQ-594 clause 6, step 6 part 3, the disposable half: the trials on the run's own distribution (make edge-fixture).
# ARGS=--unmapped, then --map (ONE update adding the three custom error responses), then --mapped and --flip;
# ARGS=--status reads only. Needs approval. Nothing of app.testrobin.ai is touched.
edge-fixture-trials:
	python3 -I deploy/aws/edge_fixture_trials.py $(ARGS)

# REQ-594 clause 6 (the parked measurement plan): the measurement of what "parked" should
# mean, on disposable resources only. ARGS=--dns makes the run's own zone, its delegation (one NS record set in the zone
# testrobin.ai) and the measurement name; ARGS=--pilot then makes one empty private bucket named as that name and one
# CloudFront distribution (plan section 12); ARGS=--status only reads; ARGS=--remove takes all of it away again, the
# distribution and the bucket before the DNS. A run needs approval for the plan's resource list.
measure-parked:
	python3 -I deploy/aws/measure_parked.py $(ARGS)

# REQ-594 phase 2 step 3: the operator commands, in dry run (deploy/aws/lifecycle.sh; the operator plan's section 4).
# Each writes the operators' dry-run item intent#dry-run only, then asks the reconciler once and says what it recorded.
# lifecycle-status only reads. hold: HOURS=n, 1 to 72. sleep: refuses with work or unknown; ARGS=--force asks, typed.
lifecycle-status:
	bash deploy/aws/lifecycle.sh status

wake:
	bash deploy/aws/lifecycle.sh wake

hold:
	bash deploy/aws/lifecycle.sh hold "$(HOURS)"

sleep:
	bash deploy/aws/lifecycle.sh sleep $(ARGS)

# REQ-594 step 6 part 4 (b), b2.2: the lifecycle owner's function, its role, its one reserved run and its schedule
# (deploy/aws/setup-owner.sh; contract: the step 6 adapter design, sections 2 and 8). It reads first,
# proves the role before the function exists, and LEAVES OWNERSHIP INACTIVE: the function does nothing until make owner
# ARGS=--activate. Safe to repeat while no owner is on the item. ARGS=--status reads only; the way back: make setup-owner
# ARGS=--remove (refused while the item holds an owner; the table, the credential and the log stay).
setup-owner:
	bash deploy/aws/setup-owner.sh $(ARGS)

# REQ-594 step 6 part 4 (b), b2.3: the operator's command for the lifecycle owner's function (deploy/aws/owner_cli.py;
# contract: the step 6 adapter design, sections 6, 7 and 9). It runs under the repository's own
# environment and loads the function's own modules from this checkout. ARGS="--receipt FILE" hands in a receipt an earlier
# invocation could not write (validated first; one synchronous invocation; never invoked again by itself).
owner:
	.venv/bin/python -I deploy/aws/owner_cli.py $(ARGS)

# REQ-594 phase 2 step 3: the wake function behind /_wake*, a read-only preview in dry run (deploy/aws/setup-wake.sh;
# the wake plan). Then make setup-edge routes /_wake* to it. Safe to repeat.
# ARGS=--status reads only; the way back: make setup-wake ARGS=--remove (the route goes first).
# ARGS=--live switches the existing function to the live mode (REQ-594 step 6, part 4 (c)): only with an active owner
# and both reservations read back; a setup without --live never takes a live function back to the dry run.
setup-wake:
	bash deploy/aws/setup-wake.sh $(ARGS)

# REQ-481 clause 3: the evidence bucket (private, encrypted, versioned, nothing current ever expires) and the app's
# own role for it, proved with IAM's simulator (deploy/aws/setup-evidence.sh; the plan,
# step 1). The running app is not changed. Safe to repeat. ARGS=--status reads only; ARGS=--remove takes the role
# away and never the bucket.
setup-evidence:
	bash deploy/aws/setup-evidence.sh $(ARGS)

# REQ-481 clause 3: proves the app's role with real calls in one disposable task (its own objects allowed, a missing
# one "not found", everything else denied), then removes what it made. ARGS=--cleanup after an interrupted run.
proof-evidence-role:
	bash deploy/aws/proof-evidence-role.sh $(ARGS)

# REQ-594 phase 2 step 5 (the database plan, step 2): the database that sleeps, the AWS side only (cluster, writer,
# security group, the master's parameter). Safe to repeat. ARGS=--status only reads; ARGS=--remove is the way back
# before the move and refuses once the cluster was used in production.
setup-database:
	bash deploy/aws/setup-database.sh $(ARGS)

# REQ-594 phase 2 step 5 (the database plan, sections 14 and 15): the application's role and its empty database
# inside that cluster, made by one disposable task and read back on the role's own connection; its connection
# string waits in /testrobin/DATABASE_URL_NEXT. Safe to repeat before the move. ARGS=--check only reads;
# ARGS=--cleanup after an interrupted run.
setup-database-role:
	bash deploy/aws/setup-database-role.sh $(ARGS)

# REQ-481 clause 6 (build plan revision 6): the operator's step after the cutover deploy, part of its acceptance.
# Rows of runs from before run ownership are ended once, after the barrier is proved (the release by its image
# digest and commit, serving, every task from before stopped). ARGS=<the image's digest> (the deploy prints it);
# ARGS="--check <digest>" proves the barrier and counts, changing nothing; ARGS=--prove-role rehearses the capture
# role's rights with real calls, before the cutover; ARGS=--status only reads; ARGS=--cleanup after an interrupted run.
end-legacy-runs:
	python3 -I deploy/aws/end_legacy_runs.py $(ARGS)

# REQ-594 phase 2 step 5 (the database plan, step 1): reads what is in TestRobin's database and around it, in one
# disposable task with read-only sessions; writes nothing, removes what it made. ARGS=--cleanup after an interrupted run.
db-inventory:
	bash deploy/aws/db-inventory.sh $(ARGS)

# REQ-594 phase 2 step 3 (design section 1): proves what ECS task scale-in protection does, on a disposable
# service beside the app (about 15 minutes); removes everything it made, also on failure. The app is never
# changed. ARGS=--cleanup removes what an interrupted run left behind.
proof-task-protection:
	bash deploy/aws/proof-task-protection.sh $(ARGS)

# REQ-598: seed or restore the live demo (its organization, user, applications and test cases) in the
# database DATABASE_URL names; safe to repeat. The app does the same at every start, so a deploy seeds
# the live database, which only the app can reach (RDS is not public).
demo-seed:
	.venv/bin/python -m backend.demo

# REQ-592 "The switch": testrobin.ai, www and architecture.testrobin.ai -> the Amplify website.
# Public names: run only with authorization, at a quiet hour. ARGS=--status reads only;
# the way back: make switch-website-domain ARGS=--back. ARGS=--rules (REQ-593, 2026-11-08) sets only the
# Amplify app's rules (the redirects, the live demo at testrobin.ai/demo, the not-found page); no DNS change.
switch-website-domain:
	bash deploy/aws/switch-website-domain.sh $(ARGS)
