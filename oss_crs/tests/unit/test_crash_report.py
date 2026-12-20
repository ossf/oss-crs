# SPDX-License-Identifier: MIT
import pytest

from oss_crs.src.crash_report import parse_crash_report

ASAN = """\
INFO: Running with entropic power schedule
=================================================================
==21==ERROR: AddressSanitizer: heap-buffer-overflow on address 0x5020000000e0 at pc 0x55
WRITE of size 8 at 0x5020000000e0 thread T0
    #0 0x55d0 in __asan_memcpy /src/llvm-project/compiler-rt/lib/asan/x.cpp:63:3
    #1 0x55d1 in {top} /src/mock-c/mock.c:{line}:3
    #2 0x55d2 in ns::Reader::read(char const*, unsigned long) /src/reader.cc:4:3
    #3 0x55d3 in LLVMFuzzerTestOneInput /src/fuzz/fuzz.c:4:3
    #4 0x55d4 in fuzzer::Fuzzer::ExecuteCallback(unsigned char const*) /src/f.cpp:619:13

0x5020000000e0 is located 0 bytes after 16-byte region
allocated by thread T0 here:
    #0 0x55d0 in malloc /src/llvm-project/compiler-rt/lib/asan/y.cpp:68:3
    #1 0x55d1 in allocate /src/mock-c/mock.c:21:29
"""


def _parse(output: str):
    report = parse_crash_report(output)
    assert report is not None
    return report


def test_asan_uses_first_stack_without_runtime_frames():
    report = _parse(ASAN.format(top="parse_section", line=22))

    assert report.type == "heap-buffer-overflow"
    assert report.frames == (
        "parse_section",
        "ns::Reader::read(char const*, unsigned long)",
        "LLVMFuzzerTestOneInput",
    )


def test_signature_ignores_lines_but_not_functions():
    first = _parse(ASAN.format(top="parse_section", line=22))
    moved = _parse(ASAN.format(top="parse_section", line=30))
    other = _parse(ASAN.format(top="parse_header", line=22))

    assert first.signature(3, "a") == moved.signature(3, "b")
    assert first.signature(3, "a") != other.signature(3, "a")


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("ERROR: AddressSanitizer: SEGV on unknown address 0x0 (pc 0x1)", "SEGV"),
        (
            "ERROR: AddressSanitizer: attempting double-free on 0x602 in thread T0:",
            "attempting double-free",
        ),
        (
            "ERROR: AddressSanitizer: requested allocation size 0xffff exceeds",
            "requested allocation size",
        ),
        ("ERROR: LeakSanitizer: detected memory leaks", "detected memory leaks"),
        (
            "WARNING: MemorySanitizer: use-of-uninitialized-value",
            "use-of-uninitialized-value",
        ),
        ("WARNING: ThreadSanitizer: data race (pid=7)", "data race"),
        ("ERROR: libFuzzer: out-of-memory (used: 2561Mb; limit: 1Mb)", "out-of-memory"),
        ("ERROR: libFuzzer: deadly signal", "deadly signal"),
        (
            "/src/a.c:3:9: runtime error: signed integer overflow: 2147483647 + 1",
            "signed integer overflow",
        ),
        (
            "/src/a.c:3:9: runtime error: index 7 out of bounds for type 'int [4]'",
            "index N out of bounds for type 'int [N]'",
        ),
    ],
)
def test_native_crash_types(header: str, expected: str):
    assert _parse(f"==1=={header}\n    #0 0x1 in parse /src/a.c:3:9\n").type == expected


def test_sanitizer_error_wins_over_recovered_ubsan_message():
    report = _parse(
        "/src/a.c:1:2: runtime error: division by zero\n"
        + ASAN.format(top="parse_section", line=1)
    )

    assert report.type == "heap-buffer-overflow"


def test_libc_and_unsymbolized_frames():
    report = _parse(
        "==1==ERROR: AddressSanitizer: ABRT on unknown address 0x1\n"
        "    #0 0x1 in raise (/lib/x86_64-linux-gnu/libc.so.6+0x4300a)\n"
        "    #1 0x2  (/usr/lib/libfoo.so+0x10)\n"
        "    #2 0x3  (/out/fuzz+0x1234) (BuildId: abc)\n"
        "    #3 0x4 in check (/out/fuzz+0x99)\n"
    )

    assert report.frames == ("fuzz+0x1234", "check")


def test_std_frames_are_skipped_but_not_functions_returning_std_types():
    report = _parse(
        "==1==ERROR: AddressSanitizer: SEGV on unknown address\n"
        "    #0 0x1 in std::__1::vector<int>::at(unsigned long) /usr/include/v:1:1\n"
        "    #1 0x2 in std::string ns::convert(int) /src/a.cc:1:1\n"
    )

    assert report.frames == ("std::string ns::convert(int)",)


