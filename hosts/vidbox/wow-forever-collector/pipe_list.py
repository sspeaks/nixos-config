"""Parse the hand-edited `a | b | c` list files (hold-list.txt, reminders.txt). Stdlib only."""


def parse(text, name, fmt, row):
    """One row(fields) per line of text. Blank lines and lines starting with # are skipped;
    each line splits on its first two pipes, so the last field keeps any further ones.
    A line without three fields, or one row() rejects with ValueError, raises
    ValueError("<name> line <n>: want '<fmt>' (<why>)")."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        fields = [f.strip() for f in line.split("|", 2)]
        try:
            if len(fields) != 3:
                raise ValueError(f"{len(fields)} field(s)")
            out.append(row(fields))
        except ValueError as e:
            raise ValueError(f"{name} line {n}: want '{fmt}' ({e})") from None
    return out
