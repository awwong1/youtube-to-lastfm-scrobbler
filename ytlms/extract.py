"""Artist/track extraction: one interface, three backends.

* **rules**  -- the deterministic parser (``ytlms.parse``). Zero dependencies,
  instant, and correct for the common ``"Artist - Title"`` shape.
* **model**  -- a small *local* LLM (default: Qwen3-0.6B, Q4_K_M GGUF, run
  through llama.cpp) that reads the title + channel and returns
  ``{"artist", "track"}`` as JSON. The output is **grammar-constrained**
  (GBNF): the decoder can only emit valid JSON of exactly that shape, so
  there is no free-form text to clean up and no room for malformed output.
* **hybrid** -- rules first; the model adjudicates any parse that is not
  double-confirmed (split *and* channel match). The common path stays at
  zero latency and zero dependencies, and the model fixes the hard titles,
  e.g. ``"Folded - Kehlani (90's R&B Remix)"`` where the order is
  track-first and the real artist is named second.

The model backend is lazy: importing this module never imports llama_cpp,
and the weights are downloaded on first use (or via
``ytlms extract --download``) to ``~/.cache/ytlms/models/``. The model runs
on this machine (CPU is fine -- Q4_K_M 0.6B is ~400 MiB); nothing leaves it
except your normal Last.fm scrobble.
"""
from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Protocol

from ytlms.parse import (
    CONFIDENCE_LOW,
    CONFIDENCE_MEDIUM,
    Parsed,
    clean_title,
    parse_title,
)

# A text-in/text-out engine. The default implementation wraps llama_cpp;
# tests inject a fake with the same signature.
Engine = Callable[[str], str]

# Default: Qwen3-0.6B, 4-bit (Q4_K_M). The official Qwen GGUF repo only
# ships Q8_0 for this size, so we pull the widely-used unsloth mirror,
# whose file naming (<base>-<QUANT>.gguf) matches our resolver.
# Accepts "owner/repo", "owner/repo:QUANT", or a local .gguf path.
DEFAULT_MODEL_SPEC = "unsloth/Qwen3-0.6B-GGUF:Q4_K_M"
DEFAULT_QUANT = "Q4_K_M"
MODEL_CACHE_DIR = Path.home() / ".cache" / "ytlms" / "models"
HF_BASE = "https://huggingface.co"


class Extractor(Protocol):
    name: str

    def extract(self, title: str, channel: str = "") -> Parsed: ...


# -- model spec / download ----------------------------------------------------


def resolve_model(spec: str) -> tuple[str, str]:
    """Resolve a model spec to ``(repo_id, filename)``.

    * ``"owner/repo"``            -> ``("owner/repo", "<base>-Q4_K_M.gguf")``
    * ``"owner/repo:Q8_0"``       -> quant override
    * ``"/local/model.gguf"``     -> ``("", path)`` (local file, no download)
    """
    spec = (spec or "").strip() or DEFAULT_MODEL_SPEC
    # Local path? (An "owner/repo" also contains a slash, so we must
    # anchor on the start of the path, not just its contents.)
    if spec.endswith(".gguf") or spec.startswith(("/", "~", "./", "../")):
        return "", spec
    if ":" in spec:
        repo, quant = spec.split(":", 1)
    else:
        repo, quant = spec, DEFAULT_QUANT
    if "/" not in repo:
        raise ValueError(
            f"model spec {spec!r} must be 'owner/repo[:QUANT]' or a local path"
        )
    name = repo.rsplit("/", 1)[-1]
    # Repos are usually named "<model>-GGUF" while the files are named
    # "<model>-<QUANT>.gguf" -- drop the redundant suffix.
    if name.upper().endswith("-GGUF"):
        name = name[: -len("-GGUF")]
    return repo, f"{name}-{quant}.gguf"


