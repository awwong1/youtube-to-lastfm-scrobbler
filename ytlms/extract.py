"""Artist/track extraction: one interface, two backends.

* **rules**  -- the deterministic parser (``ytlms.parse``). Zero dependencies,
  instant, and correct for the common ``"Artist - Title"`` shape.
* **model**  -- a small *local* text model (``transformers``) that reads the
  title and returns ``{artist, track, confidence}`` as JSON. Handles the cases
  rules gets wrong, e.g. ``"Folded - Kehlani (90's R&B Remix)"`` where the
  title order is track-first and the real artist is buried in a parenthetical.

``hybrid`` (the recommended mode once the model is installed) runs rules
first and only consults the model when rules are low-confidence or find no
artist, so the common path stays fast and dependency-free.

The model backend is lazy: importing this module never imports transformers.
The model runs on this machine; nothing is sent anywhere except your normal
Last.fm scrobble.
"""
from __future__ import annotations

import json
from typing import Callable, Protocol

from ytlms.parse import (
    CONFIDENCE_HIGH,
    CONFIDENCE_LOW,
    CONFIDENCE_MEDIUM,
    Parsed,
    parse_title,
)

# A text-in/text-out engine. The default implementation wraps transformers;
# tests inject a fake with the same signature.
Engine = Callable[[str], str]


class Extractor(Protocol):
    name: str

    def extract(self, title: str, channel: str = "") -> Parsed: ...


# -- rules -------------------------------------------------------------------


class RuleExtractor:
    """The deterministic parser. Always available, zero dependencies."""

    name = "rules"

    def extract(self, title: str, channel: str = "") -> Parsed:
        return parse_title(title, channel or None)


# -- model -------------------------------------------------------------------

_PREAMBLE = """You extract the musical artist and the track name from a video title.
Rules:
- artist = the performer (a person or band). track = the song title.
- "Artist - Title", "Title - Artist" and "Artist: Title" are all valid orders; use meaning, not position.
- Names in parentheses are usually qualifiers (Official Video, 4K Remaster), but if a performer is named there (Cover by X, Remix by X, ft. X), use that performer as the artist.
- For a DJ mix or playlist, artist = the DJ named in the title, track = the mix name.
- Use the channel name as a strong hint when it is a real artist.
- Never invent names that are not present in the title or channel.
- If the title is not a music video, leave artist empty and set confidence 0.
confidence: 1.0 = certain, 0.5 = a reasonable guess, 0.0 = not music.
Return ONLY minified JSON, no other text: {"artist":"...","track":"...","confidence":0.0,"reason":"..."}

Examples:
title="Daft Punk - Get Lucky (Official Video)" channel="Daft Punk" => {"artist":"Daft Punk","track":"Get Lucky","confidence":1.0,"reason":"title order artist-first, channel matches"}
title="Woman (Doja Cat Cover for GRAMMY'S Reimagined)" channel="Naïka" => {"artist":"Naïka","track":"Woman","confidence":0.8,"reason":"channel is the performer, Doja Cat is the original artist"}
title="Folded - Kehlani (90's R&B Remix)" channel="Folded" => {"artist":"Kehlani","track":"Folded (90's R&B Remix)","confidence":0.7,"reason":"track-first order; Kehlani named in the parenthetical is the performer"}
title="my vlog about my cat" channel="some channel" => {"artist":"","track":"my vlog about my cat","confidence":0.0,"reason":"not a music video"}
"""


def _extract_json_block(text: str) -> str:
    """Return the first balanced {...} block in text (model outputs vary)."""
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in model output")
    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise ValueError("unbalanced JSON in model output")


def _confidence_bucket(value: object) -> str:
    try:
        score = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return CONFIDENCE_LOW
    if score >= 0.7:
        return CONFIDENCE_HIGH
    if score >= 0.4:
        return CONFIDENCE_MEDIUM
    return CONFIDENCE_LOW


