"""Extract exact story portrait sprites from an installed game."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import zlib
from pathlib import Path, PurePosixPath

from vntts_artifacts.atomic_io import atomic_write_bytes, atomic_write_json
from vntts_artifacts.file_integrity import sha256_file

from r1999extractor.index_checksums import index_sha256, index_signature
from r1999extractor.reverse1999_aliases import voice_character_for_speaker
from r1999extractor.reverse1999_config import (
    Reverse1999ConfigError,
    game_resource_roots,
    load_config_directory,
)
from r1999extractor.source_audio_progress import report_source_audio_progress

INDEX_SCHEMA = "r1999.story-portrait-sources"
INDEX_VERSION = 1
CHARACTERS_SCHEMA = "r1999.story-portraits"
CHARACTERS_VERSION = 1
STORY_HEAD_DIRECTORY = "singlebg/headicon_small"
STORY_HEAD_PREFIX = "story-"
PORTRAIT_BUNDLE_NAMES = (
    hashlib.md5(b"singlebg/headicon_room", usedforsecurity=False).hexdigest() + ".dat",
    # Legacy bundle hints; manifest routing discovers update shards.
    "ac7537266c12805233251be3166bcf13.dat",
    "f1b6e5893c3d4c416aefa5b88a18b8eb.dat",
)


class StoryPortraitError(RuntimeError):
    """Installed portrait sprites cannot be extracted safely."""


def existing_story_portraits(story_index):
    """Return the published manifest only while story, assets and PNGs still match."""
    story_index = Path(story_index).expanduser().resolve()
    output = story_index.parent / "portraits"
    try:
        if output.is_symlink():
            return None
        path = output / "characters.json"
        cache_path = output / "characters.sources.json"
        if path.is_symlink() or cache_path.is_symlink():
            return None
        document = json.loads(path.read_text(encoding="utf-8"))
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(document, dict) or not isinstance(cache, dict):
            return None
        if cache.get("manifest_signature") != list(index_signature(path)) or not isinstance(
            cache.get("portrait_signatures"), dict
        ):
            return None
        metadata = _story_metadata(story_index)
        bundle = Path(metadata["source_bundle"]).expanduser().resolve()
        if (
            document.get("schema") != CHARACTERS_SCHEMA
            or document.get("schema_version") != CHARACTERS_VERSION
            or document.get("story_index_sha256") != index_sha256(story_index)
            or cache.get("story_index_sha256") != document["story_index_sha256"]
            or not cache.get("complete")
            or not _inventory_matches(bundle.parent, cache.get("source_files"))
            or not _external_sources_match(cache.get("external_sources"))
        ):
            return None
        portraits = document["portraits"]
        characters = document["characters"]
        if not isinstance(portraits, dict) or not isinstance(characters, dict):
            return None
        for filename, digest in portraits.items():
            if (
                not isinstance(filename, str)
                or not _safe_leaf(filename)
                or not filename.startswith(STORY_HEAD_PREFIX)
                or not filename.endswith(".png")
                or (output / filename).is_symlink()
                or list(index_signature(output / filename))
                != cache.get("portrait_signatures", {}).get(filename)
            ):
                return None
        if any(
            not isinstance(name, str) or filename not in portraits
            for name, filename in characters.items()
        ):
            return None
        return path
    except (OSError, ValueError, KeyError, TypeError, StoryPortraitError):
        return None


def prepare_story_portraits(story_index, *, progress=None):
    """Publish exact story heads and config-backed character defaults without audio.

    StoryView loads headicon_small sprites; other head namespaces reuse the same
    numeric names for different artwork. Prefix published names so legacy voice
    preparation cannot overwrite these images. Missing optional assets are omitted.
    """
    story_index = Path(story_index).expanduser().resolve()
    output = story_index.parent / "portraits"
    report_source_audio_progress(progress, "portraits", 0, 0)
    if output.is_symlink():
        raise StoryPortraitError("Portrait output directory must not be a symlink")
    cached = existing_story_portraits(story_index)
    if cached is not None:
        report_source_audio_progress(progress, "portraits", 0, 0, "publishing")
        return cached
    metadata = _story_metadata(story_index)
    source_bundle = metadata.get("source_bundle")
    if not isinstance(source_bundle, str) or not source_bundle.strip():
        raise StoryPortraitError("Story index does not identify its installed source bundle")
    bundles = Path(source_bundle).expanduser().resolve().parent
    all_routes = _manifest_portrait_bundles(bundles, None, STORY_HEAD_DIRECTORY)
    before = _source_inventory(bundles, all_routes)
    story_digest = index_sha256(story_index)
    requested = set()
    story_characters = set()
    with story_index.open(encoding="utf-8") as source:
        next(source)
        for raw in source:
            row = json.loads(raw)
            if not isinstance(row, dict):
                raise StoryPortraitError("Story index line must be an object")
            story_characters.update(
                name
                for name in (row.get("speaker"), row.get("voice_character"))
                if isinstance(name, str)
            )
            portrait = row.get("portrait")
            if portrait:
                try:
                    requested.add(_portrait_filename(portrait))
                except StoryPortraitError:
                    # Editor typos must not invalidate unrelated game portraits.
                    continue
    characters, skin_heads, configured = _configured_character_heads(
        bundles.parent / "configs", story_characters
    )
    requested.update(skin_heads)
    requested.update(characters.values())
    routes = (
        None
        if all_routes is None
        else {name: values for name, values in all_routes.items() if name in requested}
    )
    # Manifest absence is not a reason to search every installed archive. Only
    # the game's known logical head bundles are safe fallback routes.
    if routes is None:
        names = (STORY_HEAD_DIRECTORY, STORY_HEAD_DIRECTORY + "_basics")
        candidates = {
            hashlib.md5(name.encode(), usedforsecurity=False).hexdigest() + ".dat" for name in names
        }
        routes = {filename: candidates for filename in requested}
    else:
        # Conflicting declarations cannot choose artwork by arbitrary bundle order.
        routes = {filename: names for filename, names in routes.items() if len(names) == 1}
    by_bundle = {}
    external_sources = {}
    bundle_names = set().union(set(), *routes.values())
    resolved_bundles = _resolve_portrait_bundles(bundles, bundle_names, external_sources)
    for filename, names in routes.items():
        for name in names:
            if name in resolved_bundles:
                by_bundle.setdefault(resolved_bundles[name], set()).add(filename)
    report_source_audio_progress(progress, "portraits", 0, len(by_bundle))
    payloads = {}
    for position, (bundle, filenames) in enumerate(sorted(by_bundle.items()), 1):
        found = _portraits_from_bundle(bundle, filenames, _load_environment)
        for filename, payload in found.items():
            if filename in payloads and payloads[filename] != payload:
                raise StoryPortraitError(f"Conflicting story portrait sprite: {filename}")
            payloads[filename] = payload
        report_source_audio_progress(progress, "portraits", position, len(by_bundle))
    if (
        not _inventory_matches(bundles, before)
        or not _external_sources_match(external_sources)
        or story_digest != index_sha256(story_index)
    ):
        raise StoryPortraitError("Installed portrait sources changed during extraction")
    output.mkdir(parents=True, exist_ok=True)
    destinations = [output / (STORY_HEAD_PREFIX + filename) for filename in payloads]
    destinations += [output / "characters.json", output / "characters.sources.json"]
    if any(path.is_symlink() for path in destinations):
        raise StoryPortraitError("Portrait output files must not be symlinks")
    report_source_audio_progress(
        progress, "portraits", len(by_bundle), len(by_bundle), "publishing"
    )
    hashes = {}
    for filename, payload in sorted(payloads.items()):
        published = STORY_HEAD_PREFIX + filename
        atomic_write_bytes(output / published, payload)
        hashes[published] = hashlib.sha256(payload).hexdigest()
    digest = story_digest
    document = {
        "schema": CHARACTERS_SCHEMA,
        "schema_version": CHARACTERS_VERSION,
        "story_index_sha256": digest,
        "portraits": hashes,
        "characters": {
            name: STORY_HEAD_PREFIX + filename
            for name, filename in sorted(characters.items())
            if STORY_HEAD_PREFIX + filename in hashes
        },
    }
    path = atomic_write_json(output / "characters.json", document)
    atomic_write_json(
        output / "characters.sources.json",
        {
            "story_index_sha256": digest,
            "source_files": before,
            "external_sources": external_sources,
            "manifest_signature": list(index_signature(path)),
            "complete": configured and set().union(set(), *by_bundle.values()) <= payloads.keys(),
            "portrait_signatures": {name: list(index_signature(output / name)) for name in hashes},
        },
    )
    return path


def _story_metadata(story_index):
    try:
        with story_index.open(encoding="utf-8") as source:
            metadata = json.loads(next(source))
        if not isinstance(metadata, dict):
            raise StoryPortraitError("Story index metadata must be an object")
        return metadata
    except (OSError, StopIteration, ValueError) as error:
        raise StoryPortraitError("Unable to read story portrait metadata") from error


def _configured_character_heads(config_directory, story_characters):
    try:
        language, tables = load_config_directory(config_directory)
    except (OSError, Reverse1999ConfigError):
        return {}, set(), False
    skins = {str(row[0]): row for row in tables.get("json_skin", ()) if len(row) > 25}
    heads = set()
    named_skins = {}
    for row in skins.values():
        try:
            head = _portrait_filename(row[25]) if row[25] else None
        except StoryPortraitError:
            continue
        if head:
            heads.add(head)
            name = language.get(row[1], "")
            if name and name != "???" and not row[5] and name in story_characters:
                named_skins.setdefault(
                    voice_character_for_speaker(" ".join(re.sub(r"<[^>]*>", "", name).split())),
                    set(),
                ).add(head)
    characters = {}
    ambiguous = set()
    for row in tables.get("json_character", ()):
        if len(row) < 4:
            continue
        skin = skins.get(str(row[3]))
        if skin is None or str(skin[5]) != str(row[0]) or not skin[25]:
            continue
        name = language.get(row[1]) or (row[24] if len(row) > 24 else "")
        if not name or name == "???":
            continue
        name = voice_character_for_speaker(" ".join(re.sub(r"<[^>]*>", "", name).split()))
        try:
            head = _portrait_filename(skin[25])
        except StoryPortraitError:
            continue
        if name in characters and characters[name] != head:
            ambiguous.add(name)
        characters[name] = head
    # A localized skin name can supply a story-only identity only if all its
    # explicitly configured heads agree. Never select a frequent story bystander.
    for name, values in named_skins.items():
        if name not in characters and len(values) == 1:
            characters[name] = next(iter(values))
    for name in ambiguous:
        characters.pop(name, None)
    return characters, heads, True


def _external_sources_match(saved):
    if not isinstance(saved, dict):
        return False
    try:
        return all(
            isinstance(name, str)
            and Path(name).is_absolute()
            and signature == _optional_signature(Path(name))
            for name, signature in saved.items()
        )
    except (OSError, ValueError):
        return False


def _optional_signature(path):
    try:
        return list(index_signature(path))
    except FileNotFoundError:
        return None


def _resource_declarations(path):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as source:
            document = json.load(source)
    except (OSError, UnicodeError, ValueError, EOFError, zlib.error):
        return {}
    declarations = {}

    def visit(value):
        if not isinstance(value, dict):
            return
        for key, child in value.items():
            if key.startswith("bundles/") and isinstance(child, dict):
                digest, size = child.get("md5"), child.get("size")
                if (
                    isinstance(digest, str)
                    and re.fullmatch("[0-9a-f]{32}", digest)
                    and isinstance(size, int)
                ):
                    declarations.setdefault(Path(key).name, set()).add((digest, size))
            elif isinstance(child, dict):
                visit(child)

    visit(document)
    return {name: next(iter(values)) for name, values in declarations.items() if len(values) == 1}


def _matches_declared_bundle(path, declaration):
    expected_md5, expected_size = declaration
    if path.stat().st_size != expected_size:
        return False
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()
    return digest == expected_md5


def _resolve_portrait_bundles(bundle_directory, names, external_sources):
    declarations = _resource_declarations(bundle_directory.parent / "configs" / "resinfo.dat")
    resolved = {
        name: bundle_directory / name
        for name in names
        if (bundle_directory / name).is_file()
        and (
            name not in declarations
            or _matches_declared_bundle(bundle_directory / name, declarations[name])
        )
    }
    missing = names - resolved.keys()
    if not missing:
        return resolved
    missing &= declarations.keys()
    if not missing:
        return resolved
    # Downloaded assets override packaged resources. Only accept a packaged/base
    # bundle when its bytes match the *current* game's declared version exactly.
    for root in game_resource_roots():
        if root.resolve() == bundle_directory.parent.resolve():
            continue
        for name in sorted(missing - resolved.keys()):
            candidate = root / "bundles" / name
            signature = _optional_signature(candidate)
            external_sources[str(candidate)] = signature
            if signature is not None and _matches_declared_bundle(candidate, declarations[name]):
                resolved[name] = candidate
    return resolved


def _inventory_root(bundle_directory):
    root = bundle_directory.parent
    return (
        root.parent
        if root.name in {"Windows", "PersistentRoot"} and root.parent.name == "StreamingAssets"
        else root
    )


def _file_signatures(root, names):
    result = {}
    for name in names:
        path = root / name
        try:
            result[name] = list(index_signature(path))
        except FileNotFoundError:
            result[name] = None
    return result


def _inventory_matches(bundle_directory, saved):
    if not isinstance(saved, dict) or any(
        not isinstance(name, str) or not _safe_asset_path(name) for name in saved
    ):
        return False
    root = _inventory_root(bundle_directory)
    current_configs = {
        path.relative_to(root).as_posix()
        for path in (bundle_directory.parent / "configs").glob("datacfg_*.dat")
    }
    saved_configs = {name for name in saved if Path(name).name.startswith("datacfg_")}
    return current_configs == saved_configs and saved == _file_signatures(root, saved)


def _source_inventory(bundle_directory, routes):
    root = bundle_directory.parent
    paths = _portrait_manifest_paths(bundle_directory)
    paths.append(root / "configs" / "language" / "json_language_en.json.dat")
    paths.append(root / "configs" / "resinfo.dat")
    relative_root = _inventory_root(bundle_directory)
    paths.extend(sorted((root / "configs").glob("datacfg_*.dat")))
    if routes is not None:
        names = set().union(*routes.values()) if routes else set()
    else:
        names = {
            hashlib.md5(name.encode(), usedforsecurity=False).hexdigest() + ".dat"
            for name in (STORY_HEAD_DIRECTORY, STORY_HEAD_DIRECTORY + "_basics")
        }
    paths.extend(bundle_directory / name for name in sorted(names))
    return _file_signatures(
        relative_root, [path.relative_to(relative_root).as_posix() for path in paths]
    )


def extract_story_portraits(
    bundle_directory,
    portraits,
    output_directory,
    *,
    cache_key=None,
    environment_loader=None,
    progress=None,
):
    """Extract requested exact Sprite names and return filename-to-SHA-256."""
    bundle_directory = Path(bundle_directory).expanduser().resolve()
    output_directory = Path(output_directory).expanduser().absolute()
    if output_directory.is_symlink():
        raise StoryPortraitError("Portrait output directory must not be a symlink")
    output_directory = output_directory.resolve()
    if not bundle_directory.is_dir():
        raise StoryPortraitError(f"Installed bundle directory is missing: {bundle_directory}")
    requested = {_portrait_filename(value) for value in portraits if value is not None}
    if not requested:
        return {}
    output_directory.mkdir(parents=True, exist_ok=True)
    index_path = output_directory / "source-index.json"
    sources = _load_sources(index_path, cache_key)
    loader = environment_loader or _load_environment
    payloads = {}
    missing = set(requested)
    manifest_bundles = _manifest_portrait_bundles(bundle_directory, requested)
    unknown = requested if manifest_bundles is None else requested - manifest_bundles.keys()
    mapped_bundles = set() if manifest_bundles is None else set().union(*manifest_bundles.values())
    cached_bundles = {sources[filename] for filename in requested if filename in sources}
    names = dict.fromkeys(
        name
        for name in (*sorted(cached_bundles), *PORTRAIT_BUNDLE_NAMES, *sorted(mapped_bundles))
        if unknown or name in mapped_bundles
    )
    bundles = [bundle_directory / name for name in names if (bundle_directory / name).is_file()]
    fallback = (
        [bundle for bundle in sorted(bundle_directory.glob("*.dat")) if bundle.name not in names]
        if unknown
        else []
    )
    processed = 0
    total = len(bundles) + len(fallback)
    report_source_audio_progress(progress, "portraits", processed, total)
    for candidates, allowed in ((bundles, requested), (fallback, unknown)):
        for bundle in candidates:
            targets = missing & allowed
            if not targets:
                break
            targets = {
                filename
                for filename in targets
                if filename in unknown or bundle.name in manifest_bundles[filename]
            }
            if not targets:
                continue
            found = _portraits_from_bundle(bundle, targets, loader)
            for filename, payload in found.items():
                payloads[filename] = payload
                sources[filename] = bundle.name
            missing -= found.keys()
            processed += 1
            report_source_audio_progress(progress, "portraits", processed, total)

    hashes = {}
    report_source_audio_progress(progress, "portraits", processed, total, "publishing")
    for filename, payload in payloads.items():
        destination = output_directory / filename
        atomic_write_bytes(destination, payload)
        hashes[filename] = sha256_file(destination)
    atomic_write_json(
        index_path,
        {
            "schema": INDEX_SCHEMA,
            "schema_version": INDEX_VERSION,
            "cache_key": cache_key,
            "sources": dict(sorted(sources.items())),
        },
    )
    return hashes


def _portrait_manifest_paths(bundle_directory):
    root = bundle_directory.parent
    manifests = [root / "configs" / "allmanifest.dat"]
    if root.name in {"Windows", "PersistentRoot"} and root.parent.name == "StreamingAssets":
        sibling = "PersistentRoot" if root.name == "Windows" else "Windows"
        manifests.append(root.parent / sibling / "configs" / "allmanifest.dat")
    return manifests


def _manifest_portrait_bundles(bundle_directory, requested, asset_directory=None):
    for manifest in _portrait_manifest_paths(bundle_directory):
        bundles = _portrait_bundles_from_manifest(manifest, requested, asset_directory)
        if bundles is not None:
            return bundles
    return None


def _portrait_bundles_from_manifest(manifest, requested, asset_directory):
    try:
        with gzip.open(manifest, "rt", encoding="utf-8") as stream:
            entries = json.load(stream)
        if not isinstance(entries, list):
            return None
        bundles = {}
        for entry in entries:
            if not isinstance(entry, dict):
                return None
            name = entry.get("abName")
            assets = entry.get("assets")
            if (
                not isinstance(name, str)
                or not _safe_asset_path(name)
                or not isinstance(assets, list)
                or any(
                    not isinstance(asset, str) or not _safe_asset_path(asset) for asset in assets
                )
            ):
                return None
            bundle = hashlib.md5(name.encode("utf-8"), usedforsecurity=False).hexdigest() + ".dat"
            for asset in assets:
                asset_path = PurePosixPath(asset)
                filename = asset_path.name
                if (requested is None or filename in requested) and (
                    asset_directory is None or asset_path.parent.as_posix() == asset_directory
                ):
                    bundles.setdefault(filename, set()).add(bundle)
        return bundles
    except (OSError, UnicodeError, json.JSONDecodeError, EOFError, zlib.error):
        return None


def _safe_asset_path(value):
    path = Path(value)
    return (
        bool(path.parts)
        and value == value.strip()
        and "\\" not in value
        and not path.anchor
        and ".." not in path.parts
    )


def _portrait_filename(value):
    text = str(value).strip()
    if not text or "\\" in text or Path(text).name != text:
        raise StoryPortraitError(f"Unsafe story portrait identity: {value!r}")
    path = Path(text)
    if path.suffix and path.suffix.casefold() != ".png":
        raise StoryPortraitError(f"Story portrait must be a PNG identity: {value!r}")
    return path.with_suffix(".png").name


def _load_sources(path, cache_key):
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(document, dict):
        return {}
    sources = document.get("sources")
    if (
        document.get("schema") != INDEX_SCHEMA
        or document.get("schema_version") != INDEX_VERSION
        or document.get("cache_key") != cache_key
        or not isinstance(sources, dict)
    ):
        return {}
    return {
        filename: bundle
        for filename, bundle in sources.items()
        if isinstance(filename, str)
        and isinstance(bundle, str)
        and _safe_leaf(filename)
        and _safe_leaf(bundle)
    }


def _safe_leaf(value):
    return bool(value) and "\\" not in value and Path(value).name == value


def _load_environment(bundle):
    try:
        import UnityPy
    except ImportError as error:
        raise StoryPortraitError("UnityPy is required for portrait extraction") from error
    try:
        payload = Path(bundle).read_bytes()
        header = payload.find(b"UnityFS")
        if header < 0:
            return None
        return UnityPy.load(payload[header:])
    except Exception:
        return None


def _portraits_from_bundle(bundle, filenames, loader):
    try:
        environment = loader(bundle)
        if environment is None:
            return {}
        targets = {Path(filename).stem: filename for filename in filenames}
        found = {}
        ambiguous = set()
        for value in environment.objects:
            if value.type.name != "Sprite":
                continue
            sprite = value.read()
            filename = targets.get(str(sprite.m_Name))
            if filename is None:
                continue
            buffer = io.BytesIO()
            sprite.image.save(buffer, format="PNG")
            payload = buffer.getvalue()
            if filename in found and found[filename] != payload:
                ambiguous.add(filename)
                found.pop(filename)
            elif filename not in ambiguous:
                found[filename] = payload
        return found
    except Exception:
        return {}
