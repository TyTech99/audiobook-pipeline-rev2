"""Requirement-5 reader-coverage guard for the #181 declaration slice.

Every declared key in this slice must either have a reader in run.py or be
absent. The allowlist is for keys intentionally consumed by another component;
it is empty here — all scoped keys belong to this recipe's runtime.
"""

import inspect
import pathlib
import re
import sys

import yaml

RECIPE_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RECIPE_ROOT))
sys.path.insert(0, str(RECIPE_ROOT.parent))
sys.modules.pop("run", None)
import run  # noqa: E402

# Documented allowlist: {} — no scoped declaration is consumed elsewhere.
ALLOWLIST: dict[str, str] = {}

READERS = {
    "tts.chunk_size": "declared_chunk_size",
    "tts.seed": "declared_seed",
    "tts.engine_flags.parallel_workers": "parallel_workers",
    "model.repo": "declared_model_repo",
    "model.revision": "declared_model_revision",
    "tts.sample_rate": "declared_sample_rate",
    "styles.prompt": "declared_style_prompt",
}

# Deleted declarations: no component reads them; packaging.yaml owns the
# output bitrate/format and the duplicate cover max_size.
REMOVED = {
    "packaging.cover_art.min_size": ("recipe.yaml", ("packaging", "cover_art", "min_size")),
    "packaging.cover_art.max_size": ("recipe.yaml", ("packaging", "cover_art", "max_size")),
    "tts.bitrate": ("recipe.yaml", ("tts", "bitrate")),
    "tts.format": ("recipe.yaml", ("tts", "format")),
    "formats.m4b.cover_art.max_size": ("packaging.yaml", ("formats", "m4b", "cover_art", "max_size")),
}


def _load(name):
    return yaml.safe_load((RECIPE_ROOT / name).read_text()) or {}


def _declared(config, path):
    node = config
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


EXPECTED_TTS_KEYS = {
    "sample_rate", "synthesis_mode", "speed", "priming", "priming_tail_ms",
    "priming_whole_max_ms", "overlap_ms", "chunk_size", "voice", "voices",
    "seed", "engine_flags",
}
EXPECTED_STYLE_KEYS = {"name", "description", "prompt"}


def test_scoped_declarations_have_readers():
    manifest = _load("recipe.yaml")
    packaging = _load("packaging.yaml")
    assert not (set(READERS) & set(ALLOWLIST)), "allowlisted keys must not claim run.py readers"
    for key, reader_name in READERS.items():
        parts = key.split(".")
        if key.startswith("formats."):
            assert _declared(packaging, parts), f"{key}: declared key missing from packaging.yaml"
        elif parts[0] == "styles":
            assert all("prompt" in entry for entry in manifest.get("styles", [])), (
                f"{key}: every style must declare a prompt"
            )
        else:
            assert _declared(manifest, parts), f"{key}: declared key missing from recipe.yaml"
        reader = getattr(run, reader_name, None)
        assert reader is not None, f"{key}: run.py has no reader {reader_name}()"
        body = inspect.getsource(reader)
        leaf = key.split(".")[-1]
        assert re.search(r"['\"]" + re.escape(leaf) + r"['\"]", body), (
            f"{key}: {reader_name}() does not read the declaration {leaf!r}"
        )


def test_no_unread_keys_in_scoped_sections():
    """A new key with no declared reader fails the suite (planted-key proof)."""
    manifest = _load("recipe.yaml")
    extra_tts = set(manifest["tts"]) - EXPECTED_TTS_KEYS
    assert not extra_tts, f"tts keys with no declared reader: {sorted(extra_tts)}"
    for style in manifest.get("styles", []):
        extra = set(style) - EXPECTED_STYLE_KEYS
        assert not extra, f"styles[] keys with no declared reader: {sorted(extra)}"


def test_dead_scoped_declarations_are_gone():
    configs = {name: _load(name) for name in ("recipe.yaml", "packaging.yaml")}
    for key, (name, path) in REMOVED.items():
        assert not _declared(configs[name], path), f"{name} still declares dead key {key}"
