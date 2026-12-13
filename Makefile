PROJECT ?= $(CURDIR)
REF ?= main
HOST ?=
MODE ?=
DEV ?=
PACKAGE := $(CURDIR)
JOBS ?= 4
TEST_ARGS ?=

.PHONY: install update sync check test test-fast test-unit test-integration test-unclassified precompile-tests uninstall

install update:
	@test -n "$(REF)" || (echo "usage: make $@ REF=vX.Y.Z [PROJECT=/path]" >&2; exit 2)
	cd "$(PROJECT)" && "$(PACKAGE)/install/install.sh" "$(REF)" $(if $(HOST),--host "$(HOST)") $(if $(MODE),--models "$(MODE)") $(if $(DEV),--dev)

sync:
	cd "$(PROJECT)" && python3 -I -B .agents/workflows/ship-fix/scripts/agent_models.py sync

check:
	cd "$(PROJECT)" && python3 -I -B .agents/workflows/ship-fix/scripts/agent_models.py check

precompile-tests:
	python3 -I -m compileall -q workflows/ship-fix

test: precompile-tests
	python3 -I -B workflows/ship-fix/scripts/tests/run_tests.py --jobs "$(JOBS)" $(TEST_ARGS)

test-fast: precompile-tests
	python3 -I -B workflows/ship-fix/scripts/tests/run_tests.py --fast --jobs "$(JOBS)" $(TEST_ARGS)

test-unit test-integration test-unclassified: precompile-tests
	python3 -I -B workflows/ship-fix/scripts/tests/run_tests.py --category $(@:test-%=%) --jobs "$(JOBS)" $(TEST_ARGS)

uninstall:
	cd "$(PROJECT)" && python3 -I -B "$(PACKAGE)/install/uninstall.py" "$(PROJECT)"
