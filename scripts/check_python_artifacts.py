#!/usr/bin/env python3
"""Check the built wheel and source archive retain runtime resources.

Two things are refused here, and both are refusals rather than warnings:

* a dependency this product must never carry - the retired Telegram bot, or
  anything outside the reviewed set (the verified Core wheel is allowed: it
  is injected into the build environment, not fetched from an index);
* any dictionary database. ``terms.db`` and ``knowledge.db`` are built on
  the owner's machine from licensed game data, so a ``.db`` file inside a
  published artifact would redistribute that data.
"""
from __future__ import annotations

import email.parser
import re
import tarfile
import tomllib
import zipfile
from pathlib import Path

DATABASE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
# The release wheel is installed with --no-deps. Source mode runs its
# managed API and dictionary builder with the dependencies declared here.
ALLOWED_DEPENDENCIES = frozenset(
    {"pyside6", "certifi", "httpx", "keyring", "qasync",
     "cachetools", "rapidfuzz", "tenacity", "pypinyin", "anyio", "fastapi", "uvicorn"}
)


def _dependency_name(requirement: str) -> str:
    return re.split(r"[<>=!~;\[ (]", requirement.strip().lower(), maxsplit=1)[0]


def _is_database(name: str) -> bool:
    return name.lower().endswith(DATABASE_SUFFIXES)


root = Path(__file__).resolve().parents[1]
project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
version = project["version"]
resources = root / "src" / "wuwaterm_client" / "resources"
expected = {p.relative_to(resources).as_posix(): p.read_bytes() for p in resources.rglob("*") if p.is_file()}
with zipfile.ZipFile(root / "dist" / f"wuwaterm_client-{version}-py3-none-any.whl") as wheel:
    prefix = "wuwaterm_client/resources/"
    actual = {name[len(prefix):]: wheel.read(name) for name in wheel.namelist() if name.startswith(prefix) and not name.endswith("/")}
    assert actual == expected, "wheel resources or license notices differ from source"
    metadata = email.parser.BytesParser().parsebytes(wheel.read(f"wuwaterm_client-{version}.dist-info/METADATA"))
    assert metadata["Version"] == version and metadata["Requires-Python"] == project["requires-python"]
    dependencies = metadata.get_all("Requires-Dist", [])
    names = {_dependency_name(item) for item in dependencies}
    assert "python-telegram-bot" not in names, "the retired Telegram bot must not be a dependency"
    # Only the base requirements are reviewed here; extras (dev, build) are
    # tooling and may grow without changing what the application ships.
    base_names = {
        _dependency_name(item) for item in dependencies if "extra ==" not in item
    }
    assert base_names <= ALLOWED_DEPENDENCIES, f"unreviewed dependency: {sorted(base_names - ALLOWED_DEPENDENCIES)}"
    databases = [name for name in wheel.namelist() if _is_database(name)]
    assert not databases, f"wheel contains dictionary databases: {databases}"
    assert wheel.read(f"wuwaterm_client-{version}.dist-info/licenses/LICENSE") == (root / "LICENSE").read_bytes()
with tarfile.open(root / "dist" / f"wuwaterm_client-{version}.tar.gz", "r:gz") as archive:
    prefix = f"wuwaterm_client-{version}/"
    for name in ("LICENSE", "main.py", "WuwaTerm.spec", "build.ps1", "uv.lock", "core-lock.json", "contracts/sources.json", "provenance/client-source.json"):
        member = archive.extractfile(prefix + name)
        assert member is not None and member.read() == (root / name).read_bytes(), f"source archive differs: {name}"
    for name, data in expected.items():
        member = archive.extractfile(prefix + "src/wuwaterm_client/resources/" + name)
        assert member is not None and member.read() == data, f"source archive resource differs: {name}"
    databases = [name for name in archive.getnames() if _is_database(name)]
    assert not databases, f"source archive contains dictionary databases: {databases}"
print(f"wheel and sdist contain {len(expected)} exact runtime resources and their licenses")
