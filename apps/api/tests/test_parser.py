"""Tree-sitter chunking: function/class boundaries, names and line ranges."""
import pytest

from app.indexing import parser

pytestmark = pytest.mark.skipif(not parser._TS_AVAILABLE, reason="tree-sitter not installed")


def _summary(path: str, source: str) -> list[tuple[str, str, int, int]]:
    return [(c.kind, c.name, c.start_line, c.end_line) for c in parser.chunk_file(path, source)]


def test_python_functions_and_classes_with_line_ranges():
    src = (
        "import os\n\n"
        "class Greeter:\n"
        "    def hello(self, name):\n"
        "        return f'hi {name}'\n\n"
        "def main():\n"
        "    print(Greeter().hello('x'))\n"
    )
    assert _summary("demo.py", src) == [("class", "Greeter", 3, 5), ("function", "main", 7, 8)]


def test_typescript_exported_definitions_are_named():
    # Exported declarations are wrapped in an export_statement; the name and
    # kind must come from the inner declaration (they used to be "<anonymous>").
    src = (
        "export class Api {\n  get(id: string) { return id }\n}\n"
        "export function boot(): void {}\n"
        "export const handler = async (req: Request) => req;\n"
        "export interface Options { retries: number }\n"
        "export type Id = string;\n"
        "export enum Mode { Fast, Safe }\n"
        "export default function main() {}\n"
    )
    assert _summary("demo.ts", src) == [
        ("class", "Api", 1, 3),
        ("function", "boot", 4, 4),
        ("variable", "handler", 5, 5),
        ("interface", "Options", 6, 6),
        ("type", "Id", 7, 7),
        ("enum", "Mode", 8, 8),
        ("function", "main", 9, 9),
    ]


def test_tsx_components_are_named():
    src = "export function Button({ label }: { label: string }) {\n  return <button>{label}</button>\n}\n"
    assert _summary("Button.tsx", src) == [("function", "Button", 1, 3)]


def test_files_without_definitions_fall_back_to_line_windows():
    src = "\n".join(f"print({i})" for i in range(130))
    chunks = parser.chunk_file("script.py", src)
    assert len(chunks) > 1 and chunks[0].start_line == 1
