from dataclasses import dataclass, field
from typing import Any, Optional
from uuid import UUID


@dataclass
class DataItem:
    data: Any
    label: Optional[str] = None
    external_metadata: Optional[dict] = field(default=None)
    data_id: Optional[UUID] = None
    # Treat string payload as literal archived content, never as a URL/path to
    # dereference. Used by preserve-mode COGX restore.
    literal_text: bool = False
