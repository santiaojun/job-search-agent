"""Resume-engine policy for the production workflow.

Codex is the production engine and the default. The deterministic engine copies master wording verbatim and
only reorders projects: it is an explicit, offline dry-run choice that must be typed on the command line
(`--engine deterministic`); a config file can never select it silently. If Codex cannot run (no budget, CLI
missing, failure) the resume step pauses and says why; nothing ever falls back to an untailored resume.
Untailored resumes are labelled in the queue/report and cannot be approved without `--allow-untailored`.
"""
from __future__ import annotations

PRODUCTION_ENGINE = "codex"
OFFLINE_ENGINES = frozenset({"deterministic"})


class EngineChoiceError(ValueError):
    pass


def engine_name(config_value: str | None, cli_value: str | None) -> str:
    if cli_value:
        return cli_value
    name = config_value or PRODUCTION_ENGINE
    if name in OFFLINE_ENGINES:
        raise EngineChoiceError(
            f"execution.resume_engine is {name!r}: the {name} engine produces NOT tailored resumes and can only be "
            f"chosen explicitly with `--engine {name}` for an offline dry run. Set resume_engine: codex.")
    return name


def is_tailored(engine: str | None) -> bool:
    """engine as stored on artifacts (`name` or `name@version`)."""
    return bool(engine) and str(engine).split("@")[0] not in OFFLINE_ENGINES
