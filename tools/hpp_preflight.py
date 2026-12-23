#!/usr/bin/env python3
r"""
HPP preflight checker.

Obsługiwane wejścia:

1. Pełny source/repo HPP:
       py tools\hpp_preflight.py
       py tools\hpp_preflight.py "C:\sciezka\do\hirki-plus-patch"

2. Folder zainstalowany przez VCMI Launcher:
       py tools\hpp_preflight.py --launcher-package "%LOCALAPPDATA%\vcmi\Mods\hirki-plus-patch"

3. ZIP utworzony z folderu Launchera:
       py tools\hpp_preflight.py --launcher-package "C:\sciezka\do\hirki-plus-patch.zip"

Domyslny tryb ``auto`` rozpoznaje source albo paczke Launchera.
W trybie Launcher skrypt rozpakowuje zagniezdzone ``content.zip`` tylko do
katalogu tymczasowego. Nie zmienia instalacji moda ani badanego archiwum.

Kontrola PL wymaga niepustej wartości w przynajmniej jednym zarejestrowanym
pliku PL dla każdego klucza ze standardowych i zarejestrowanych plików EN.
Braki kończą kontrolę kodem 1. --translation-details rozwija raport.
Wskaźnik pipeline jest liczony oddzielnie, według lokalizacji plików.

Skrypt uzywa wylacznie standardowej biblioteki Pythona.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator, Literal


EXPECTED_ROOT_NAME = "hirki-plus-patch"
Mode = Literal["auto", "source", "launcher"]
ResolvedMode = Literal["source", "launcher"]

FILE_LIST_KEYS = {
    "artifacts",
    "creatures",
    "factions",
    "heroes",
    "objects",
    "skills",
    "spells",
}

TEXT_EXTENSIONS = {
    ".json",
    ".md",
    ".py",
    ".txt",
    ".yaml",
    ".yml",
}

TOWN_RULES = (
    {
        "name": "Gold Specialist Halls",
        "relative_path": Path(
            "Mods/towns/Mods/Gold Specialist Halls/"
            "Content/config/factions/GoldSpecialistHalls.json"
        ),
        "building": "cityHall",
        "expected_count": 12,
    },
    {
        "name": "Resource Specialist Silos",
        "relative_path": Path(
            "Mods/towns/Mods/Resource Specialist Silos/"
            "Content/config/factions/ResourceSpecialistSilos.json"
        ),
        "building": "resourceSilo",
        "expected_count": 12,
    },
    {
        "name": "Elemental Ritual",
        "relative_path": Path(
            "Mods/towns/Mods/Elemental Ritual/"
            "Content/config/factions/ElementalRitual.json"
        ),
        "building": "mageGuild3",
        "expected_count": 11,
    },
)

GOLDEN_GOOSE_MOD = Path("Mods/artifacts/Mods/Golden Goose/mod.json")
ESTATES_MOD = Path("Mods/skills/Mods/Estates/mod.json")
ESTATES_DEPENDENCY = "hirki-plus-patch.skills.estates"

PIPELINE_SAFE_TOWN_TRANSLATIONS = (
    {
        "name": "Gold Specialist Halls",
        "module_root": Path("Mods/towns/Mods/Gold Specialist Halls"),
        "runtime_keys": (
            "hpp.towns.goldSpecialistHalls.cityHall",
        ),
    },
    {
        "name": "Resource Specialist Silos",
        "module_root": Path("Mods/towns/Mods/Resource Specialist Silos"),
        "runtime_keys": (
            "hpp.towns.resourceSpecialistSilos.castleWoodOre",
            "hpp.towns.resourceSpecialistSilos.rampartCrystal",
            "hpp.towns.resourceSpecialistSilos.towerGems",
            "hpp.towns.resourceSpecialistSilos.infernoMercury",
            "hpp.towns.resourceSpecialistSilos.necropolisWoodOre",
            "hpp.towns.resourceSpecialistSilos.dungeonSulfur",
            "hpp.towns.resourceSpecialistSilos.strongholdWoodOre",
            "hpp.towns.resourceSpecialistSilos.fortressWoodOre",
            "hpp.towns.resourceSpecialistSilos.confluxMercury",
            "hpp.towns.resourceSpecialistSilos.coveSulfur",
            "hpp.towns.resourceSpecialistSilos.factoryCrystal",
            "hpp.towns.resourceSpecialistSilos.bulwarkWoodOre",
        ),
    },
)


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    passed: list[str] = field(default_factory=list)
    information: list[str] = field(default_factory=list)

    def error(self, message: str) -> None:
        self.errors.append(message)

    def warning(self, message: str) -> None:
        self.warnings.append(message)

    def ok(self, message: str) -> None:
        self.passed.append(message)


@dataclass(frozen=True)
class LauncherArchiveStats:
    archives: int = 0
    extracted_files: int = 0


@dataclass(frozen=True)
class PreparedRoot:
    input_path: Path
    root: Path
    mode: ResolvedMode
    launcher_stats: LauncherArchiveStats | None = None


def read_json(path: Path, duplicates: set[str] | None = None) -> Any:
    def read_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj and duplicates is not None:
                duplicates.add(key)
            obj[key] = value
        return obj

    text = path.read_text(encoding="utf-8-sig")
    # VCMI permits // comments outside JSON strings. Preserve strings and
    # replace comments with spaces to keep error positions and line numbers.
    text = re.sub(
        r'"(?:\\.|[^"\\])*"|//[^\r\n]*',
        lambda match: " " * len(match.group()) if match.group().startswith("//") else match.group(),
        text,
    )
    return json.loads(text, object_pairs_hook=read_object)


def iter_values(value: Any) -> Iterable[Any]:
    if isinstance(value, dict):
        for child in value.values():
            yield child
            yield from iter_values(child)
    elif isinstance(value, list):
        for child in value:
            yield child
            yield from iter_values(child)


def _validate_zip_member_name(name: str) -> PurePosixPath:
    normalized = name.replace("\\", "/")
    member = PurePosixPath(normalized)

    if not normalized:
        return member
    if member.is_absolute():
        raise ValueError(f"Niedozwolona absolutna sciezka w ZIP: {name}")
    if any(part in {"", ".", ".."} for part in member.parts):
        raise ValueError(f"Niedozwolona sciezka w ZIP: {name}")
    if member.parts and member.parts[0].endswith(":"):
        raise ValueError(f"Niedozwolona sciezka dysku w ZIP: {name}")

    return member


def safe_extract_zip(archive: zipfile.ZipFile, destination: Path) -> int:
    """Safely extract an archive and return the number of regular files."""

    destination.mkdir(parents=True, exist_ok=True)
    destination_resolved = destination.resolve()
    seen: set[str] = set()
    file_count = 0

    for info in archive.infolist():
        member = _validate_zip_member_name(info.filename)
        normalized = member.as_posix().rstrip("/")
        if normalized in seen:
            raise ValueError(f"Powtorzony wpis w ZIP: {info.filename}")
        seen.add(normalized)

        if not normalized:
            continue

        target = (destination / Path(*member.parts)).resolve()
        if target != destination_resolved and destination_resolved not in target.parents:
            raise ValueError(f"Proba wyjscia poza katalog docelowy: {info.filename}")

        if info.is_dir() or info.filename.endswith("/"):
            target.mkdir(parents=True, exist_ok=True)
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info, "r") as source, target.open("wb") as output:
            shutil.copyfileobj(source, output)
        file_count += 1

    return file_count


def find_hpp_root(extracted_root: Path) -> Path:
    direct = extracted_root
    if (direct / "mod.json").is_file() and (direct / "Mods").is_dir():
        return direct

    candidates: list[Path] = []
    for mod_path in extracted_root.rglob("mod.json"):
        candidate = mod_path.parent
        if (candidate / "Mods").is_dir():
            candidates.append(candidate)

    if not candidates:
        raise ValueError("Nie znaleziono root HPP z mod.json i folderem Mods.")

    minimum_depth = min(len(path.relative_to(extracted_root).parts) for path in candidates)
    shallowest = [
        path
        for path in candidates
        if len(path.relative_to(extracted_root).parts) == minimum_depth
    ]

    preferred = [path for path in shallowest if path.name == EXPECTED_ROOT_NAME]
    if len(preferred) == 1:
        return preferred[0]
    if len(shallowest) == 1:
        return shallowest[0]

    choices = ", ".join(str(path.relative_to(extracted_root)) for path in shallowest)
    raise ValueError(f"Niejednoznaczny root HPP w archiwum: {choices}")


def detect_mode(root: Path) -> ResolvedMode:
    has_source_content = (root / "Content").is_dir()
    content_archives = list(root.rglob("content.zip"))

    if has_source_content and content_archives:
        raise ValueError(
            "Niejednoznaczna struktura: znaleziono jednoczesnie root Content "
            "i content.zip. Uzyj jawnie --source albo --launcher-package."
        )
    if has_source_content:
        return "source"
    if content_archives:
        return "launcher"

    raise ValueError(
        "Nie mozna rozpoznac typu paczki: brak root Content oraz content.zip."
    )


def materialize_launcher_content(root: Path) -> LauncherArchiveStats:
    archives = sorted(root.rglob("content.zip"))
    if not archives:
        raise ValueError("Tryb Launcher: nie znaleziono zadnego content.zip.")

    extracted_files = 0
    for archive_path in archives:
        module_root = archive_path.parent
        content_root = module_root / "Content"

        if content_root.exists() and any(content_root.iterdir()):
            raise ValueError(
                "Tryb Launcher: jednoczesnie istnieja Content i content.zip w: "
                f"{module_root.relative_to(root)}"
            )

        try:
            with zipfile.ZipFile(archive_path, "r") as archive:
                bad_member = archive.testzip()
                if bad_member is not None:
                    raise ValueError(
                        f"Uszkodzony wpis {bad_member} w "
                        f"{archive_path.relative_to(root)}"
                    )
                extracted_files += safe_extract_zip(archive, content_root)
        except zipfile.BadZipFile as exc:
            raise ValueError(
                f"Niepoprawny content.zip: {archive_path.relative_to(root)}: {exc}"
            ) from exc

    return LauncherArchiveStats(
        archives=len(archives),
        extracted_files=extracted_files,
    )


@contextmanager
def prepare_root(input_path: Path, requested_mode: Mode) -> Iterator[PreparedRoot]:
    input_path = input_path.expanduser().resolve()

    with tempfile.TemporaryDirectory(prefix="hpp_preflight_") as temp_name:
        temp_root = Path(temp_name)

        if input_path.is_file():
            if input_path.suffix.lower() != ".zip":
                raise ValueError(
                    f"Plik wejsciowy nie jest archiwum ZIP: {input_path}"
                )
            outer_root = temp_root / "outer"
            try:
                with zipfile.ZipFile(input_path, "r") as archive:
                    bad_member = archive.testzip()
                    if bad_member is not None:
                        raise ValueError(f"Uszkodzony wpis w ZIP: {bad_member}")
                    safe_extract_zip(archive, outer_root)
            except zipfile.BadZipFile as exc:
                raise ValueError(f"Niepoprawny ZIP: {input_path}: {exc}") from exc
            working_root = find_hpp_root(outer_root)
            mode: ResolvedMode = (
                detect_mode(working_root)
                if requested_mode == "auto"
                else requested_mode
            )

        elif input_path.is_dir():
            mode = (
                detect_mode(input_path)
                if requested_mode == "auto"
                else requested_mode
            )

            if mode == "source":
                # Source validation is read-only, so avoid copying a potentially
                # large repository (especially its .git directory).
                working_root = input_path
            else:
                copied_parent = temp_root / "directory"
                copied_parent.mkdir(parents=True, exist_ok=True)
                working_root = copied_parent / input_path.name
                shutil.copytree(
                    input_path,
                    working_root,
                    ignore=shutil.ignore_patterns(".git", "__pycache__"),
                )

        else:
            raise ValueError(f"Nie istnieje sciezka: {input_path}")

        launcher_stats: LauncherArchiveStats | None = None
        if mode == "launcher":
            launcher_stats = materialize_launcher_content(working_root)

        yield PreparedRoot(
            input_path=input_path,
            root=working_root,
            mode=mode,
            launcher_stats=launcher_stats,
        )


def check_launcher_archives(
    stats: LauncherArchiveStats | None,
    report: Report,
) -> None:
    if stats is None:
        return
    report.ok(
        "Paczka Launchera: wszystkie content.zip sa poprawne "
        f"({stats.archives}); odczytano {stats.extracted_files} plikow."
    )


def check_root(root: Path, mode: ResolvedMode, report: Report) -> None:
    required = ("mod.json", "Content", "Mods")
    missing = [name for name in required if not (root / name).exists()]
    if missing:
        report.error(
            "Folder nie wyglada jak znormalizowany root HPP. Brakuje: "
            + ", ".join(missing)
        )
        return

    if root.name != EXPECTED_ROOT_NAME:
        report.warning(
            f'Nazwa folderu root to "{root.name}", a instalacyjna nazwa HPP '
            f'powinna brzmiec "{EXPECTED_ROOT_NAME}". '
            "Moze to zmienic ID child modow w recznej instalacji."
        )
    else:
        report.ok("Root moda ma prawidlowa nazwe hirki-plus-patch.")

    if mode == "launcher":
        report.ok(
            "Tryb Launcher dziala na tymczasowo znormalizowanej zawartosci; "
            "oryginalna paczka nie zostala zmieniona."
        )


def check_conflict_markers(root: Path, report: Report) -> None:
    found: list[str] = []
    marker_pattern = re.compile(r"^(?:<<<<<<<(?: .+)?|=======|>>>>>>>(?: .+)?)$")

    for path in root.rglob("*"):
        if ".git" in path.parts:
            continue
        if not path.is_file() or path.suffix.lower() not in TEXT_EXTENSIONS:
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            continue

        for line_number, line in enumerate(text.splitlines(), start=1):
            if marker_pattern.fullmatch(line.strip()):
                found.append(
                    f"{path.relative_to(root)}:{line_number}: {line.strip()}"
                )

    if found:
        report.error(
            "Znaleziono znaczniki konfliktu Git:\n  - " + "\n  - ".join(found)
        )
    else:
        report.ok("Brak znacznikow konfliktu Git.")


def check_json_files(root: Path, report: Report) -> dict[Path, Any]:
    parsed: dict[Path, Any] = {}
    failures: list[str] = []

    json_paths = sorted(root.rglob("*.json"))
    for path in json_paths:
        try:
            duplicates: set[str] = set()
            parsed[path] = read_json(path, duplicates)
            for key in sorted(duplicates):
                failures.append(f"{path.relative_to(root)}: powtorzony klucz JSON {key!r}")
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            failures.append(f"{path.relative_to(root)}: {exc}")

    if failures:
        report.error("Niepoprawne pliki JSON:\n  - " + "\n  - ".join(failures))
    else:
        report.ok(f"Wszystkie pliki JSON sa poprawne ({len(json_paths)}).")

    return parsed


def check_vcmi_minimum(root: Path, parsed: dict[Path, Any], report: Report) -> None:
    def version(value: Any) -> tuple[int, ...] | None:
        if isinstance(value, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
            return tuple(map(int, value.split(".")))
        return None

    manifest = parsed.get(root / "mod.json")
    compat = manifest.get("compatibility") if isinstance(manifest, dict) else None
    minimum = compat.get("min") if isinstance(compat, dict) else None
    base = version(minimum)
    if base is None:
        report.error("mod.json: brak lub bledne compatibility.min (oczekiwano X.Y.Z).")
        return

    errors = []
    for path, data in sorted(parsed.items()):
        if path.name.lower() != "mod.json" or path.parent == root or not isinstance(data, dict):
            continue
        if "compatibility" not in data:
            continue
        block = data["compatibility"]
        if not isinstance(block, dict):
            errors.append(f"{path.relative_to(root)}: bledna sekcja compatibility")
            continue
        if "min" not in block:
            continue
        child = version(block["min"])
        if child is None or child <= base:
            errors.append(f"{path.relative_to(root)}: min={block['min']!r}, wymagane > {minimum} lub brak min")

    readme = root / "README.md"
    if readme.is_file():
        lines = readme.read_text(encoding="utf-8-sig").splitlines()
        if f"- VCMI {minimum} or newer" not in lines:
            errors.append(f"README.md: sprawdz wymaganie VCMI {minimum}")
    if errors:
        report.error("Niespojne wymagania VCMI w HPP:\n  - " + "\n  - ".join(errors))
    else:
        report.ok(f"Minimum VCMI {minimum}, brak zbednych lub nizszych minimow w submodach.")


def check_mod_file_references(
    root: Path,
    parsed: dict[Path, Any],
    report: Report,
) -> None:
    missing: list[str] = []
    checked = 0

    for mod_path in sorted(root.rglob("mod.json")):
        data = parsed.get(mod_path)
        if not isinstance(data, dict):
            continue

        module_root = mod_path.parent
        content_root = module_root / "Content"

        for key in FILE_LIST_KEYS:
            values = data.get(key)
            if values is None:
                continue
            if not isinstance(values, list):
                missing.append(
                    f"{mod_path.relative_to(root)}: pole {key} nie jest lista"
                )
                continue

            for relative in values:
                if not isinstance(relative, str):
                    missing.append(
                        f"{mod_path.relative_to(root)}: {key} zawiera wartosc "
                        "niebedaca stringiem"
                    )
                    continue
                checked += 1
                target = content_root / Path(relative)
                if not target.is_file():
                    missing.append(
                        f"{mod_path.relative_to(root)}: {key} -> {relative}"
                    )

        def walk_translation_nodes(node: Any) -> None:
            nonlocal checked
            if isinstance(node, dict):
                translations = node.get("translations")
                if translations is not None:
                    if not isinstance(translations, list):
                        missing.append(
                            f"{mod_path.relative_to(root)}: translations nie jest lista"
                        )
                    else:
                        for relative in translations:
                            if not isinstance(relative, str):
                                missing.append(
                                    f"{mod_path.relative_to(root)}: translations "
                                    "zawiera wartosc niebedaca stringiem"
                                )
                                continue
                            checked += 1
                            target = content_root / Path(relative)
                            if not target.is_file():
                                missing.append(
                                    f"{mod_path.relative_to(root)}: "
                                    f"translations -> {relative}"
                                )

                for value in node.values():
                    walk_translation_nodes(value)
            elif isinstance(node, list):
                for value in node:
                    walk_translation_nodes(value)

        walk_translation_nodes(data)

    if missing:
        report.error(
            "Brakujace lub niepoprawne referencje plikowe w mod.json:\n  - "
            + "\n  - ".join(missing)
        )
    else:
        report.ok(
            f"Wszystkie referencje plikowe z mod.json istnieja ({checked})."
        )


def registered_translation_files(
    root: Path, parsed: dict[Path, Any]
) -> Iterator[tuple[str, Path]]:
    seen: set[tuple[str, Path]] = set()

    for mod_path in sorted(root.rglob("mod.json")):
        manifest = parsed.get(mod_path)
        if not isinstance(manifest, dict):
            continue

        content_root = mod_path.parent / "Content"
        # VCMI also registers top-level translations in the mod's base
        # language (English by default). These are not Polish translations
        # merely because the game can fall back to them.
        declarations = [(manifest.get("language", "english"), manifest.get("translations"))]
        for language in ("english", "polish"):
            block = manifest.get(language)
            if isinstance(block, dict):
                declarations.append((language, block.get("translations")))

        for language, paths in declarations:
            if language not in ("english", "polish"):
                continue
            if not isinstance(paths, list):
                continue

            for relative in paths:
                if not isinstance(relative, str):
                    continue
                path = content_root / Path(relative)
                identity = (language, path)
                if identity not in seen:
                    seen.add(identity)
                    yield identity


def collect_translation_keys(
    root: Path,
    parsed: dict[Path, Any],
) -> dict[str, dict[str, list[Any]]]:
    # The language is declared by the manifest, not by the filename.
    by_language: dict[str, dict[str, list[Any]]] = {}
    for language, path in registered_translation_files(root, parsed):
        data = parsed.get(path)
        if isinstance(data, dict):
            target = by_language.setdefault(language, {})
            for key, value in data.items():
                target.setdefault(key, []).append(value)
    return by_language


# HPP uses percent parameters and braces for text highlighting. A plain
# percentage (e.g. "50% szans") is not a parameter. Match %% as one token.
FORMAT_TOKEN = re.compile(
    r"%%|%(?:[1-9]\d*\$)?[-+#0']*(?:\d+|\*)?(?:\.(?:\d+|\*))?"
    r"(?:hh|ll|[hljztL])?[diouxXfFeEgGaAcspn]|%[1-9]\d*%"
)


def brace_problem(text: str) -> str | None:
    start = None
    for pos, char in enumerate(text):
        if char == "{":
            if start is not None:
                return "zagniezdzony nawias {"
            start = pos
        elif char == "}":
            if start is None:
                return "nadmiarowy nawias }"
            if not text[start + 1:pos].strip():
                return "puste wyroznienie {}"
            start = None
    return "niezamkniety nawias {" if start is not None else None


def translation_inventory_files(
    root: Path, parsed: dict[Path, Any]
) -> list[tuple[str, Path]]:
    files = set(registered_translation_files(root, parsed))
    # Generated dictionaries are relevant even when not listed in mod.json.
    for path in parsed:
        if (path.parent.name.lower() == "translation"
                and path.parent.parent.name.lower() == "content"
                and path.name.lower() in ("english.json", "polish.json")):
            files.add((path.stem.lower(), path))

    return sorted(files)


# Keep separate snapshot entries even when the displayed text is identical.
XMAS = Path("Mods/Seasonal Xmas Pack/Mods/christmas-resources")
RULES = {
    "Gold Specialist Halls": (
        "core.octavia core.nagash core.jenova core.grindan core.gelare core.damacon core.clavius core.caitlin core.aine hota.cove.06leena hota.factory.14bertram hota.bulwark.15vehr core.lordHaart",
        "goldSpecialistHalls", "cityHall"),
    "Resource Specialist Silos": (
        "core.calid core.rissa core.saurug core.sephinroth hota.cove.15andal",
        "resourceSpecialistSilos", "castleWoodOre rampartCrystal towerGems infernoMercury necropolisWoodOre dungeonSulfur strongholdWoodOre fortressWoodOre confluxMercury coveSulfur factoryCrystal bulwarkWoodOre"),
}


def seasonal_layers(root, parsed, report=None):
    layers = {}
    if not (root / XMAS).exists():
        return layers
    allowed = set()
    reg = set(registered_translation_files(root, parsed))
    manifest = parsed.get(root / XMAS / "mod.json") or {}
    if not isinstance(manifest, dict):
        manifest = {}
    issues = []
    for title, (heroes, group, rewards) in RULES.items():
        town = Path("Mods/towns/Mods") / title
        combined = XMAS / "Mods" / (title + " Compatibility")
        bridge = parsed.get(root / combined / "mod.json") or {}
        town_id = "hirki-plus-patch.towns." + title.lower()
        deps = [town_id, "hirki-plus-patch.seasonal xmas pack.christmas-resources"]
        soft = manifest.get("softDepends")
        hard = manifest.get("depends", [])
        if (not isinstance(bridge, dict) or bridge.get("modType") != "Compatibility"
                or not isinstance(bridge.get("depends"), list)
                or sorted(bridge["depends"], key=str) != sorted(deps)
                or not isinstance(soft, list) or town_id not in soft
                or not isinstance(hard, list) or any(str(x).startswith("hirki-plus-patch.towns") for x in hard)
                or root / town / "mod.json" not in parsed):
            issues.append(f"{title} - dependencies / Compatibility")
        specs = {f"hero.{hero}.specialty.{field}" for hero in heroes.split()
                 for field in ("description", "name", "tooltip")}
        seasonal = {k for k in specs if not k.startswith("hero.core.lordHaart.")}
        messages = {f"hpp.towns.{group}.{reward}" for reward in rewards.split()}
        for lang in ("english", "polish"):
            standard = Path("Content/translation") / (lang + ".json")
            runtime = Path("Content/config/translation/hpp") / lang / "game.json"
            for rel, keys, layer in (
                (standard, messages, ""),
                (town / standard, specs, ""),
                (town / runtime, messages, ""),
                (XMAS / standard, seasonal, "Xmas"),
                (combined / standard, specs, "Xmas+" + group),
                (combined / runtime, messages, "Xmas+" + group),
            ):
                path = root / rel
                data = parsed.get(path)
                if (not isinstance(data, dict)
                        or ((lang, path) not in reg and not (rel == standard and lang == "english"))):
                    issues.append(f"{rel} - missing file or registration")
                    continue
                for key in sorted(keys):
                    allowed.add((lang, path, key))
                    if not isinstance(data.get(key), str) or not data[key].strip():
                        issues.append(f"{rel} - missing text {key}")
                    elif layer:
                        layers[lang, path, key] = f"[{layer}] {key}"
    tracked = {key for _, _, key in allowed}
    for lang, path in translation_inventory_files(root, parsed):
        data = parsed.get(path)
        if isinstance(data, dict):
            for key in sorted(tracked.intersection(data)):
                if (lang, path, key) not in allowed:
                    issues.append(f"{path.relative_to(root)} - unexpected override {key}")
    if report is not None:
        if issues:
            report.error("Xmas compatibility: " + "\n".join(issues))
        else:
            report.information.append(f"Xmas: zweryfikowane warianty EN+PL {len(layers)} (osobne wpisy).")
    return layers


def check_translation_conflicts(
    root: Path, parsed: dict[Path, Any], report: Report, details: bool
) -> None:
    # Preserve whitespace and highlighting. File order does not imply runtime priority.
    layers = seasonal_layers(root, parsed, report)
    copies: dict[tuple[str, str], dict[str, list[Path]]] = {}
    for language, path in translation_inventory_files(root, parsed):
        data = parsed.get(path)
        if isinstance(data, dict):
            for key, text in data.items():
                if isinstance(text, str) and text.strip() and key.strip():
                    variants = copies.setdefault((language, layers.get((language, path, key), key)), {})
                    variants.setdefault(text, []).append(path.relative_to(root))

    identical = {"english": 0, "polish": 0}
    conflicts = []
    for (language, key), variants in sorted(copies.items()):
        if len(variants) == 1:
            if len(next(iter(variants.values()))) > 1:
                identical[language] += 1
            continue
        lines = [f"{language.upper()} | {key}"]
        for index, (text, paths) in enumerate(variants.items(), 1):
            lines.append(f"    [{index}] " + ", ".join(map(str, paths)))
            if details:
                lines.append("        " + json.dumps(text, ensure_ascii=False))
        conflicts.append("\n".join(lines))
    if conflicts:
        report.error(
            f"Rozne teksty tego samego klucza w kilku plikach ({len(conflicts)}). "
            "Sprawdz warianty i aktywne submody. Pelne teksty: --translation-details"
            "\n  - " + "\n  - ".join(conflicts)
        )
    else:
        report.ok("Brak konfliktow tresci EN/PL wewnatrz sprawdzanych wariantow.")
    report.information.append(
        f"Klucze z identyczna trescia w kilku plikach: EN {identical['english']}, "
        f"PL {identical['polish']}."
    )


SNAPSHOT_SCHEMA = "hpp-polish-translations-v1"


def polish_translation_snapshot(
    root: Path, parsed: dict[Path, Any]
) -> dict[str, dict[str, Any]]:
    layers = seasonal_layers(root, parsed)
    # Preserve generated text as well as registered translations.
    registered = set(registered_translation_files(root, parsed))
    entries: dict[str, dict[str, Any]] = {}
    for language, path in translation_inventory_files(root, parsed):
        if language != "polish":
            continue
        data = parsed.get(path)
        if not isinstance(data, dict):
            continue
        for key, text in data.items():
            if not key.strip() or not isinstance(text, str) or not text.strip():
                continue
            entry = entries.setdefault(layers.get((language, path, key), key), {
                "text": text, "registered": False, "files": [],
            })
            if entry["text"] != text:
                raise ValueError(f"Konflikt PL podczas tworzenia snapshotu: {key}")
            entry["registered"] |= (language, path) in registered
            entry["files"].append(path.relative_to(root).as_posix())
    return entries


def load_translation_snapshot(path: Path) -> dict[str, dict[str, Any]]:
    duplicates: set[str] = set()
    data = read_json(path, duplicates)
    if (duplicates or not isinstance(data, dict)
            or data.get("schema") != SNAPSHOT_SCHEMA
            or not isinstance(data.get("polish"), dict)
            or not data["polish"]):
        raise ValueError(f"Niepoprawny snapshot PL: {path}")
    for key, entry in data["polish"].items():
        if (not key.strip() or not isinstance(entry, dict)
                or not isinstance(entry.get("text"), str)
                or not entry["text"].strip()
                or type(entry.get("registered")) is not bool
                or not isinstance(entry.get("files"), list)
                or not entry["files"]
                or not all(isinstance(p, str) and p for p in entry["files"])):
            raise ValueError(f"Niepoprawny wpis snapshotu PL: {key}")
    return data["polish"]


def check_translation_snapshot(
    prepared: PreparedRoot, parsed: dict[Path, Any], report: Report,
    args: argparse.Namespace, valid_inventory: bool,
) -> None:
    save_path = args.write_translation_snapshot
    compare_path = args.compare_translation_snapshot
    if save_path is None and compare_path is None:
        return
    if not valid_inventory:
        report.error("Snapshot PL: inwentarz ma bledy struktury, referencji lub tresci.")
        return
    try:
        current = polish_translation_snapshot(prepared.root, parsed)
        if save_path is not None:
            if not current:
                raise ValueError("Brak tekstow PL do zapisania w snapshocie.")
            save_path = save_path.expanduser().resolve()
            data = {
                "schema": SNAPSHOT_SCHEMA,
                "mode": prepared.mode,
                "polish": current,
            }
            # Never replace an accepted baseline, even if the new scan is valid.
            with save_path.open("x", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
            report.ok(f"Zapisano snapshot PL ({len(current)} kluczy): {save_path}")
            return

        previous = load_translation_snapshot(compare_path.expanduser().resolve())
        lost = sorted(previous.keys() - current.keys())
        unregistered = sorted(
            key for key in previous.keys() & current.keys()
            if previous[key]["registered"] and not current[key]["registered"]
        )
        changed = sorted(
            key for key in previous.keys() & current.keys()
            if previous[key]["text"] != current[key]["text"]
        )
        added = sorted(current.keys() - previous.keys())
        if lost or unregistered:
            lines = [f"Brak tekstu: {key}" for key in lost]
            lines.extend(f"Utrata rejestracji PL: {key}" for key in unregistered)
            report.error(
                f"Snapshot PL: utracone teksty {len(lost)}, "
                f"utrata rejestracji {len(unregistered)}.\n  - " + "\n  - ".join(lines)
            )
        else:
            report.ok(f"Snapshot PL: zachowano wszystkie {len(previous)} kluczy i ich rejestracje.")
        if changed:
            lines = []
            for key in changed:
                lines.append(key)
                if args.translation_details:
                    lines.append("    BYLO: " + json.dumps(previous[key]["text"], ensure_ascii=False))
                    lines.append("    JEST: " + json.dumps(current[key]["text"], ensure_ascii=False))
            report.warning(
                f"Snapshot PL: zmieniona tresc ({len(changed)}). Sprawdz przed akceptacja."
                "\n  - " + "\n  - ".join(lines)
            )
        report.information.append(
            f"Snapshot PL: baza {len(previous)}, aktualnie {len(current)}, "
            f"nowe {len(added)}, zmienione {len(changed)}."
        )
        if added and args.translation_details:
            report.information.append("Nowe klucze PL: " + ", ".join(added))
    except (OSError, ValueError, UnicodeError) as exc:
        report.error(f"Snapshot PL: {exc}")


def check_translation_format(
    root: Path, parsed: dict[Path, Any], report: Report
) -> None:
    files = translation_inventory_files(root, parsed)
    signatures: dict[str, dict[str, list[tuple[Path, tuple[str, ...]]]]] = {
        "english": {}, "polish": {},
    }
    errors: list[str] = []
    for language, path in files:
        if path not in parsed:
            continue  # Missing or unreadable files are reported separately.
        data = parsed[path]
        relative = path.relative_to(root)
        if not isinstance(data, dict):
            errors.append(f"{relative}: oczekiwano obiektu JSON z tlumaczeniami")
            continue
        for key, text in data.items():
            label = f"{relative} | {key}"
            if not key.strip():
                errors.append(f"{relative}: pusty klucz tlumaczenia")
            if not isinstance(text, str) or not text.strip():
                errors.append(f"{label}: wymagany niepusty tekst")
                continue
            problem = brace_problem(text)
            if problem:
                errors.append(f"{label}: {problem}")
            tokens = tuple(FORMAT_TOKEN.findall(text))
            signatures[language].setdefault(key, []).append((relative, tokens))

    # Compare every source and every localized copy, including submods.
    for key, sources in signatures["english"].items():
        for pl_path, actual in signatures["polish"].get(key, []):
            for en_path, expected in sources:
                if actual != expected:
                    errors.append(
                        f"{key}: parametry EN {expected} ({en_path}) "
                        f"!= PL {actual} ({pl_path})"
                    )
    if errors:
        report.error("Problemy techniczne tlumaczen EN/PL:\n  - " + "\n  - ".join(errors))
    else:
        report.ok("Format tlumaczen EN/PL: teksty, nawiasy i parametry procentowe poprawne.")


@dataclass(frozen=True)
class TranslationCoverage:
    standard_total: int
    standard_polish: int
    standard_missing: list[tuple[str, str, bool]]
    registered_english: int
    registered_polish: int
    registered_missing: list[str]
    required_keys: set[str]
    missing_polish: set[str]
    missing_legacy_english: set[str]


# These old reward IDs can survive in saves even though current configurations
# no longer reference them. Keep the contract independent of both dictionaries.
LEGACY_BANK_KEYS = {
    f"creatureBanksResources.{bank}.t{tier}.{outcome}"
    for bank in (
        "beholdersSanctuary", "blackTower", "churchyard", "crypt",
        "cyclopsStockpile", "derelictShip", "dragonUtopia", "dwarvenTreasury",
        "impCache", "mansion", "medusaStores", "nagaBank", "ruins", "shipwreck",
    )
    for tier in range(1, 2 if bank == "churchyard" else 5)
    for outcome in ("base", "success")
}


def measure_translation_coverage(
    root: Path, parsed: dict[Path, Any]
) -> TranslationCoverage:
    # Match the official mod_metadata.py measure-progress calculation:
    # count keys per mod in Content/translation/english.json and nonempty
    # string values under the same keys in that mod's polish.json.
    # Separately inventory declared EN/PL files; this is NOT runtime coverage.
    registered = collect_translation_keys(root, parsed)
    en = registered.get("english", {})
    pl = registered.get("polish", {})

    def nonempty_keys(values: dict[str, list[Any]]) -> set[str]:
        return {
            key for key, entries in values.items()
            if any(isinstance(value, str) and value.strip() for value in entries)
        }

    en_keys = nonempty_keys(en)
    pl_keys = nonempty_keys(pl)
    standard_keys: set[str] = set()
    standard_nonempty: set[str] = set()
    total = 0
    translated = 0
    missing: list[tuple[str, str, bool]] = []

    def child_ci(directory: Path, name: str) -> Path | None:
        if not directory.is_dir():
            return None
        return next((p for p in directory.iterdir() if p.name.lower() == name), None)

    def visit(directory: Path) -> None:
        nonlocal total, translated
        manifest = child_ci(directory, "mod.json")
        if manifest is None or not manifest.is_file():
            return
        content = child_ci(directory, "content")
        translations = child_ci(content, "translation") if content else None
        if translations:
            english_path = child_ci(translations, "english.json")
            polish_path = child_ci(translations, "polish.json")
            english = parsed.get(english_path, {})
            polish = parsed.get(polish_path, {})
            if not isinstance(polish, dict):
                polish = {}
            if isinstance(english, dict):
                total += len(english)
                standard_keys.update(english)
                standard_nonempty.update(
                    k for k, v in english.items() if isinstance(v, str) and v.strip()
                )
                for key in sorted(english):
                    value = polish.get(key)
                    if isinstance(value, str) and value:
                        translated += 1
                    else:
                        missing.append((directory.relative_to(root).as_posix(), key, key in pl_keys))
        mods = child_ci(directory, "mods")
        if mods and mods.is_dir():
            for sub in sorted(mods.iterdir(), key=lambda p: p.name.lower()):
                if sub.is_dir():
                    visit(sub)

    visit(root)
    # Generated English files can be absent from manifest declarations.
    # A registered Polish translation can move between a child mod and root.
    required = standard_keys | set(en) | LEGACY_BANK_KEYS
    return TranslationCoverage(
        total, translated, missing, len(en_keys), len(en_keys & pl_keys),
        sorted(en_keys - pl_keys),
        required, required - pl_keys, LEGACY_BANK_KEYS - (standard_nonempty | en_keys),
    )


def report_translation_coverage(
    root: Path, parsed: dict[Path, Any], report: Report, details: bool
) -> None:
    coverage = measure_translation_coverage(root, parsed)
    if coverage.missing_polish:
        missing = sorted(coverage.missing_polish)
        report.error(
            f"Brak niepustego tlumaczenia w zarejestrowanych plikach PL: "
            f"{len(missing)} kluczy (w tym Legacy: {len(LEGACY_BANK_KEYS.intersection(missing))})."
            + "\n  - " + "\n  - ".join(missing)
        )
    if coverage.missing_legacy_english:
        report.error(
            "Brak tekstow EN wymaganych dla Legacy:\n  - "
            + "\n  - ".join(sorted(coverage.missing_legacy_english))
        )
    if not coverage.missing_polish and not coverage.missing_legacy_english:
        report.ok(
            f"Kompletne pokrycie PL znanych kluczy: {len(coverage.required_keys)} "
            f"(w tym Legacy EN/PL: {len(LEGACY_BANK_KEYS)})."
        )
    total = coverage.standard_total
    translated = coverage.standard_polish
    if total:
        report.information.append(
            f"Polish - standardowy wskaznik pipeline: {translated}/{total} "
            f"({translated * 100 // total}%)."
        )
        elsewhere = sum(found for _, _, found in coverage.standard_missing)
        report.information.append(
            f"Braki w standardowych plikach PL: {total - translated}; "
            f"z nich {elsewhere} ma niepusty odpowiednik w zarejestrowanych "
            f"plikach PL (porownanie kluczy w calym HPP)."
        )
    else:
        report.information.append("Polish - brak kluczy bazowych english.json; wskaznik N/A.")

    report.information.append(
        f"Zarejestrowane pliki EN/PL: {coverage.registered_polish}/"
        f"{coverage.registered_english} unikalnych niepustych kluczy EN ma "
        f"niepusty odpowiednik PL."
    )
    report.information.append(
        "To inwentarz plikow, nie pomiar runtime: nie uwzglednia m.in. "
        "kolejnosci nadpisan, aktywnych submodow i tekstow inline w konfiguracji."
    )
    if report.errors:
        report.information.append("Uwaga: preflight wykryl bledy; statystyki moga byc niepelne.")
    if details:
        report.information.append("Braki standardowych plikow PL (mod | klucz | odpowiednik):")
        for module, key, found in coverage.standard_missing:
            status = "PL zarejestrowany" if found else "brak PL w inwentarzu"
            report.information.append(f"  {module} | {key} | {status}")
        report.information.append("Zarejestrowane klucze EN bez niepustego odpowiednika PL:")
        for key in coverage.registered_missing:
            report.information.append(f"  {key}")


# Known HPP-owned namespaces, including the New Luck IDs restored by PR #14.
# External core/HotA IDs and reward placeholders such as @gainedArtifact
# are deliberately outside this check: their definitions are not owned by HPP.
HPP_TRANSLATION_PREFIXES = (
    "hpp.",
    "creatureBanksResources.",
    "creatureBanksUnits.",
    "mapObjectLuckScaling.",
    "pyramidSpellReward.",
)


def collect_hpp_translation_references(
    root: Path,
    parsed: dict[Path, Any],
) -> dict[str, set[Path]]:
    references: dict[str, set[Path]] = {}

    for path, data in parsed.items():
        if "translation" in {part.lower() for part in path.parts}:
            continue

        for value in iter_values(data):
            if isinstance(value, str) and value.startswith("@"):
                key = value[1:]
                if key.startswith(HPP_TRANSLATION_PREFIXES):
                    references.setdefault(key, set()).add(path.relative_to(root))

    return references


def check_translation_references(
    root: Path,
    parsed: dict[Path, Any],
    report: Report,
) -> None:
    languages = collect_translation_keys(root, parsed)
    references = collect_hpp_translation_references(root, parsed)
    errors: list[str] = []
    coverage: list[str] = []

    for language in ("english", "polish"):
        keys = languages.get(language, {})
        if language not in languages:
            errors.append(f"Brak zarejestrowanego zestawu tlumaczen: {language}")
        valid = 0
        for key, source_paths in sorted(references.items()):
            locations = ", ".join(str(path) for path in sorted(source_paths))
            if key not in keys:
                errors.append(
                    f"{language}: brak klucza {key} uzytego w: {locations}"
                )
                continue

            values = keys[key]
            if not any(isinstance(value, str) and value.strip() for value in values):
                errors.append(
                    f"{language}: uzywany klucz {key} nie ma niepustej wartosci tekstowej, "
                    f"zrodla: {locations}"
                )
                continue
            valid += 1

        coverage.append(f"{language.upper()} {valid}/{len(references)}")

    summary = ", ".join(coverage)
    if errors:
        report.error(
            f"Problemy z jawnymi referencjami tlumaczen HPP ({summary}):\n  - "
            + "\n  - ".join(errors)
        )
    else:
        report.ok(
            f"Jawne referencje tlumaczen HPP sa kompletne i niepuste ({summary}; "
            f"{len(references)} unikalnych kluczy)."
        )


def check_forbidden_silent_empty(root: Path, report: Report) -> None:
    found: list[str] = []

    for path in root.rglob("*.json"):
        text = path.read_text(encoding="utf-8-sig")
        if "silentEmpty" in text:
            found.append(str(path.relative_to(root)))

    if found:
        report.error(
            "Znaleziono zakazany wzorzec silentEmpty:\n  - "
            + "\n  - ".join(found)
        )
    else:
        report.ok("Brak zakazanego wzorca silentEmpty.")


def get_building_configuration(
    faction_data: Any,
    building: str,
) -> dict[str, Any] | None:
    if not isinstance(faction_data, dict):
        return None
    try:
        configuration = faction_data["town"]["buildings"][building]["configuration"]
    except (KeyError, TypeError):
        return None
    return configuration if isinstance(configuration, dict) else None


def check_town_rewardables(
    root: Path,
    parsed: dict[Path, Any],
    report: Report,
) -> None:
    errors: list[str] = []

    for rule in TOWN_RULES:
        path = root / rule["relative_path"]
        data = parsed.get(path)

        if not isinstance(data, dict):
            errors.append(f'{rule["name"]}: brak lub niepoprawny plik config')
            continue

        found_count = 0
        for faction_id, faction_data in data.items():
            configuration = get_building_configuration(
                faction_data,
                rule["building"],
            )
            if configuration is None:
                errors.append(
                    f'{rule["name"]}: brak configuration dla {faction_id} / '
                    f'{rule["building"]}'
                )
                continue

            found_count += 1

            # VCMI 1.8 beta displays a blank dialog for an explicit empty message.
            for field in ("onEmptyMessage", "onVisitedMessage"):
                if field in configuration:
                    errors.append(
                        f'{rule["name"]}: {faction_id} zawiera {field}, usun pole'
                    )

            rewards = configuration.get("rewards")
            if not isinstance(rewards, list) or not rewards:
                errors.append(
                    f'{rule["name"]}: {faction_id} nie ma niepustej listy rewards'
                )

        if found_count != rule["expected_count"]:
            errors.append(
                f'{rule["name"]}: znaleziono {found_count} konfiguracji, '
                f'oczekiwano {rule["expected_count"]}'
            )

    if errors:
        report.error(
            "Town rewardables nie spelniaja wzorca dla VCMI 1.8 beta:\n  - "
            + "\n  - ".join(errors)
        )
    else:
        report.ok(
            "Town rewardables bez pol onEmptyMessage i "
            "onVisitedMessage: Gold 12, Silos 12, Ritual 11."
        )


def check_golden_goose_estates(
    root: Path,
    parsed: dict[Path, Any],
    report: Report,
) -> None:
    goose_path = root / GOLDEN_GOOSE_MOD
    estates_path = root / ESTATES_MOD
    errors: list[str] = []

    goose = parsed.get(goose_path)
    estates = parsed.get(estates_path)

    if not isinstance(goose, dict):
        errors.append(f"Brak lub niepoprawny {GOLDEN_GOOSE_MOD}")
    if not isinstance(estates, dict):
        errors.append(f"Brak lub niepoprawny {ESTATES_MOD}")

    if isinstance(goose, dict):
        depends = goose.get("depends")
        if not isinstance(depends, list):
            errors.append("Golden Goose: depends nie jest lista")
        elif ESTATES_DEPENDENCY not in depends:
            errors.append(
                "Golden Goose nie zalezy od "
                f"{ESTATES_DEPENDENCY}"
            )

    if errors:
        report.error(
            "Problem zaleznosci Golden Goose -> Estates:\n  - "
            + "\n  - ".join(errors)
        )
    else:
        report.ok(
            "Golden Goose poprawnie zalezy od "
            "hirki-plus-patch.skills.estates, a modul Estates istnieje."
        )


def check_pipeline_safe_town_runtime_translations(
    root: Path,
    parsed: dict[Path, Any],
    report: Report,
) -> None:
    errors: list[str] = []

    for rule in PIPELINE_SAFE_TOWN_TRANSLATIONS:
        module_root = root / rule["module_root"]
        mod_path = module_root / "mod.json"
        english_game_path = (
            module_root / "Content/config/translation/hpp/english/game.json"
        )
        polish_game_path = (
            module_root / "Content/config/translation/hpp/polish/game.json"
        )
        english_legacy_path = module_root / "Content/translation/english.json"
        polish_legacy_path = module_root / "Content/translation/polish.json"

        mod_data = parsed.get(mod_path)
        english_game = parsed.get(english_game_path)
        polish_game = parsed.get(polish_game_path)
        english_legacy = parsed.get(english_legacy_path)
        polish_legacy = parsed.get(polish_legacy_path)

        if not isinstance(mod_data, dict):
            errors.append(f'{rule["name"]}: brak lub niepoprawny mod.json')
            continue

        expected_english = "config/translation/hpp/english/game.json"
        expected_polish = "config/translation/hpp/polish/game.json"

        english_block = mod_data.get("english")
        polish_block = mod_data.get("polish")
        english_paths = (
            english_block.get("translations", [])
            if isinstance(english_block, dict)
            else []
        )
        polish_paths = (
            polish_block.get("translations", [])
            if isinstance(polish_block, dict)
            else []
        )

        if expected_english not in english_paths:
            errors.append(
                f'{rule["name"]}: English game.json nie jest ladowany przez mod.json'
            )
        if expected_polish not in polish_paths:
            errors.append(
                f'{rule["name"]}: Polish game.json nie jest ladowany przez mod.json'
            )

        if not isinstance(english_game, dict):
            errors.append(f'{rule["name"]}: brak angielskiego pipeline-safe game.json')
            english_game = {}
        if not isinstance(polish_game, dict):
            errors.append(f'{rule["name"]}: brak polskiego pipeline-safe game.json')
            polish_game = {}

        if not isinstance(english_legacy, dict):
            english_legacy = {}
        if not isinstance(polish_legacy, dict):
            polish_legacy = {}

        for key in rule["runtime_keys"]:
            if not english_game.get(key):
                errors.append(
                    f'{rule["name"]}: brak niepustego EN runtime key {key} w game.json'
                )
            if not polish_game.get(key):
                errors.append(
                    f'{rule["name"]}: brak niepustego PL runtime key {key} w game.json'
                )
            if key in english_legacy:
                errors.append(
                    f'{rule["name"]}: EN runtime key {key} pozostal w legacy translation'
                )
            if key in polish_legacy:
                errors.append(
                    f'{rule["name"]}: PL runtime key {key} pozostal w legacy translation'
                )

    if errors:
        report.error(
            "Customowe komunikaty nagrod Towns nie sa pipeline-safe:\n  - "
            + "\n  - ".join(errors)
        )
    else:
        report.ok(
            "Runtime translations Gold Halls i Resource Silos sa odseparowane "
            "od pipeline-managed hero texts w EN/PL."
        )


def normalize_launcher_description(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()

    # HPP descriptions use prose and flat Markdown bullet lists. Normalize
    # their soft wraps only; leave other Markdown structures untouched.
    if re.search(r"(?m)^[ \t]*(?:`{3,}|~{3,})", text):
        return text

    plain_line = re.compile(
        r"(?![ \t#><]|(?:[-+*]|\d+[.)])[ \t]|(?:[-*_][ \t]*){3,}$|[=-]+[ \t]*$|\[[^\]]+\]:).+"
    )

    def unwrap_block(block: str) -> str:
        lines = block.split("\n")
        if any(line.endswith(("  ", "\\")) for line in lines):
            return block  # Markdown hard line breaks
        if all(plain_line.fullmatch(line) for line in lines):
            return " ".join(line.rstrip(" ") for line in lines)

        items: list[str] = []
        for line in lines:
            if line.startswith(("* ", "- ", "+ ")) and plain_line.fullmatch(line[2:]):
                items.append(line.rstrip(" "))
            elif items and line.startswith("  ") and plain_line.fullmatch(line[2:]):
                items[-1] += " " + line[2:].rstrip(" ")
            else:
                return block  # unsupported or nested Markdown block
        return "\n".join(items)

    return "\n\n".join(unwrap_block(block) for block in text.split("\n\n"))


def check_root_launcher_descriptions(
    root: Path,
    parsed: dict[Path, Any],
    mode: ResolvedMode,
    report: Report,
) -> None:
    root_mod_path = root / "mod.json"
    root_mod = parsed.get(root_mod_path)
    errors: list[str] = []

    if not isinstance(root_mod, dict):
        report.error("Problem z rootowymi opisami Launchera: brak root mod.json")
        return

    english_runtime = normalize_launcher_description(root_mod.get("description"))
    polish_block = root_mod.get("polish")
    polish_runtime = normalize_launcher_description(
        polish_block.get("description") if isinstance(polish_block, dict) else ""
    )

    if mode == "launcher":
        if not english_runtime:
            errors.append("root mod.json nie zawiera finalnego opisu English")
        if not polish_runtime:
            errors.append("root mod.json nie zawiera finalnego opisu Polish")

        if errors:
            report.error(
                "Problem z finalnymi opisami Launchera:\n  - "
                + "\n  - ".join(errors)
            )
        else:
            report.ok(
                "Paczka Launchera zawiera niepuste finalne opisy root EN/PL "
                "w mod.json; source-only description/*.md nie sa wymagane."
            )
        return

    english_path = root / "description/english.md"
    polish_path = root / "description/polish.md"

    if not english_path.is_file():
        errors.append("Brak description/english.md")
    if not polish_path.is_file():
        errors.append("Brak description/polish.md")

    if errors:
        report.error(
            "Problem z rootowymi opisami Launchera:\n  - "
            + "\n  - ".join(errors)
        )
        return

    english_source = normalize_launcher_description(
        english_path.read_text(encoding="utf-8-sig")
    )
    polish_source = normalize_launcher_description(
        polish_path.read_text(encoding="utf-8-sig")
    )

    if english_runtime != english_source:
        errors.append(
            "root mod.json description rozni sie od description/english.md"
        )
    if polish_runtime != polish_source:
        errors.append(
            "root mod.json polish.description rozni sie od description/polish.md"
        )

    if errors:
        report.error(
            "Rootowe opisy Launchera nie sa zsynchronizowane:\n  - "
            + "\n  - ".join(errors)
        )
    else:
        report.ok(
            "Rootowe opisy Launchera EN/PL sa zgodne z "
            "description/english.md i description/polish.md."
        )


def print_report(prepared: PreparedRoot, report: Report) -> int:
    print("=" * 72)
    print("HPP PREFLIGHT")
    print(f"Input: {prepared.input_path}")
    print(f"Mode:  {prepared.mode}")
    print(f"Root:  {prepared.root}")
    print("=" * 72)

    for message in report.passed:
        print(f"[OK]   {message}")
    for message in report.warnings:
        print(f"[WARN] {message}")
    for message in report.errors:
        print(f"[FAIL] {message}")

    for message in report.information:
        print(f"[INFO] {message}")

    print("-" * 72)
    print(
        f"Wynik: {len(report.passed)} OK, "
        f"{len(report.warnings)} WARN, "
        f"{len(report.errors)} FAIL"
    )

    if report.errors:
        print("PREFLIGHT FAILED")
        return 1

    print("PREFLIGHT PASSED")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Walidacja source HPP oraz folderow/ZIP-ow instalowanych przez "
            "VCMI Launcher."
        )
    )
    parser.add_argument(
        "root",
        nargs="?",
        type=Path,
        help=(
            "Folder root HPP albo ZIP folderu Launchera. Domyslnie katalog "
            "nadrzedny folderu tools, w ktorym znajduje sie ten skrypt."
        ),
    )

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--launcher-package",
        dest="mode",
        action="store_const",
        const="launcher",
        help="Wymus odczyt zagniezdzonych content.zip paczki Launchera.",
    )
    mode_group.add_argument(
        "--source",
        dest="mode",
        action="store_const",
        const="source",
        help="Wymus walidacje pelnego source/repo.",
    )
    mode_group.add_argument(
        "--mode",
        dest="mode",
        choices=("auto", "source", "launcher"),
        help="Jawnie wybierz tryb; domyslnie auto.",
    )
    parser.add_argument(
        "--translation-details",
        action="store_true",
        help="Wyswietl braki PL, teksty konfliktow i zmiany w snapshocie.",
    )
    snapshot_group = parser.add_mutually_exclusive_group()
    snapshot_group.add_argument(
        "--write-translation-snapshot", type=Path,
        help="Zapisz istniejace teksty PL do nowego pliku JSON bez nadpisywania.",
    )
    snapshot_group.add_argument(
        "--compare-translation-snapshot", type=Path,
        help="Porownaj aktualne tlumaczenia PL z zapisanym snapshotem.",
    )
    parser.set_defaults(mode="auto")
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    if args.root is None:
        input_path = Path(__file__).resolve().parent.parent
    else:
        input_path = args.root

    try:
        with prepare_root(input_path, args.mode) as prepared:
            report = Report()

            check_launcher_archives(prepared.launcher_stats, report)
            check_root(prepared.root, prepared.mode, report)
            check_conflict_markers(prepared.root, report)

            parsed = check_json_files(prepared.root, report)
            if parsed:
                check_vcmi_minimum(prepared.root, parsed, report)
                check_mod_file_references(prepared.root, parsed, report)
                check_translation_references(prepared.root, parsed, report)
                check_translation_format(prepared.root, parsed, report)
                check_translation_conflicts(
                    prepared.root, parsed, report, args.translation_details
                )
                # Coverage may fail for known gaps. Capturing the remaining
                # valid translations is still useful before synchronization.
                check_translation_snapshot(
                    prepared, parsed, report, args, not report.errors
                )
                check_forbidden_silent_empty(prepared.root, report)
                check_town_rewardables(prepared.root, parsed, report)
                check_golden_goose_estates(prepared.root, parsed, report)
                check_root_launcher_descriptions(
                    prepared.root,
                    parsed,
                    prepared.mode,
                    report,
                )
                check_pipeline_safe_town_runtime_translations(
                    prepared.root,
                    parsed,
                    report,
                )
                report_translation_coverage(
                    prepared.root, parsed, report, args.translation_details
                )

            return print_report(prepared, report)

    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        fallback = PreparedRoot(
            input_path=input_path.expanduser().resolve(),
            root=input_path.expanduser().resolve(),
            mode="launcher" if args.mode == "launcher" else "source",
        )
        report = Report()
        report.error(str(exc))
        return print_report(fallback, report)


if __name__ == "__main__":
    sys.exit(main())
