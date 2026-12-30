import io
import json
import threading
import time

import pytest

from surfslop import ai, config


class _FakeResponse:
    def __init__(self, lines: list[bytes], on_enter=None, on_exit=None):
        self._lines = lines
        self._on_enter = on_enter
        self._on_exit = on_exit

    def __enter__(self):
        if self._on_enter:
            self._on_enter()
        return self

    def __exit__(self, *exc):
        if self._on_exit:
            self._on_exit()

    def __iter__(self):
        return iter(self._lines)

    def read(self):
        return b"".join(self._lines)


def _sse(*chunks: str) -> list[bytes]:
    lines = [f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}\n".encode() for c in chunks]
    lines.append(b"data: [DONE]\n")
    return lines


def test_switching_llm_url_rewrites_cached_overview(monkeypatch):
    models = {
        "http://mini:8000": "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K",
        "http://mini:8001": "mlx-community/Qwen4-35B-A3B-4bit",
    }
    calls = []

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        for base, mid in models.items():
            if url == f"{base}/v1/models":
                return io.BytesIO(json.dumps({"data": [{"id": mid}]}).encode())
            if url == f"{base}/v1/chat/completions":
                payload = json.loads(req.data.decode())
                calls.append((base, payload["model"]))
                return _FakeResponse(_sse("**Bottom line:** ", f"from {mid}."))
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(ai.urllib.request, "urlopen", fake_urlopen)
    cfg = config.Config(llm_url="http://mini:8001")
    first = "".join(ai.stream("steamer-lane", ai.SPOT_SYSTEM, "data", cfg, "nws|0"))
    assert first == "**Bottom line:** from mlx-community/Qwen4-35B-A3B-4bit."
    # Same port (even with trailing slash): served from cache without another model call.
    cfg_slash = config.Config(llm_url="http://mini:8001/")
    assert "".join(ai.stream("steamer-lane", ai.SPOT_SYSTEM, "data", cfg_slash, "nws|0")) == first
    assert len(calls) == 1

    # Switching to port 8000 invalidates the cached 8001 overview and rewrites with Muse Glimmer 1.5.
    cfg_8000 = config.Config(llm_url="http://mini:8000")
    assert ai.cached("steamer-lane", ai.SPOT_SYSTEM, "nws|0", config.edition_start(), "http://mini:8000", "low") is None
    second = "".join(ai.stream("steamer-lane", ai.SPOT_SYSTEM, "data", cfg_8000, "nws|0"))
    assert second == "**Bottom line:** from meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K."
    assert calls == [
        ("http://mini:8001", "mlx-community/Qwen4-35B-A3B-4bit"),
        ("http://mini:8000", "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K"),
    ]
    saved = json.loads(ai._cache_path("steamer-lane").read_text(encoding="utf-8"))
    assert saved["model"] == "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K" and saved["url"] == "http://mini:8000"
    assert saved["reasoning_effort"] == "low"
    # Turning AI off still serves today's already-written overview; uncached spots report Unavailable.
    assert "".join(ai.stream("steamer-lane", ai.SPOT_SYSTEM, "data", config.Config(llm_url=""), "nws|0")) == second
    with pytest.raises(ai.Unavailable):
        list(ai.stream("ocean-beach", ai.SPOT_SYSTEM, "data", config.Config(llm_url=""), "nws|0"))


