# SPDX-License-Identifier: MIT
import hashlib
import re
from collections import Counter
from dataclasses import dataclass

TIMEOUT = "timeout"

_SANITIZER_RE = re.compile(
    r"(?:ERROR|WARNING): (?:Address|HWAddress|Leak|Memory|Thread|UndefinedBehavior)"
    r"Sanitizer: (?P<type>.+)"
)
_UBSAN_RE = re.compile(r":\d+(?::\d+)?: runtime error: (?P<type>.+)")
_LIBFUZZER_RE = re.compile(r"ERROR: libFuzzer: (?P<type>.+)")
_JAVA_RE = re.compile(r"^== Java Exception: (?P<type>[\w.$]+)(?P<message>.*)", re.M)
_PYTHON_RE = re.compile(
    r"^ *=== Uncaught Python exception: ===\n(?P<type>[\w.]+)", re.M
)
_GO_RE = re.compile(r"^(?:panic|fatal error): (?P<type>.+)", re.M)
_GOROUTINE_RE = re.compile(r"^goroutine \d+ .*:\n", re.M)

_NATIVE_FRAME_RE = re.compile(
    r"^\s*#(?P<index>\d+)\s+(?:0x[0-9a-f]+\s+)?(?:in\s+)?(?P<body>\S.*)$"
)
_NATIVE_LOCATION_RE = re.compile(r"(?:^|\s)(?:/|<null>|\([^\s()]+\+0x[0-9a-f]+\)).*$")
_RELATIVE_LOCATION_RE = re.compile(r"[^\s:]+:\d+(?::\d+)?")
_MODULE_OFFSET_RE = re.compile(r"\((?P<module>\S+)\+(?P<offset>0x[0-9a-f]+)\)")
_JAVA_FRAME_RE = re.compile(r"^\s+at (?:[\w.@-]*/)*(?P<function>[^\s(/]+)\(")
_PYTHON_FRAME_RE = re.compile(
    r'^\s*File "(?P<path>[^"]+)", line \d+, in (?P<function>.+)$', re.M
)

_HARNESS_ENTRY_RE = re.compile(
    r"LLVMFuzzerTestOneInput|\bfuzzerTestOneInput|\bTestOneInput|rust_fuzzer_test_input"
)
_IGNORED_NATIVE_RE = re.compile(
    r"^(?:"
    r"__(?:asan|hwasan|lsan|msan|tsan|ubsan|sanitizer|interceptor|libc|assert|cxa"
    r"|pthread|GI|rust)(?:_|::)"
    r"|___interceptor_|fuzzer::|operator (?:new|delete)\b"
    r"|(?:void )?std::[^ (]*(?:\(|<|$)"
    r"|core::(?:panicking|option|result|slice|str|cell)::|rust_(?:panic|begin_unwind)"
    r"|(?:abort|raise|gsignal|pthread_kill|malloc|calloc|realloc|free|strdup"
    r"|mem(?:cpy|move|set|cmp|chr)|str(?:n?len|n?cmp|n?cpy|n?cat|r?chr|str))$"
    r")"
)
_IGNORED_LOCATION_RE = re.compile(r"^\(?/(?:usr/)?lib(?:32|64)?/|/compiler-rt/")
_IGNORED_JAVA_RE = re.compile(
    r"^(?:java|javax|jdk|sun)\.|^com\.code_intelligence\.jazzer\."
)
_IGNORED_GO_RE = re.compile(r"^(?:runtime|testing|log)\.|^panic$")


@dataclass(frozen=True)
class CrashReport:
    type: str
    frames: tuple[str, ...]
    recursive: bool = False

    def top_frames(self, limit: int) -> tuple[str, ...]:
        if self.recursive:
            counts = Counter(self.frames)
            cycle = sorted(name for name, count in counts.items() if count > 1)
            if cycle:
                return tuple(cycle)
        return self.frames[:limit]

    def signature(self, limit: int, fallback: str) -> str:
        frames = self.top_frames(limit)
        if not frames and self.type != TIMEOUT:
            frames = (fallback,)
        return hashlib.sha256("\n".join((self.type, *frames)).encode()).hexdigest()[:12]


def _normalize_type(description: str) -> str:
    if description.startswith("timeout after"):
        return TIMEOUT
    return re.split(r" on | \(|:|\s0x|\s\d", description, maxsplit=1)[0].strip()


