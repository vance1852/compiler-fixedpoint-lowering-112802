"""编译目标的发布与归档。

计量员换秤或改规则后要发布新版本程序；已经解释过的一袋必须按当时的编译
目标核算，不能把新版算式当成旧机实际执行的程序。因此每次发布都把源码、
单位表、目标能力快照和整数程序一起固化到归档目录，版本号内容寻址。
"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from .isa import Program


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class Release:
    version: str
    target: str
    source: str
    source_sha256: str
    units: dict
    target_snapshot: dict
    program: Program
    diagnostics: list

    def to_json(self) -> dict:
        return {
            "version": self.version,
            "target": self.target,
            "source_sha256": self.source_sha256,
            "source": self.source,
            "units": dict(self.units),
            "target_snapshot": dict(self.target_snapshot),
            "program": self.program.to_json(),
            "diagnostics": [
                {"kind": d.kind, "message": d.message,
                 "location": str(d.location) if d.location else None,
                 "input_ranges": d.input_ranges}
                for d in self.diagnostics],
        }


def make_version(source: str, target: str) -> str:
    digest = _sha256_text(f"{target}\n{source}")[:12]
    return f"{target}-{digest}"


class ProgramStore:
    """归档目录：release/<version>.json 固化每次发布。"""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def publish(self, release: Release) -> Path:
        path = self.root / f"{release.version}.json"
        if path.exists():
            existing = json.loads(path.read_text(encoding="utf-8"))
            if existing["source_sha256"] != release.source_sha256:
                raise ValueError(f"版本 {release.version} 已存在但源码指纹不同")
            return path
        path.write_text(json.dumps(release.to_json(), ensure_ascii=False,
                                   indent=2), encoding="utf-8")
        return path

    def load(self, version: str) -> dict:
        path = self.root / f"{version}.json"
        if not path.exists():
            raise KeyError(f"归档中找不到版本 {version}")
        return json.loads(path.read_text(encoding="utf-8"))

    def versions(self) -> list[str]:
        return sorted(p.stem for p in self.root.glob("*.json"))
