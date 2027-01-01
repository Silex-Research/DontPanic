"""Intake: from a request to a plan an operator can approve.

- :mod:`models` holds the types the intake steps share.
- :mod:`criteria` lists what each type of request must state.
- :mod:`sufficiency` asks a read-only model which of those facts are missing.
- :mod:`disputes` keeps track of what the sources disagree about until it is decided.
- :mod:`budget` stops that check when it costs too much or gets nowhere.
"""
