"""ytlms -- reference YouTube -> Last.fm scrobbler.

The "brain" (decision pipeline: classification, metadata parsing, policy,
radio slicing, dedupe) lives here. Clients (userscripts, CLI, future
official app) are intentionally thin and only forward playback events.
"""

__version__ = "0.1.0"
