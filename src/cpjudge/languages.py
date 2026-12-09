"""The toolchains a submission may be written in.

One table, read by the judge (how to compile and run), by the package builder
(which language a Polygon solution is in) and, through ``describe()``, by
ams-api so the statement shows the exact compiler line a contestant gets.

Time limits are set by the problem setter for C++. Slower runtimes get a
fixed multiplier, shown on the statement, so nobody is surprised by it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Language:
    id: str
    name: str
    source_name: str
    """File name the source is saved under inside the box."""
    compile: tuple[str, ...] | None
    """argv; ``{src}`` and ``{exe}`` are substituted. None for interpreted."""
    run: tuple[str, ...]
    tl_multiplier: float = 1.0
    processes: int = 1
    """Threads/processes allowed while running. The JVM needs many."""
    address_space_limit: bool = True
    """Whether an RLIMIT_AS memory cap is safe (it is not for the JVM). Only
    matters on hosts without cgroups, i.e. local development."""
    extra_memory_mb: int = 0
    """Added to the memory limit for runtimes with a fixed overhead."""
    aliases: tuple[str, ...] = field(default_factory=tuple)


_GCC_FLAGS = ("-O2", "-pipe", "-static", "-DONLINE_JUDGE", "-DAMS")

LANGUAGES: dict[str, Language] = {
    lang.id: lang
    for lang in (
        Language(
            id="c",
            name="C17 (GCC 13)",
            source_name="main.c",
            compile=("/usr/bin/gcc", "-std=gnu17", *_GCC_FLAGS, "-o", "{exe}", "{src}", "-lm"),
            run=("./main",),
            aliases=("c.gcc", "c11", "c17"),
        ),
        Language(
            id="cpp17",
            name="C++17 (GCC 13)",
            source_name="main.cpp",
            compile=("/usr/bin/g++", "-std=gnu++17", *_GCC_FLAGS, "-o", "{exe}", "{src}"),
            run=("./main",),
            aliases=("cpp.g++17", "c++17", "cpp.g++", "cpp.g++14", "cpp.g++11"),
        ),
        Language(
            id="cpp20",
            name="C++20 (GCC 13)",
            source_name="main.cpp",
            compile=("/usr/bin/g++", "-std=gnu++20", *_GCC_FLAGS, "-o", "{exe}", "{src}"),
            run=("./main",),
            aliases=(
                "cpp.g++20",
                "c++20",
                "cpp.gcc11-64-winlibs-g++20",
                "cpp.gcc13-64-winlibs-g++20",
            ),
        ),
        Language(
            id="cpp23",
            name="C++23 (GCC 13)",
            source_name="main.cpp",
            compile=("/usr/bin/g++", "-std=gnu++23", *_GCC_FLAGS, "-o", "{exe}", "{src}"),
            run=("./main",),
            aliases=("cpp", "c++23", "cpp.g++23", "cpp.gcc14-64-msys2-g++23"),
        ),
        Language(
            id="python3",
            name="Python 3.12",
            source_name="main.py",
            compile=("/usr/bin/python3", "-m", "py_compile", "{src}"),
            run=("/usr/bin/python3", "-S", "main.py"),
            tl_multiplier=3.0,
            extra_memory_mb=16,
            aliases=("python.3", "python", "py3", "py"),
        ),
        Language(
            id="pypy3",
            name="PyPy 3",
            source_name="main.py",
            compile=None,
            run=("/usr/bin/pypy3", "main.py"),
            tl_multiplier=2.0,
            extra_memory_mb=64,
            aliases=("python.pypy3", "pypy", "python.pypy3-64"),
        ),
        Language(
            id="java21",
            name="Java 21 (OpenJDK)",
            source_name="Main.java",
            compile=("/usr/bin/javac", "-encoding", "UTF-8", "-J-Xmx768m", "-J-Xss64m", "{src}"),
            run=("/usr/bin/java", "-XX:+UseSerialGC", "-Xss64m", "-Xmx{mem}m", "-cp", ".", "{cls}"),
            tl_multiplier=1.5,
            processes=64,
            address_space_limit=False,
            extra_memory_mb=128,
            aliases=("java", "java.21", "java11", "java17", "java8", "java.8", "java.11"),
        ),
    )
}

_ALIASES: dict[str, str] = {}
for _lang in LANGUAGES.values():
    _ALIASES[_lang.id] = _lang.id
    for _alias in _lang.aliases:
        _ALIASES[_alias.lower()] = _lang.id

DEFAULT_CONTEST_LANGUAGES = ("cpp17", "cpp20", "c", "python3", "pypy3", "java21")


class UnknownLanguage(ValueError):
    pass


def resolve(identifier: str) -> Language:
    """A language by id, alias, or Polygon source type (``cpp.g++17``)."""
    key = (identifier or "").strip().lower()
    if key in _ALIASES:
        return LANGUAGES[_ALIASES[key]]
    # Polygon types are open-ended (``cpp.msys2-mingw64-9-g++17``): fall back
    # on the family and the standard named in them.
    if key.startswith("cpp") or "g++" in key:
        for std in ("23", "20", "17"):
            if std in key:
                return LANGUAGES[f"cpp{std}"]
        return LANGUAGES["cpp17"]
    if key.startswith("c."):
        return LANGUAGES["c"]
    if key.startswith("java"):
        return LANGUAGES["java21"]
    if "pypy" in key:
        return LANGUAGES["pypy3"]
    if key.startswith("python"):
        return LANGUAGES["python3"]
    raise UnknownLanguage(f"unsupported language {identifier!r}")


_JAVA_PUBLIC_CLASS = re.compile(r"public\s+(?:final\s+)?class\s+([A-Za-z_][A-Za-z0-9_]*)")


def java_class(source: str) -> str:
    """The class a Java submission must be run as.

    Contestants name their class anything; requiring ``Main`` fails people on
    a technicality, so the file is named after the public class instead.
    """
    match = _JAVA_PUBLIC_CLASS.search(source)
    return match.group(1) if match else "Main"


def source_name(lang: Language, source: str) -> str:
    if lang.id == "java21":
        return f"{java_class(source)}.java"
    return lang.source_name


def run_argv(lang: Language, source: str, memory_mb: int) -> list[str]:
    cls = java_class(source) if lang.id == "java21" else ""
    return [part.replace("{mem}", str(memory_mb)).replace("{cls}", cls) for part in lang.run]


def describe() -> list[dict[str, object]]:
    """Public facts per language, for statements and the admin UI."""
    out = []
    for lang in LANGUAGES.values():
        out.append(
            {
                "id": lang.id,
                "name": lang.name,
                "tl_multiplier": lang.tl_multiplier,
                "compile": " ".join(lang.compile) if lang.compile else None,
                "run": " ".join(lang.run),
            }
        )
    return out