def _stream(url: str, dest: Path) -> Path:
    """Stream ``url`` to ``dest`` (1 MiB chunks, one-line progress).

    A partial download never masquerades as a complete one (``.part``
    suffix until the very end).
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": "ytlms/0.1"})
    with urllib.request.urlopen(request, timeout=60) as response:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        last_mark = -1
        tmp = dest.with_name(dest.name + ".part")
        with tmp.open("wb") as out:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if total and (done >> 20) != last_mark:  # one line per MiB
                    last_mark = done >> 20
                    sys.stderr.write(
                        f"\rdownloading {dest.name}: {done / 1e6:6.1f} / "
                        f"{total / 1e6:.1f} MiB"
                    )
                    sys.stderr.flush()
    if total:
        sys.stderr.write("\n")
        sys.stderr.flush()
    tmp.rename(dest)
    return dest


def download_model(
    repo: str, filename: str, cache_dir: Path = MODEL_CACHE_DIR
) -> Path:
    """Fetch the GGUF from Hugging Face into the local model cache.

    Stdlib only. Some mirrors name files ``<base>.<QUANT>.gguf`` instead
    of ``<base>-<QUANT>.gguf`` (e.g. QuantFactory); a 404 falls back to
    that shape before giving up.
    """
    dest = cache_dir / filename
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    candidates = [filename]
    base, sep, quant = filename.rpartition("-")
    if sep and base:
        candidates.append(f"{base}.{quant}")

    last_exc: Exception | None = None
    for name in candidates:
        cached = cache_dir / name
        if cached.is_file() and cached.stat().st_size > 0:
            return cached
        url = f"{HF_BASE}/{repo}/resolve/main/{name}"
        try:
            return _stream(url, cached)
        except urllib.error.HTTPError as exc:  # noqa: PERF203
            last_exc = exc
            if exc.code != 404:
                raise
    assert last_exc is not None
    raise last_exc


# -- rules -------------------------------------------------------------------


class RuleExtractor:
    """The deterministic parser. Always available, zero dependencies."""

    name = "rules"

    def extract(self, title: str, channel: str = "") -> Parsed:
        return parse_title(title, channel or None)


# -- model -------------------------------------------------------------------


# GBNF grammar (llama.cpp): the decoder can only produce
# {"artist":"...","track":"..."} -- nothing else, ever.
JSON_GRAMMAR = r'''
root   ::= "{" ws "\"artist\"" ws ":" ws string "," ws "\"track\"" ws ":" ws string ws "}"
string ::= "\"" [^"\\]* "\""
ws     ::= [ \t\n]*
'''

_PROMPT_TEMPLATE = """You convert a music video title into an artist and a track name.
Respond with ONLY minified JSON in exactly this shape: {"artist":"...","track":"..."}

