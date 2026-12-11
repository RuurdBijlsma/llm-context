from __future__ import annotations

from importlib import resources


def load_protocol() -> str:
    return resources.files(__package__).joinpath("protocol.md").read_text(encoding="utf-8")


PROTOCOL_PROMPT = load_protocol()
