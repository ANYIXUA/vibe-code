from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCAN_TARGETS = [
    ROOT / "app",
    ROOT / "docs",
    ROOT / "frontend" / "console" / "src",
    ROOT / "tests",
    ROOT / "README.md",
]
TEXT_SUFFIXES = {".py", ".md", ".jsx", ".js", ".css", ".html", ".json", ".yml", ".yaml"}
IGNORED_PARTS = {"__pycache__", "node_modules"}
MOJIBAKE_MARKERS = tuple(
    chr(codepoint)
    for codepoint in (
        0x93B5,  # mojibake marker for old corrupted Chinese comments
        0x9428,
        0x93C4,
        0x9286,
        0x951B,
        0x7BDB,
        0x4E7C,
        0x4E7A,
        0x4E67,
        0x4E63,
    )
)


def _iter_first_party_text_files():
    for target in SCAN_TARGETS:
        files = [target] if target.is_file() else target.rglob("*")
        for path in files:
            if not path.is_file():
                continue
            if path.suffix not in TEXT_SUFFIXES:
                continue
            if any(part in IGNORED_PARTS for part in path.parts):
                continue
            yield path


def test_first_party_text_files_do_not_contain_mojibake_markers() -> None:
    offenders: list[str] = []
    for path in _iter_first_party_text_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        markers = [marker for marker in MOJIBAKE_MARKERS if marker in text]
        if markers:
            relative_path = path.relative_to(ROOT).as_posix()
            offenders.append(f"{relative_path}: {''.join(markers)}")

    assert offenders == []
