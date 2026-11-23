"""
Run history: every sweep is saved as one JSON file in the runs/ folder.

Each file holds the run's name, date, outcome, setup details and all
measured points, so a previous run can be reloaded, renamed or deleted.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from measure import Point

RUNS_DIR = Path(__file__).resolve().parent / "runs"


@dataclass
class Run:
    id: str
    name: str
    created: str                          # ISO timestamp
    status: str                           # "Complete", "Stopped: ...", "Error: ..."
    meta: dict[str, str] = field(default_factory=dict)
    points: list[Point] = field(default_factory=list)

    @property
    def created_dt(self) -> datetime:
        return datetime.fromisoformat(self.created)

    def to_json(self) -> dict:
        d = asdict(self)
        d["points"] = [asdict(p) for p in self.points]
        return d

    @classmethod
    def from_json(cls, d: dict) -> "Run":
        return cls(id=d["id"], name=d["name"], created=d["created"],
                   status=d.get("status", ""), meta=d.get("meta", {}),
                   points=[Point(**p) for p in d.get("points", [])])


class RunStore:
    def __init__(self, folder: Path = RUNS_DIR):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)

    def path(self, run_id: str) -> Path:
        return self.folder / f"{run_id}.json"

    def _write(self, run: Run):
        # Write to a temp file then swap it in, so a crash can't leave half a file.
        tmp = self.path(run.id).with_suffix(".tmp")
        tmp.write_text(json.dumps(run.to_json(), indent=1), encoding="utf-8")
        os.replace(tmp, self.path(run.id))

    def list(self) -> list[Run]:
        """All saved runs, newest first. Unreadable files are skipped."""
        runs = []
        for path in self.folder.glob("*.json"):
            try:
                runs.append(Run.from_json(json.loads(path.read_text(encoding="utf-8"))))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        # The id is a microsecond timestamp, so it sorts in creation order.
        return sorted(runs, key=lambda r: r.id, reverse=True)

    def get(self, run_id: str) -> Run:
        return Run.from_json(json.loads(self.path(run_id).read_text(encoding="utf-8")))

    def add(self, name: str, status: str, meta: dict[str, str], points: list[Point]) -> Run:
        now = datetime.now()
        run = Run(id=now.strftime("%Y%m%d-%H%M%S-%f"), name=name,
                  created=now.isoformat(timespec="seconds"), status=status,
                  meta=dict(meta), points=list(points))
        self._write(run)
        return run

    def rename(self, run_id: str, name: str) -> Run:
        run = self.get(run_id)
        run.name = name
        self._write(run)
        return run

    def delete(self, run_id: str):
        self.path(run_id).unlink(missing_ok=True)