Rules:
- artist is the performer (a person or band); track is the song title.
- Any order is possible: "Artist - Title", "Title - Artist", "Title (Artist ...)". Use meaning, not position.
- If a performer is named inside the title (e.g. "Folded - Kehlani (...)", "Cover by X", "ft. X"), that performer is the artist.
- Production qualifiers are NOT part of the track name: Official, Official Video, Official Music Video, Official Visualizer, Lyrics, Lyric Video, Audio, 4K, HD, Remaster(ed).
- Version qualifiers ARE part of the track name: (Acoustic), (Explicit), (Live Performance), (90's R&B Remix), (Cover ...).
- Use the channel name as a strong hint when it is a real artist.
- Never invent names that are not present in the title or channel.
- If it is not a music video, leave artist empty.

Examples:
title="Daft Punk - Get Lucky (Official Video)" channel="Daft Punk"
=> {"artist":"Daft Punk","track":"Get Lucky"}
title="Folded - Kehlani (90's R&B Remix)" channel="Ho11is"
=> {"artist":"Kehlani","track":"Folded (90's R&B Remix)"}
title="Naïka - BARELY, BARELY (Official Visualizer)" channel="Naïka"
=> {"artist":"Naïka","track":"BARELY, BARELY"}
title="Woman (Doja Cat Cover for GRAMMY'S Reimagined)" channel="Naïka"
=> {"artist":"Naïka","track":"Woman (Doja Cat Cover for GRAMMY'S Reimagined)"}
title="my vlog about my cat" channel="some channel"
=> {"artist":"","track":"my vlog about my cat"}

title="__TITLE__" channel="__CHANNEL__"
=>"""


def _prompt(title: str, channel: str) -> str:
    # Token replacement (not str.format): the template is full of literal
    # JSON braces, which .format() would try to interpret as fields.
    flat = " ".join((title or "").split())
    chan = " ".join((channel or "").split())
    return _PROMPT_TEMPLATE.replace("__TITLE__", flat).replace("__CHANNEL__", chan)


class ModelExtractor:
    """Structured extraction with a small local LLM (llama.cpp + GGUF).

    The response is grammar-constrained JSON (GBNF), so it is always
    ``{"artist": "...", "track": "..."}`` -- there is no free text to
    parse and no way for the model to drift off-format.

    ``engine`` is a ``prompt -> text`` callable. When omitted it is built
    lazily on first use from ``llama_cpp`` (so merely importing ytlms, or
    using the rules backend, never touches the heavy dependencies).
    """

    name = "model"

    def __init__(
        self,
        model_spec: str = DEFAULT_MODEL_SPEC,
        max_tokens: int = 64,
        engine: Engine | None = None,
    ) -> None:
        self.model_spec = model_spec
        self.max_tokens = max_tokens
        self._engine = engine
        # The intake server handles each beat on its own thread, and a llama.cpp
        # context is NOT thread-safe: two beats arriving close together could
        # sample the shared context concurrently (observed crash:
        # GGML_ASSERT(logits != nullptr) in llama_sampler_sample, aborting the
        # whole process). Serialize every inference on this instance.
        self._lock = threading.Lock()

    # -- engine ---------------------------------------------------------------

    def _call_engine(self, prompt: str) -> str:
        """Thread-safe engine call (one inference at a time per model)."""
        with self._lock:
            return self._get_engine()(prompt)

    def _resolve_path(self) -> Path:
        repo, filename = resolve_model(self.model_spec)
        if not repo:
            path = Path(filename).expanduser()
            if not path.is_file():
                raise FileNotFoundError(f"model file not found: {path}")
            return path
        return download_model(repo, filename)

    def _get_engine(self) -> Engine:
        if self._engine is not None:
            return self._engine
        try:
            import llama_cpp  # noqa: F401  (optional extra)
        except ImportError as exc:  # pragma: no cover - env dependent
            raise RuntimeError(
                "the model backend needs the optional extra: "
                "uv pip install -e .[model]  (llama-cpp-python)"
            ) from exc
        import llama_cpp

        path = self._resolve_path()
        # A 0.6B model at Q4_K_M needs ~400 MiB. 1024 tokens of context is
        # plenty for the few-shot prompt (~500 tokens) + a long title + the
        # grammar-capped 64-token answer, and stays cheap on CPU/Metal.
        llm = llama_cpp.Llama(model_path=str(path), n_ctx=1024, verbose=False)
        # Grammar-constrained decoding: llama-cpp-python 0.3.x wants a
        # LlamaGrammar object; older releases accepted the raw GBNF
        # string directly. Support both so any install works.
        grammar: object = JSON_GRAMMAR
        llama_grammar = getattr(llama_cpp, "LlamaGrammar", None)
        if llama_grammar is not None:
            grammar = llama_grammar.from_string(JSON_GRAMMAR)

        def engine(prompt: str) -> str:
            out = llm.create_completion(
                prompt,
                grammar=grammar,
                max_tokens=self.max_tokens,
                temperature=0.0,
            )
            return out["choices"][0]["text"]

        self._engine = engine
        return engine

    def warmup(self) -> None:
        """Pre-download + load the model (e.g. `ytlms extract --download`)."""
        self._get_engine()

    # -- extraction -----------------------------------------------------------

    def extract(self, title: str, channel: str = "") -> Parsed:
        method = f"model({self.model_spec})"
        try:
            raw = self._call_engine(_prompt(title, channel))
            data = json.loads(raw)
        except Exception as exc:  # noqa: BLE001 - any model hiccup degrades to low
            return Parsed("", (title or "").strip(), CONFIDENCE_LOW, f"model-error: {exc}")
        artist = str(data.get("artist", "")).strip()
        # Belt and braces: even if the model leaves a production tag in the
        # track, the deterministic stripper removes it. Version qualifiers
        # like (Acoustic) or (90's R&B Remix) survive clean_title.
        track = clean_title(str(data.get("track", "")).strip()) or (title or "").strip()
        if not artist:
            return Parsed("", track, CONFIDENCE_LOW, method + ": no artist found")
        return Parsed(artist, track, CONFIDENCE_MEDIUM, method)


# -- hybrid ------------------------------------------------------------------


class HybridExtractor:
    """Rules first; the local model adjudicates the rest.

    A rules parse is trusted as-is only when it is double-confirmed
    (``"Artist - Title"`` split *and* the artist matches the channel --
    two independent sources agreeing). Everything else -- a split without
    channel agreement (track-first titles like ``"Folded - Kehlani
    (90's R&B Remix)"``), channel-as-artist guesses, bare titles -- is
    handed to the model. If the model is unavailable (extra not installed)
    or errors, the rules result stands unchanged.
    """

    name = "hybrid"

    def __init__(
        self,
        model_spec: str = DEFAULT_MODEL_SPEC,
        max_tokens: int = 64,
        engine: Engine | None = None,
    ) -> None:
        self.rules = RuleExtractor()
        self.model = ModelExtractor(model_spec, max_tokens, engine)

    def extract(self, title: str, channel: str = "") -> Parsed:
        base = self.rules.extract(title, channel)
        from ytlms.parse import CONFIDENCE_HIGH

        if base.confidence == CONFIDENCE_HIGH:
            return base
        try:
            candidate = self.model.extract(title, channel)
        except Exception:  # noqa: BLE001 - model unavailable -> rules stand
            return base
        if candidate.artist and candidate.confidence != CONFIDENCE_LOW:
            return Parsed(
                candidate.artist,
                candidate.track,
                candidate.confidence,
                f"{base.method} -> {candidate.method}",
            )
        return base


# -- factory -----------------------------------------------------------------


def get_extractor(
    config, backend: str | None = None
) -> Extractor:  # noqa: ANN001 - avoids a typing-only config import
    which = (backend or getattr(config, "extract_backend", "rules") or "rules").lower()
    model = getattr(config, "extract_model", DEFAULT_MODEL_SPEC)
    max_tokens = int(getattr(config, "extract_max_tokens", 64))
    if which == "rules":
        return RuleExtractor()
    if which == "model":
        return ModelExtractor(model, max_tokens)
    if which == "hybrid":
        return HybridExtractor(model, max_tokens)
    raise ValueError(
        f"unknown extract.backend {which!r} (expected rules|hybrid|model)"
    )
