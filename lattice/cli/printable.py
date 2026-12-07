"""The one way this command line prints text Lattice did not itself generate."""

ERROR_CHARS = 300
TITLE_CHARS = 200


def printable_line(text: str, limit: int | None = None) -> str:
    """One printable line: stored or caller text can carry control characters, so none reaches the terminal."""
    line = " ".join("".join(char if char.isprintable() else " " for char in text).split())
    if limit is None or len(line) <= limit:
        return line
    return line[: limit - 1] + "…"
