"""Memory Service governance core (M1).

This package implements the single-writer governance store described in
``docs/architecture/V3.2-TECHNICAL-BASELINE.md`` and ``docs/architecture/M0.7-DATA-MODEL.md``.  It has no
retrieval engine dependency: M1 proves that authoritative writes, corrections,
privatisation, revocation, deletion and history work without an engine.

Layout mirrors the plan (``docs/superpowers/plans`` in the BATON repo):

* ``service/storage`` - SQLite database, migrations, deletion ledger.
* ``service/domain``  - memory lifecycle rules and the persisted idempotency
  state machine.
* ``service/api``     - wire layer (M2); intentionally empty in M1.

Business code imports only the Python standard library and local ``contracts``.
"""
