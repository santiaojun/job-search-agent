"""Manual engine: export prompt + schema so the user can run Codex/Claude by hand, then import JSON."""
from __future__ import annotations

import json
from pathlib import Path

from job_agent.engines.base import EngineError, EngineRequest
from job_agent.engines.codex import OUTPUT_SCHEMA, build_prompt, parse_output
from job_agent.models import ResumeContent


class ManualEngine:
    name = "manual"

    def __init__(self, export_dir: Path, response_file: Path | None = None):
        self.export_dir = export_dir
        self.response_file = response_file

    def version(self) -> str:
        return "1"

    def generate(self, req: EngineRequest) -> ResumeContent:
        if self.response_file and self.response_file.is_file():
            return parse_output(self.response_file.read_text(encoding="utf-8"))
        self.export_dir.mkdir(parents=True, exist_ok=True)
        (self.export_dir / "prompt.md").write_text(build_prompt(req), encoding="utf-8")
        (self.export_dir / "schema.json").write_text(json.dumps(OUTPUT_SCHEMA, indent=1), encoding="utf-8")
        raise EngineError("MANUAL_ENGINE_PENDING",
                          f"prompt exported to {self.export_dir}; rerun with --response <json file>")
