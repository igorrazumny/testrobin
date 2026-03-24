.PHONY: deploy test

deploy:
	bash deploy/deploy-cloudrun.sh

test:
	cd backend && python -m pytest tests/ -q