def test_recursion_signature_is_independent_of_depth():
    def crash(order: list[str], leaf: str) -> str:
        frames = [leaf, *order * 20]
        return (
            "==1==ERROR: AddressSanitizer: stack-overflow on address 0x1\n"
            + "".join(
                f"    #{i} 0x1 in {name} /src/a.c:1:1\n"
                for i, name in enumerate(frames)
            )
        )

    first = _parse(crash(["even", "odd"], "leaf_a"))
    second = _parse(crash(["odd", "even"], "leaf_b"))

    assert first.top_frames(3) == ("even", "odd")
    assert first.signature(3, "a") == second.signature(3, "b")


def test_timeouts_share_a_signature_and_frameless_crashes_do_not():
    timeout = _parse(
        "==1== ERROR: libFuzzer: timeout after 25 seconds\n    #0 0x1 in a /src/a.c:1\n"
    )
    frameless = _parse("==1==ERROR: AddressSanitizer: SEGV on unknown address\n")

    assert timeout.type == "timeout"
    assert timeout.signature(3, "a") == timeout.signature(3, "b")
    assert frameless.signature(3, "a") != frameless.signature(3, "b")


def test_java_exception():
    report = _parse(
        "== Java Exception: java.lang.ArrayIndexOutOfBoundsException: Index 5\n"
        "\tat java.base/java.util.Arrays.copy(Arrays.java:1)\n"
        "\tat com.example.Parser.read(Parser.java:10)\n"
        "\tat com.example.Fuzz.fuzzerTestOneInput(Fuzz.java:5)\n"
        "Caused by: java.lang.Error\n"
        "\tat com.example.Other.call(Other.java:1)\n"
        "== libFuzzer crashing input ==\n"
    )

    assert report.type == "ArrayIndexOutOfBoundsException"
    assert report.frames == (
        "com.example.Parser.read",
        "com.example.Fuzz.fuzzerTestOneInput",
    )


def test_python_exception_lists_innermost_frame_first():
    report = _parse(
        " === Uncaught Python exception: ===\n"
        "ValueError: bad input\n"
        "Traceback (most recent call last):\n"
        '  File "/src/fuzz.py", line 9, in TestOneInput\n'
        "    parse(data)\n"
        '  File "/src/pkg/parser.py", line 3, in parse\n'
        "    raise ValueError\n"
        "\n"
        "==9== ERROR: libFuzzer: fuzz target exited\n"
    )

    assert report.type == "ValueError"
    assert report.frames == ("parser.py:parse", "fuzz.py:TestOneInput")


def test_go_panic_is_not_grouped_by_runtime_frames():
    report = _parse(
        "panic: runtime error: index out of range [5] with length 3\n"
        "\n"
        "goroutine 17 [running, locked to thread]:\n"
        "panic({0x5f, 0xc0})\n\t/root/.go/src/runtime/panic.go:884 +0x213\n"
        "example.com/pkg.(*Reader).Next(0xc000, {0x1, 0x2})\n\t/src/r.go:12 +0x1d\n"
        "main.LLVMFuzzerTestOneInput(...)\n\t./main.go:21\n"
        "==9== ERROR: libFuzzer: deadly signal\n"
        "    #0 0x1 in runtime.raise.abi0 runtime/sys_linux_amd64.s:154\n"
    )

    assert report.type == "index out of range [N] with length N"
    assert report.frames == (
        "example.com/pkg.(*Reader).Next",
        "main.LLVMFuzzerTestOneInput",
    )


def test_output_without_crash_report():
    assert parse_crash_report("Running: /testcase\npanic: user message\n") is None


def test_rust_panic_is_grouped_by_project_frames():
    report = _parse(
        "==1==ERROR: AddressSanitizer: ABRT on unknown address 0x1\n"
        "    #0 0x1 in __asan::ReportDeadlySignal() (/out/fuzz+0x1)\n"
        "    #1 0x1 in std::sys::abort_internal /rustc/unix.rs:1:1\n"
        "    #2 0x1 in core::slice::index::slice_end_index_len_fail /rustc/i.rs:1\n"
        "    #3 0x1 in png::decode /src/png/lib.rs:1:1\n"
        "    #4 0x1 in rust_fuzzer_test_input /src/fuzz.rs:1:1\n"
    )

    assert report.frames == ("png::decode", "rust_fuzzer_test_input")


@pytest.mark.parametrize(
    ("frame", "expected"),
    [
        ("0x1 in (anonymous namespace)::A::b(int) /src/a.cc:1:1", None),
        ("0x1 in ns::operator/(ns::A, int) /src/a.cc:1:1", None),
        ("0x1 in parse src/a.c:3:4", "parse"),
        ("inc src/a.c:3:4 (fuzz+0x123)", "inc"),
    ],
)
def test_native_frame_formats(frame: str, expected: str | None):
    report = _parse(f"==1==ERROR: AddressSanitizer: SEGV on x\n    #0 {frame}\n")

    assert report.frames == (expected or frame[7:].rsplit(" /", 1)[0],)


def test_repeated_panic_lines_without_goroutine_are_not_a_go_crash():
    assert parse_crash_report("panic: noisy target\n" * 50_000) is None
