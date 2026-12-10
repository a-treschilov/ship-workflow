PROJECT ?= $(CURDIR)
REF ?= main
HOST ?=
MODE ?=
DEV ?=
PACKAGE := $(CURDIR)
JOBS ?= 4
TEST_ARGS ?=

.PHONY: install update sync check test test-fast uninstall

install update:
	@test -n "$(REF)" || (echo "usage: make $@ REF=vX.Y.Z [PROJECT=/path]" >&2; exit 2)
	cd "$(PROJECT)" && "$(PACKAGE)/install/install.sh" "$(REF)" $(if $(HOST),--host "$(HOST)") $(if $(MODE),--models "$(MODE)") $(if $(DEV),--dev)

sync:
	cd "$(PROJECT)" && python3 -I -B .agents/workflows/ship-fix/scripts/agent_models.py sync

check:
	cd "$(PROJECT)" && python3 -I -B .agents/workflows/ship-fix/scripts/agent_models.py check

test:
	python3 -I -B workflows/ship-fix/scripts/tests/run_tests.py --jobs "$(JOBS)" $(TEST_ARGS)

test-fast:
	python3 -I -B workflows/ship-fix/scripts/tests/run_tests.py --fast --jobs "$(JOBS)" $(TEST_ARGS)

uninstall:
	cd "$(PROJECT)" && python3 -I -B "$(PACKAGE)/install/uninstall.py" "$(PROJECT)"
