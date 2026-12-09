"""Org text helpers for evidence quoted into journals and search results."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import quote


def _literal(value: Any) -> str:
    text = str(value)
    # Fixed-width Org text is not a heading, property drawer, or executable block.
    # Emacs file-local-variable scanning is separate from Org parsing.
    text = re.sub(r"Local Variables:", r"Local Variables\\:", text, flags=re.IGNORECASE)
    text = "".join(
        char if char >= " " or char in "\n\t" else f"\\u{ord(char):04x}" for char in text
    )
    return "\n".join(": " + line for line in text.split("\n")) + "\n"


def _file_link(path: Path, label: str, line: int | None = None) -> str:
    target = quote(str(path), safe="/:")
    if line is not None:
        target += f"::{line}"
    return f"[[file:{target}][{label}]]"
