# Test development

Use deterministic temporary artifacts and the shared lifecycle fixtures. Exercise normal entry points and
observable evidence rules, including failure, retry and historical scenarios. Run `make test` from the source
root. Use `make test-fast` for a shorter iteration loop and the test runner's `--help` for selection options.

Choose the narrowest entry point that can verify the behavior. Keep end-to-end scenarios for lifecycle wiring,
real process and filesystem boundaries, and independent evidence; cover variations at the responsible component
with a minimal valid starting state rather than replaying unrelated earlier phases. Assert the affected outcomes,
including rejection and preservation of evidence, and keep real boundary tests where doubles would hide them.
Each test must construct its own temporary state and restore patches; it must pass alone, in any order, and in
parallel. Never depend on a previous test or a mutable shared run. Do not reduce validation, remove unique
coverage, or reuse generated evidence merely to improve timing. Measure slow scenarios before and after changes.

Record reviewed whole-module categories in `suite_categories.py`. Classify by the boundary actually exercised,
including every case returned by `load_tests`, never by filename or runtime alone. Leave mixed or unreviewed
modules unclassified until they are separated and audited. Unclassified cases run with integration and in the
full suite. Do not split a module or class with shared fixtures across categories. Keep full discovery and CI
coverage intact; see `docs/TEST-MAP.md` for the coverage audit and migration procedure.

When a module mixes boundaries, move coherent unit cases to a separate `test_*_unit.py` file and retain real
integration or lifecycle cases separately. Before moving, check inherited methods, custom `load_tests`, explicit
CI identifiers and shared module/class fixtures. Give each moved case a minimal independent fixture and retain
its assertions. Document the assertion mapping and keep representative real-boundary tests; a mocked decision
test does not prove filesystem, subprocess or evidence behavior. Keep test files directly in this directory
while partitioned CI discovery requires that layout.

A module using `load_tests` may set `ship_test_independent_load_tests = True` only after its returned cases are
verified independent. This allows normal class batching; module and class fixtures still keep their cases together.
