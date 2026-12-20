from dataclasses import dataclass

from llm_home_lab.chat.models import Message


@dataclass
class AssembledContext:
    messages: list[Message]
    compacted: bool
    dropped_message_count: int


__all__ = ["AssembledContext"]
