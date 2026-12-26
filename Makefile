.PHONY: test lint fmt security install-dev install-statusline docs setup setup-check ci-gate runtime-check docker-runtime-check

ifeq ($(OS),Windows_NT)
	PYTHON := py -3.12
else
	PYTHON := python3
endif

test:
	$(PYTHON) -m pytest tests/ -q

lint:
	$(PYTHON) -m black --check . && $(PYTHON) interfaces/cli/lint_baseline.py check

fmt:
	$(PYTHON) -m black .

security:
	$(PYTHON) -m pip_audit -r requirements-dev.txt -r requirements.txt

install-dev:
	$(PYTHON) -m pip install -r requirements-dev.txt && $(PYTHON) -m pre-commit install

install-statusline:
	@cp interfaces/cli/statusline-command.sh "$$HOME/.claude/statusline-command.sh"
	@echo "Copied statusline-command.sh to ~/.claude/"
	@echo "Add to ~/.claude/settings.json:"
	@echo '  "statusLine": { "type": "command", "command": "bash \"~/.claude/statusline-command.sh\"" }'

docs:
	$(PYTHON) interfaces/cli/sync_docs.py

setup:
	$(PYTHON) interfaces/cli/setup.py

setup-check:
	$(PYTHON) interfaces/cli/setup.py --check

ci-gate:
	$(PYTHON) interfaces/cli/ci_gate.py

runtime-check:
	$(PYTHON) -m pytest -m runtime_reliability -q

docker-runtime-check:
	docker build -f Dockerfile.runtime-check -t dream-studio-runtime-check .
	docker run --rm --network none -e HOME=/tmp/dream-studio-user -e DREAM_STUDIO_HOME=/tmp/dream-studio-home dream-studio-runtime-check
