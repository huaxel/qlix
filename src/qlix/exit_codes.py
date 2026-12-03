"""Locked exit-code contract for target-aware commands.

``app check`` and later target-aware commands (``model``, ``dsl plan``,
``qlix skill``) share one convention:

* ``0`` — the check passed, the state is unchanged, or the operation is a no-op.
* ``2`` — a check failed, drifted, or conflicted.
* ``1`` — a runtime, policy, configuration, or usage error.

Usage errors of legacy commands still exit ``2`` because that is argparse's
default. ``qlix.cli`` translates a usage error of the ``app`` command to ``1``
so a typo can never masquerade as a check failure.
"""

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CHECK_FAILED = 2
