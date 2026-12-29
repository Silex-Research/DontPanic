#!/usr/bin/env python3
"""Legacy name for ``python3 scripts/dontpanic_doctor.py``.

Kept for operators and CI scripts that already call it; removal is gated by plan
2026-05-04-001-refactor-canonical-dontpanic-module D006. Not packaged, and
nothing to import here. The code is ``dontpanic_orchestrate.dontpanic_doctor``.
"""

if __name__ == "__main__":
    import sys

    from dontpanic_orchestrate.dontpanic_doctor import main

    print(
        "[notice] scripts/jarvis_doctor.py is now an alias for "
        "scripts/dontpanic_doctor.py — please update your invocation.",
        file=sys.stderr,
    )
    sys.exit(main())
