PYTHON ?= python3

.PHONY: test portal-test

test:
	$(PYTHON) -m pytest python/ -v
	$(PYTHON) tools/gen_contract_ts.py --check

portal-test:
	cd portal-shell && npx vitest run
