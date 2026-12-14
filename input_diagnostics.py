"""Collect independent source failures without losing input-list provenance."""
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


class ActionRequired(ValueError):
    """Describe a failure and its fix, with optional technical details."""
    def __init__(self, problem, action, detail=None):
        super().__init__(problem, action, detail)

    def __str__(self):
        problem, action, detail = self.args
        message = f"{problem} {action}"
        if detail:
            message += f"\nDetails: {detail}"
        return message


def public_source_url(url):
    try:
        parts = urlsplit(url or "")
        if parts.scheme != "https" or not parts.hostname or parts.username is not None:
            return ""
        return parts._replace(query="", fragment="").geturl()
    except ValueError:
        return ""


def describe(path, line=None):
    path = Path(path)
    return path.name + (f" (list line {line})" if line is not None else "") + f" [{path}]"


@dataclass
class InputProblems:
    entries: list = field(default_factory=list)

    def add(self, origin, error, *, survey=None, detail=None):
        self.entries.append((survey or origin.survey, origin.path, origin.line, str(error),
                             public_source_url(origin.url), detail or ""))

    def check(self):
        if not self.entries:
            return
        entries = sorted(set(self.entries), key=lambda item: (
            item[0] is None, (item[0] or "").casefold(), item[1].name.casefold(),
            str(item[1]), item[2] or 0, item[3], item[4], item[5]))
        count = len({item[1] for item in entries})
        lines = [f"Preflight found problems with {count:,} input file(s)."]
        last = object()
        for survey, path, line, error, url, detail in entries:
            if survey != last:
                lines.append(f"  {survey or 'Inputs without a verified survey'}")
                last = survey
            first, *rest = error.splitlines() or [""]
            lines.append(f"    {describe(path, line)} — {first}")
            lines.extend(f"      {part}" for part in rest)
            if detail:
                lines.append(f"      Map and height reference: {detail}")
            if url:
                lines.append(f"      USGS source: {url}")
        raise ValueError("\n".join(lines))
