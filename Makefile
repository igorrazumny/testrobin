.PHONY: deploy deploy-qwen secret-redpill test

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

# REQ-434: tagged Cloud Run revision running phala/qwen3-vl-30b-a3b-instruct.
# Serves 0% traffic; reachable via the --tag=qwen preview URL only. The
# prod GPT-5.4 revision (testrobin.9robots.ai) keeps serving the baseline
# untouched so we can run demo on both and compare. Requires
# REDPILL_API_KEY secret in Secret Manager — run `make secret-redpill` once.
#
# Compiler stays on OpenAI/GPT-5.4 for this first cut per REQ-434
# Expected behavior #5 — vision is the harder test, isolate the variable.
# Add COMPILE_PROVIDER + COMPILE_MODEL to EXTRA_ENV_VARS if a follow-up
# REQ moves the compiler to Redpill too.
deploy-qwen:
	@BRANCH=$$(git rev-parse --abbrev-ref HEAD); \
	if [ "$$BRANCH" != "main" ]; then \
		echo "ERROR: Deploy only from main branch (currently on $$BRANCH)"; \
		exit 1; \
	fi
	@if [ -n "$$(git status --porcelain)" ]; then \
		echo "ERROR: Working directory not clean."; \
		exit 1; \
	fi
	EXTRA_SECRETS="REDPILL_API_KEY=REDPILL_API_KEY:latest" \
	EXTRA_ENV_VARS="AGENT_PROVIDER=redpill,AGENT_MODEL=phala/qwen3-vl-30b-a3b-instruct" \
	DEPLOY_TAG="qwen" \
	bash deploy/deploy-cloudrun.sh

# REQ-434: one-time creation of REDPILL_API_KEY secret in Secret Manager.
# Reads the value from the env file COLDVAULT_ENV_PATH names (where the platform
# already keeps it) and uploads. Idempotent — second run adds a new version
# instead of failing. Also grants secretAccessor to the testrobin service
# account so Cloud Run can read it at revision-start.
secret-redpill:
	@ENV_PATH="$${COLDVAULT_ENV_PATH:?set COLDVAULT_ENV_PATH to the env file that holds REDPILL_API_KEY}"; \
	if [ ! -f "$$ENV_PATH" ]; then \
		echo "ERROR: coldvault .env not found at $$ENV_PATH"; \
		echo "Override with COLDVAULT_ENV_PATH=/path/to/.env make secret-redpill"; \
		exit 1; \
	fi; \
	REDPILL_KEY=$$(grep '^REDPILL_API_KEY=' "$$ENV_PATH" | cut -d= -f2- | tr -d "\042\047\r\n"); \
	if [ -z "$$REDPILL_KEY" ]; then \
		echo "ERROR: REDPILL_API_KEY not found in $$ENV_PATH"; \
		exit 1; \
	fi; \
	PROJECT_ID="$${RUNROBIN_PROJECT_ID:?set RUNROBIN_PROJECT_ID to the Google Cloud project id}"; \
	if gcloud secrets describe REDPILL_API_KEY --project="$$PROJECT_ID" >/dev/null 2>&1; then \
		echo "Secret REDPILL_API_KEY exists — adding new version"; \
		printf '%s' "$$REDPILL_KEY" | gcloud secrets versions add REDPILL_API_KEY \
			--data-file=- --project="$$PROJECT_ID"; \
	else \
		echo "Creating secret REDPILL_API_KEY in $$PROJECT_ID"; \
		printf '%s' "$$REDPILL_KEY" | gcloud secrets create REDPILL_API_KEY \
			--data-file=- --replication-policy=automatic --project="$$PROJECT_ID"; \
	fi; \
	SA=$$(gcloud run services describe testrobin --project="$$PROJECT_ID" \
		--region=us-central1 \
		--format='value(spec.template.spec.serviceAccountName)' 2>/dev/null); \
	if [ -n "$$SA" ]; then \
		echo "Granting secretAccessor to $$SA"; \
		gcloud secrets add-iam-policy-binding REDPILL_API_KEY \
			--member="serviceAccount:$$SA" \
			--role="roles/secretmanager.secretAccessor" \
			--project="$$PROJECT_ID" >/dev/null; \
		echo "  ok"; \
	else \
		echo "WARNING: could not resolve testrobin service account; grant secretAccessor manually."; \
	fi

test:
	cd backend && python -m pytest tests/ -q
