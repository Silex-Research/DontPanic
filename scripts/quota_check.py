#!/usr/bin/env python3
"""Run the quota tracker from a source checkout: ``python3 scripts/quota_check.py``.

Not packaged, and nothing to import here. The code is ``dontpanic_orchestrate.quota_check``.
"""

if __name__ == "__main__":
    import sys

    from dontpanic_orchestrate.quota_check import main

    sys.exit(main())
