"""Intake: from a repository and a request to a plan an operator can approve.

- :mod:`discovery` reads one repository and reports facts. It never writes.
- :mod:`setup` turns those facts, plus what is already configured, into one
  setup preview, and writes it only after the operator confirms.
"""
