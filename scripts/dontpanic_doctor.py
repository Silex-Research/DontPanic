#!/usr/bin/env python3
"""Run the doctor from a source checkout: ``python3 scripts/dontpanic_doctor.py``.

Not packaged, and nothing to import here. The code is ``dontpanic_orchestrate.dontpanic_doctor``.
"""

if __name__ == "__main__":
    import sys

    from dontpanic_orchestrate.dontpanic_doctor import main

    sys.exit(main())
