from __future__ import annotations

import config as config_mod
from config import clear_probe_cache, probe_reachable, resolve_profile


def test_probe_reachable_caches_results(monkeypatch):
    clear_probe_cache()
    calls: list[str] = []

    def fake_urlopen(url, timeout):  # noqa: ARG001
        calls.append(url)

        class R:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return R()

    monkeypatch.setattr(config_mod, "urlopen", fake_urlopen)

    assert probe_reachable("http://192.168.9.9", "/MIS/Public/Default.aspx") is True
    assert probe_reachable("http://192.168.9.9", "/MIS/Public/Default.aspx") is True
    assert probe_reachable("http://192.168.9.9", "/MIS/Public/Default.aspx") is True

    # 三次调用只应真正发一次 HTTP
    assert len(calls) == 1


def test_probe_reachable_use_cache_false_bypasses(monkeypatch):
    clear_probe_cache()
    calls: list[str] = []

    def fake_urlopen(url, timeout):  # noqa: ARG001
        calls.append(url)
        raise RuntimeError("unreachable")

    monkeypatch.setattr(config_mod, "urlopen", fake_urlopen)

    assert probe_reachable("http://192.168.9.9", "/x", use_cache=False) is False
    assert probe_reachable("http://192.168.9.9", "/x", use_cache=False) is False
    # 每次都走网络
    assert len(calls) == 2


def test_vpn_required_forces_internal_even_if_saved_mode_is_public(monkeypatch):
    monkeypatch.setenv("VPN_REQUIRED", "true")
    cfg = {
        "deploy_mode": "public",
        "profiles": {
            "internal": {"base_url": "http://192.168.9.9"},
            "public": {"base_url": "http://www.cusmade.xyz:8008"},
        },
    }

    mode, profile = resolve_profile(cfg, "public")

    assert mode == "internal"
    assert profile["base_url"] == "http://192.168.9.9"
