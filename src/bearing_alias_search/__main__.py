"""Module execution entry point for python -m bearing_alias_search."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Sequence

from bearing_alias_search.cli import main as cli_main


def resolve_runtime_banner() -> dict[str, str]:
    project_root = Path(__file__).resolve().parents[2]
    db_path = os.environ.get("BEARING_DB_PATH", str(project_root / "data" / "bearing_ledger.sqlite3"))
    config_dir = os.environ.get("BEARING_CONFIG_DIR", str(project_root / "configs"))
    audit_dir = os.environ.get("BEARING_AUDIT_DIR", str(project_root / "data" / "audit_snapshots"))
    return {
        "db_path": db_path,
        "config_dir": config_dir,
        "audit_dir": audit_dir,
    }


def validate_runtime_prerequisites(env_map: dict[str, str]) -> list[str]:
    warnings: list[str] = []
    cfg_path = Path(env_map["config_dir"])
    for required_name in ("standards_matrix.json", "scoring_policy.json"):
        if not (cfg_path / required_name).is_file():
            warnings.append(f"Missing configuration file: {cfg_path / required_name}")
    return warnings


def run_module_entry(argv: Sequence[str] | None = None) -> int:
    runtime_env = resolve_runtime_banner()
    issues = validate_runtime_prerequisites(runtime_env)
    if issues and (not argv or "--config-dir" not in argv):
        for issue in issues:
            sys.stderr.write(f"[bearing_alias_search] {issue}\n")
        return 2
    return cli_main(argv)


if __name__ == "__main__":
    raise SystemExit(run_module_entry(sys.argv[1:]))