def _normalize_values(description: str) -> str:
    return re.sub(
        r"(?<![\w.])-?(?:0x[0-9a-f]+|\d+(?:\.\d+)?(?:e[+-]?\d+)?)\b",
        "N",
        description.split(": ", 1)[0],
    ).strip()


def _until_harness(frames: list[str]) -> tuple[str, ...]:
    for index, frame in enumerate(frames):
        if _HARNESS_ENTRY_RE.search(frame):
            return tuple(frames[: index + 1])
    return tuple(frames)


def _split_native_frame(body: str) -> tuple[str, str]:
    match = _NATIVE_LOCATION_RE.search(body)
    function = body[: match.start()].rstrip() if match else body
    location = match[0].strip() if match else ""
    name, _, tail = function.rpartition(" ")
    if name and _RELATIVE_LOCATION_RE.fullmatch(tail):
        return name.rstrip(), location or tail
    return function, location


def _native_frames(text: str) -> tuple[str, ...]:
    frames: list[str] = []
    last_index = -1
    for line in text.splitlines():
        match = _NATIVE_FRAME_RE.match(line)
        if match is None:
            if last_index >= 0 and not line.strip():
                break
            continue
        index = int(match["index"])
        if index <= last_index:
            break
        last_index = index

        function, location = _split_native_frame(match["body"])
        if _IGNORED_LOCATION_RE.search(location):
            continue
        if not function:
            module = _MODULE_OFFSET_RE.match(location)
            if module is None:
                continue
            function = f"{module['module'].rsplit('/', 1)[-1]}+{module['offset']}"
        if not _IGNORED_NATIVE_RE.match(function):
            frames.append(function)
    return _until_harness(frames)


def _parse_java(output: str) -> CrashReport | None:
    header = _JAVA_RE.search(output)
    if header is None:
        return None
    frames: list[str] = []
    seen_frame = False
    for line in output[header.end() :].splitlines():
        match = _JAVA_FRAME_RE.match(line)
        if match is None:
            if seen_frame:
                break
            continue
        seen_frame = True
        if not _IGNORED_JAVA_RE.match(match["function"]):
            frames.append(match["function"])
    return CrashReport(
        type=header["type"].rsplit(".", 1)[-1],
        frames=_until_harness(frames),
        recursive="StackOverflowError" in header["type"]
        or "Stack overflow" in header["message"],
    )


def _parse_python(output: str) -> CrashReport | None:
    header = _PYTHON_RE.search(output)
    if header is None:
        return None
    traceback = re.split(r"\n\s*\n|\n==", output[header.end() :], maxsplit=1)[0]
    frames = [
        f"{match['path'].rsplit('/', 1)[-1]}:{match['function']}"
        for match in _PYTHON_FRAME_RE.finditer(traceback)
        if "/atheris/" not in match["path"]
    ]
    return CrashReport(
        type=header["type"],
        frames=_until_harness(frames[::-1]),
        recursive=header["type"] == "RecursionError",
    )


def _parse_go(output: str) -> CrashReport | None:
    goroutine = _GOROUTINE_RE.search(output)
    if goroutine is None:
        return None
    header = _GO_RE.search(output, 0, goroutine.start())
    if header is None:
        return None
    frames: list[str] = []
    for line in output[goroutine.end() :].splitlines():
        if not line.strip():
            break
        function, separator, _ = line.rpartition("(")
        if line[0].isspace() or not separator or _IGNORED_GO_RE.match(function):
            continue
        frames.append(function)
    description = header["type"].removeprefix("runtime error: ")
    return CrashReport(
        type=_normalize_values(description),
        frames=_until_harness(frames),
        recursive="stack overflow" in description,
    )


def _parse_native(output: str) -> CrashReport | None:
    for pattern, normalize in (
        (_SANITIZER_RE, _normalize_type),
        (_UBSAN_RE, _normalize_values),
        (_LIBFUZZER_RE, _normalize_type),
    ):
        header = pattern.search(output)
        if header is None:
            continue
        crash_type = normalize(header["type"])
        frames = () if crash_type == TIMEOUT else _native_frames(output[header.end() :])
        return CrashReport(
            type=crash_type,
            frames=frames,
            recursive=crash_type == "stack-overflow",
        )
    return None


def parse_crash_report(output: str) -> CrashReport | None:
    for parser in (_parse_java, _parse_python, _parse_go, _parse_native):
        report = parser(output)
        if report is not None:
            return report
    return None