class ModelExtractor:
    """Structured extraction with a small local instruct model.

    ``engine`` is a ``prompt -> text`` callable. When omitted it is built
    lazily from ``transformers`` on first use (so merely importing ytlms, or
    using the rules backend, never touches the heavy dependencies).
    """

    name = "model"

    def __init__(
        self,
        model_name: str = "Qwen2.5-0.5B-Instruct",
        max_tokens: int = 96,
        engine: Engine | None = None,
    ) -> None:
        self.model_name = model_name
        self.max_tokens = max_tokens
        self._engine = engine
        self._built = False

    # -- engine ---------------------------------------------------------------

    def _get_engine(self) -> Engine:
        if self._engine is not None:
            return self._engine
        try:
            import torch  # noqa: F401  (needed to pick a device)
            from transformers import AutoModelForCausalLM, AutoTokenizer
        except ImportError as exc:  # pragma: no cover - env dependent
            raise RuntimeError(
                "the model backend needs the optional extra: "
                "uv pip install -e .[model]  (transformers + torch)"
            ) from exc

        device = "mps" if torch.backends.mps.is_available() else "cpu"
        tokenizer = AutoTokenizer.from_pretrained(self.model_name)
        model = AutoModelForCausalLM.from_pretrained(self.model_name)
        model.to(device).eval()

        def engine(prompt: str) -> str:
            messages = [{"role": "user", "content": prompt}]
            text = tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True
            )
            inputs = tokenizer([text], return_tensors="pt").to(device)
            with torch.inference_mode():
                out = model.generate(
                    **inputs,
                    max_new_tokens=self.max_tokens,
                    do_sample=False,
                    temperature=1.0,
                    pad_token_id=tokenizer.eos_token_id,
                )
            return tokenizer.decode(
                out[0][inputs["input_ids"].shape[1] : :], skip_special_tokens=True
            )

        self._engine = engine
        self._built = True
        return engine

    def warmup(self) -> None:
        """Pre-download/load the model (e.g. `ytlms extract --download`)."""
        self._get_engine()

    # -- extraction -----------------------------------------------------------

    def extract(self, title: str, channel: str = "") -> Parsed:
        prompt = _PREAMBLE + (
            f'title="{title}" channel="{channel}" =>'
        )
        try:
            raw = self._get_engine()(prompt)
            data = json.loads(_extract_json_block(raw))
            artist = str(data.get("artist", "")).strip()
            track = str(data.get("track", "")).strip() or title.strip()
            confidence = _confidence_bucket(data.get("confidence", 0.0))
            reason = str(data.get("reason", "")).strip()[:120]
            method = f"model({self.model_name})" + (f": {reason}" if reason else "")
            if not artist:
                return Parsed("", track, CONFIDENCE_LOW, method)
            return Parsed(artist, track, confidence, method)
        except Exception as exc:  # noqa: BLE001 - any model hiccup degrades to low
            return Parsed("", title.strip(), CONFIDENCE_LOW, f"model-error: {exc}")


# -- hybrid ------------------------------------------------------------------


class HybridExtractor:
    """Rules first; the local model only when rules are not confident.

    Keeps the common path at zero-latency/zero-dependency while still fixing
    the hard titles. If the model is unavailable (not installed), the rules
    result is returned unchanged.
    """

    name = "hybrid"

    def __init__(
        self,
        model_name: str = "Qwen2.5-0.5B-Instruct",
        max_tokens: int = 96,
        engine: Engine | None = None,
    ) -> None:
        self.rules = RuleExtractor()
        self.model = ModelExtractor(model_name, max_tokens, engine)

    def extract(self, title: str, channel: str = "") -> Parsed:
        base = self.rules.extract(title, channel)
        if base.artist and base.confident:
            return base
        try:
            candidate = self.model.extract(title, channel)
        except Exception:  # noqa: BLE001 - model unavailable -> rules stand
            return base
        if candidate.artist and candidate.confidence != CONFIDENCE_LOW:
            note = f"{base.method} -> {candidate.method}"
            return Parsed(
                candidate.artist, candidate.track, candidate.confidence, note
            )
        return base


# -- factory -----------------------------------------------------------------


def get_extractor(
    config, backend: str | None = None
) -> Extractor:  # noqa: ANN001 - avoids a typing-only config import
    which = (backend or getattr(config, "extract_backend", "rules") or "rules").lower()
    model = getattr(config, "extract_model", "Qwen2.5-0.5B-Instruct")
    max_tokens = getattr(config, "extract_max_tokens", 96)
    if which == "rules":
        return RuleExtractor()
    if which == "model":
        return ModelExtractor(model, max_tokens)
    if which == "hybrid":
        return HybridExtractor(model, max_tokens)
    raise ValueError(
        f"unknown extract.backend {which!r} (expected rules|hybrid|model)"
    )
