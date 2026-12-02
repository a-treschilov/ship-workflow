# Lifecycle development

Read `PROTOCOL.md` before changing lifecycle rules. `scripts/` contains standalone entry points,
`lib/` contains shared operations, `hooks/` contains host adapters, and `view/` contains the Run Explorer.
Keep guarded reads, immutable evidence, lock ordering, and historical audit semantics intact.
Exercise helpers from the project root using `python3 -I -B` and verify installed host links when imports change.
