.PHONY: deploy test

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

test:
	cd backend && python -m pytest tests/ -q
