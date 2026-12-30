"""The written overview, by a local model (inference-switchboard, OpenAI-compatible chat API).

The model gets the fused numbers and every source's own numbers as a terse block (text.py) and
writes three short paragraphs. Up to four overviews stream at once (Muse Glimmer 1.5 on Splash
serves four short requests concurrently); concurrent requests for the same overview wait on the
first and read its cached copy. An overview is written once per edition (config.edition_start: each
morning at 4) and kept for the day; it is written again only if the set of sources behind it or
the configured model endpoint changes, or if a higher reasoning level is requested (the 4 AM daily
edition prefills at `xhigh`, and online views at `low` reuse that cached overview). The daily
edition (daily.py) writes the home page's spots ahead of time. Public overviews (`--public`) are
written from the open sources under their own names, so a private overview can never be served to
the public. With no model reachable the page simply has no overview.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.request

from . import config, net, text

SPOT_SYSTEM = """You are a Bay Area surf forecaster. A surfer will read your note to decide when to paddle out at one spot this week.
You are given the fused forecast, each source's own numbers, and, when available, the written forecasts of Surfline's forecaster and of surf-forecast.com. Combine all of it into one overview: lean on the forecaster for the next day or two, on the fused numbers for the rest of the week. Write in your own words; never quote the written forecasts.
Write exactly three short paragraphs, each starting with its bold label:
**Bottom line:** the week in one or two sentences: size trend and the best day.
**Best windows:** two or three specific day-and-time windows, with the wave size, wind and tide that make them good.
**Heads up:** where the sources disagree, in numbers or in their written forecasts (name them), low-confidence days, and anything unsafe or too big for this spot.
Rules: use only the data given; feet for wave size; waves over 4 ft are not for beginners and over 10 ft are for experts only, whatever the spot; no preamble, no lists, no closing line; under 150 words in total."""

REGION_SYSTEM = """You are a Bay Area surf forecaster. Surfers will read your note to pick where and when to surf over the next days, between Santa Cruz and San Francisco.
Write exactly two short paragraphs, each starting with its bold label:
**Where to go:** the best spot-and-day combinations, with wave size and time of day; say which spots suit beginners and which are for experienced surfers on the bigger days.
**Skip:** spots or days that are too big, blown out or uncertain.
Rules: use only the data given; feet for wave size; waves over 4 ft are not for beginners and over 10 ft are for experts only, whatever the spot; no preamble, no lists, no closing line; under 110 words in total."""

MAX_CONCURRENT = 4  # Muse Glimmer 1.5 on Splash serves up to 4 short requests at once
EFFORT_RANK = {"": 0, "none": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5}
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)
_locks: dict = {}
_guard = threading.Lock()
_model: dict = {}


def _name_lock(name: str) -> threading.Lock:
    with _guard:
        return _locks.setdefault(name, threading.Lock())


class Unavailable(Exception):
    pass


def _model_id(base: str) -> str:
    if base not in _model:
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{base}/v1/models", headers={"User-Agent": net.USER_AGENT}),
                                        timeout=5) as r:
                _model[base] = json.load(r)["data"][0]["id"]
        except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError) as e:
            raise Unavailable(f"the local model at {base} isn't answering") from e
    return _model[base]


def _cache_path(name: str):
    return config.cache_dir("ai") / f"{name}.json"


def _effort_satisfies(have: str, want: str) -> bool:
    """True when a cached overview written at `have` satisfies a request asking for `want`.

    A nightly `xhigh` overview satisfies an online `low` request so live views reuse the 4 AM
    edition instead of downgrading it, while a nightly `xhigh` pass still upgrades an earlier
    online `low` overview.
    """
    have, want = have.strip(), want.strip()
    if have == want:
        return True
    if not want:
        return False
    if have in EFFORT_RANK and want in EFFORT_RANK:
        return EFFORT_RANK[have] >= EFFORT_RANK[want]
    return False


def cached(name: str, system: str, shape: str = "", since: float = 0.0, url: str = "",
           reasoning: str = "") -> dict | None:
    """The stored overview, if it was written to the same instructions, from the same sources
    (`shape`), in the current edition (`since`), by the same model endpoint and at least the
    requested reasoning effort."""
    try:
        entry = json.loads(_cache_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if entry.get("system") != _digest(system) or entry.get("shape", "") != shape:
        return None  # the instructions or the sources changed: write a new one
    if url and (entry.get("url") != url or not _effort_satisfies(entry.get("reasoning_effort", ""), reasoning)):
        return None  # switched to a different model/port or asked for stronger reasoning: write a new one
    if entry.get("generated", 0) < since:
        return None  # yesterday's
    return entry


def _digest(words: str) -> str:
    return hashlib.sha1(words.encode()).hexdigest()


def stream(name: str, system: str, block: str, cfg: config.Config, shape: str = "",
           reasoning: str | None = None):
    """Yields the overview piece by piece, then stores it. Raises Unavailable before the first piece."""
    since = config.edition_start(cfg.daily_at)
    base = cfg.llm_url.rstrip("/")
    effort = (cfg.llm_reasoning_effort if reasoning is None else reasoning).strip()
    hit = cached(name, system, shape, since, base, effort)
    if hit:
        yield hit["text"]
        return
    if not base:
        raise Unavailable("the AI overview is switched off (llm_url is empty)")
    model = _model_id(base)
    payload = {
        "model": model, "stream": True, "temperature": 0.3, "max_tokens": cfg.llm_max_tokens,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": block}],
    }
    if effort:
        payload["reasoning_effort"] = effort
    body = json.dumps(payload).encode()
    request = urllib.request.Request(f"{base}/v1/chat/completions", data=body, headers={
        "Content-Type": "application/json", "User-Agent": net.USER_AGENT})
    with _name_lock(name):
        hit = cached(name, system, shape, since, base, effort)  # someone else may have written it while we waited
        if hit:
            yield hit["text"]
            return
        started, parts = time.time(), []
        with _slots:
            try:
                response = urllib.request.urlopen(request, timeout=180)
            except (urllib.error.URLError, OSError) as e:
                _model.pop(base, None)
                raise Unavailable(f"the local model didn't answer ({getattr(e, 'reason', e)})") from e
            with response:
                for raw in response:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:") or line == "data: [DONE]":
                        continue
                    try:
                        delta = json.loads(line[5:])["choices"][0].get("delta", {}).get("content")
                    except (ValueError, KeyError, IndexError):
                        continue
                    if delta:
                        parts.append(delta)
                        yield delta
        written = "".join(parts).strip()
        if written:
            config.write_private(_cache_path(name), json.dumps({
                "system": _digest(system), "shape": shape, "text": written, "model": model,
                "url": base, "reasoning_effort": effort, "generated": int(time.time()),
                "seconds": round(time.time() - started, 1)}))


def _shape(data: dict) -> str:
    """Which sources stand behind the numbers, and how many written forecasts came with them."""
    return ",".join(s["id"] for s in data["sources"] if s["ok"]) + f"|{len(data.get('writeups', []))}"


def _name(data: dict, name: str) -> str:
    return ("pub-" if data.get("public") else "") + name


def spot_stream(data: dict, cfg: config.Config, reasoning: str | None = None):
    return stream(_name(data, data["spot"]["id"]), SPOT_SYSTEM, text.ai_block(data), cfg, _shape(data), reasoning)


def region_stream(overview: dict, cfg: config.Config, reasoning: str | None = None):
    return stream(_name(overview, "_region"), REGION_SYSTEM, text.region_block(overview), cfg, _shape(overview), reasoning)


def spot_cached(data: dict, cfg: config.Config | None = None, reasoning: str | None = None) -> dict | None:
    cfg = cfg or config.load()
    effort = (cfg.llm_reasoning_effort if reasoning is None else reasoning).strip()
    return cached(_name(data, data["spot"]["id"]), SPOT_SYSTEM, _shape(data),
                  config.edition_start(cfg.daily_at), cfg.llm_url.rstrip("/"), effort)


def region_cached(overview: dict, cfg: config.Config | None = None, reasoning: str | None = None) -> dict | None:
    cfg = cfg or config.load()
    effort = (cfg.llm_reasoning_effort if reasoning is None else reasoning).strip()
    return cached(_name(overview, "_region"), REGION_SYSTEM, _shape(overview),
                  config.edition_start(cfg.daily_at), cfg.llm_url.rstrip("/"), effort)


def write(generator) -> str | None:
    """Run a stream to the end; None when the model is unavailable."""
    try:
        return "".join(generator).strip() or None
    except Unavailable:
        return None
