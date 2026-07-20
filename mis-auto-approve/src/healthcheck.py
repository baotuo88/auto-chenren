from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from config import load_config, probe_reachable, resolve_profile  # noqa: E402


def main() -> int:
    config_path = os.getenv("CONFIG_PATH", str(ROOT / "config.yaml"))
    mode = os.getenv("DEPLOY_MODE", "auto")
    try:
        cfg = load_config(config_path)
        resolved, profile = resolve_profile(cfg, mode)
        reachable = probe_reachable(
            profile.get("base_url") or "",
            profile.get("login_path") or "/MIS/Public/Default.aspx",
            timeout=5.0,
        )
        if not reachable:
            print(f"unhealthy: {resolved} MIS login endpoint unreachable")
            return 1
        print(f"healthy: {resolved} {profile.get('base_url')}")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"unhealthy: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
