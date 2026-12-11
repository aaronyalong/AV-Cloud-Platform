.PHONY: demo reset test

# make demo ARGS="--stop veh-09"
demo:
	./scripts/demo.sh $(ARGS)

# Clear alerts, events, telemetry, and commands before a demo.
# make reset ARGS="--dry-run" only counts them.
reset:
	uv run --env-file .env python -m workers.reset $(ARGS)

test:
	uv run --env-file .env pytest -v