def test_reasoning_effort_online_low_and_nightly_xhigh_cache_behavior(monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None):
        if req.full_url.endswith("/v1/models"):
            return io.BytesIO(json.dumps({"data": [{"id": "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K"}]}).encode())
        payload = json.loads(req.data.decode())
        seen.append((payload.get("reasoning_effort"), payload["max_tokens"]))
        lines = [
            f"data: {json.dumps({'choices': [{'delta': {'reasoning_content': 'thinking...'}}]})}\n".encode(),
            *_sse(f"effort={payload.get('reasoning_effort')}"),
        ]
        return _FakeResponse(lines)

    monkeypatch.setattr(ai.urllib.request, "urlopen", fake_urlopen)
    cfg = config.load()
    assert cfg.llm_reasoning_effort == "low" and cfg.llm_daily_reasoning_effort == "xhigh" and cfg.llm_max_tokens == 16384
    cfg.llm_url = "http://mini:8000"
    # Online request defaults to low.
    assert "".join(ai.stream("steamer-lane", ai.SPOT_SYSTEM, "data", cfg, "nws|0")) == "effort=low"
    # Nightly prefill at xhigh upgrades an earlier online low overview.
    assert "".join(ai.stream("steamer-lane", ai.SPOT_SYSTEM, "data", cfg, "nws|0", reasoning=cfg.llm_daily_reasoning_effort)) == "effort=xhigh"
    # Subsequent online (low) requests reuse the cached nightly xhigh overview without calling the model.
    assert "".join(ai.stream("steamer-lane", ai.SPOT_SYSTEM, "data", cfg, "nws|0")) == "effort=xhigh"
    assert ai.cached("steamer-lane", ai.SPOT_SYSTEM, "nws|0", config.edition_start(), "http://mini:8000", "low")["text"] == "effort=xhigh"
    # Explicitly omitting reasoning_effort ("") bypasses the reasoning cache and omits the field.
    cfg_empty = config.Config(llm_url="http://mini:8000", llm_reasoning_effort="")
    assert "".join(ai.stream("steamer-lane", ai.SPOT_SYSTEM, "data", cfg_empty, "nws|0")) == "effort=None"
    assert seen == [("low", 16384), ("xhigh", 16384), (None, 16384)]

    monkeypatch.setenv("SURFSLOP_LLM_REASONING_EFFORT", "medium")
    monkeypatch.setenv("SURFSLOP_LLM_DAILY_REASONING_EFFORT", "high")
    loaded = config.load()
    assert loaded.llm_reasoning_effort == "medium" and loaded.llm_daily_reasoning_effort == "high"


def test_different_spots_stream_concurrently_and_same_spot_deduplicates(monkeypatch):
    state = {"active": 0, "peak": 0, "calls": 0}
    lock = threading.Lock()
    two_in_flight = threading.Event()
    release = threading.Event()

    def fake_urlopen(req, timeout=None):
        if req.full_url.endswith("/v1/models"):
            return io.BytesIO(json.dumps({"data": [{"id": "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K"}]}).encode())
        payload = json.loads(req.data.decode())
        spot_name = payload["messages"][1]["content"]

        def on_enter():
            with lock:
                state["calls"] += 1
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                if state["active"] >= 2:
                    two_in_flight.set()
            release.wait(timeout=3)

        def on_exit():
            with lock:
                state["active"] -= 1

        return _FakeResponse(_sse(f"overview for {spot_name}"), on_enter=on_enter, on_exit=on_exit)

    monkeypatch.setattr(ai.urllib.request, "urlopen", fake_urlopen)
    cfg = config.Config(llm_url="http://mini:8000")
    results = {}

    def run(key: str, spot: str):
        results[key] = "".join(ai.stream(spot, ai.SPOT_SYSTEM, spot, cfg, "nws|0"))

    # Two distinct spots plus a duplicate request for the first spot.
    threads = [
        threading.Thread(target=run, args=("a1", "steamer-lane")),
        threading.Thread(target=run, args=("b1", "ocean-beach")),
        threading.Thread(target=run, args=("a2", "steamer-lane")),
    ]
    for t in threads:
        t.start()
    assert two_in_flight.wait(timeout=3)  # steamer-lane and ocean-beach run concurrently
    time.sleep(0.05)  # give the duplicate steamer-lane thread a chance to hit the per-name lock
    release.set()
    for t in threads:
        t.join(timeout=5)

    assert state["peak"] == 2
    assert state["calls"] == 2  # the duplicate steamer-lane request read the cached copy
    assert results == {
        "a1": "overview for steamer-lane",
        "a2": "overview for steamer-lane",
        "b1": "overview for ocean-beach",
    }
