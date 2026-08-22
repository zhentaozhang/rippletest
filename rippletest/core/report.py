from dataclasses import dataclass


def markdown_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


@dataclass(frozen=True)
class _ImpactView:
    func_changes: dict[str, set[str]]
    module_files: set[str]
    escalated: dict[str, list[str]]
    data_changes: set[str]
    reads: dict[str, set[str]]
    config_changes: set[str] | None = None

    # 展示优先级:config 变更覆盖一切 > dynamic 文件级回退 > 函数级命中 >
    # module-level > data 依赖(统计读取该数据的测试数) > 无覆盖函数。
    def describe(self, path: str) -> str:
        if self.config_changes and path in self.config_changes:
            return "pytest config - runs everything"
        functions = self.func_changes.get(path)
        if path in self.escalated:
            return (
                f"{', '.join(sorted(functions or []))} -> file-level (dynamic)"
            )
        if functions:
            return ", ".join(sorted(functions))
        if path in self.module_files:
            return "module-level"
        if path in self.data_changes:
            readers = sum(
                1 for paths in self.reads.values() if path in paths)
            suffix = "" if readers == 1 else "s"
            return f"data dep ({readers} reader{suffix})"
        return "no covered funcs"


def impact_tag(
    path: str,
    func_changes: dict[str, set[str]],
    module_files: set[str],
    escalated: dict[str, list[str]],
    data_changes: set[str],
    reads: dict[str, set[str]],
    config_changes: set[str] | None = None,
) -> str:
    return _ImpactView(
        func_changes=func_changes,
        module_files=module_files,
        escalated=escalated,
        data_changes=data_changes,
        reads=reads,
        config_changes=config_changes,
    ).describe(path)


class _MarkdownWriter:
    def __init__(self) -> None:
        self._lines: list[str] = []

    def line(self, text: str = "") -> None:
        self._lines.append(text)

    def table(self, headings: tuple[str, str], rows: list[tuple[str, str]]) -> None:
        left, right = headings
        self.line(f"| {left} | {right} |")
        self.line("|------|--------|")
        for first, second in rows:
            self.line(
                f"| `{markdown_cell(first)}` | {markdown_cell(second)} |")

    def finish(self) -> str:
        return "\n".join(self._lines).rstrip() + "\n"


def _headline(writer: _MarkdownWriter, ref: str | None,
              selected_count: int, total: int,
              empty_action: str = "skip") -> None:
    short_ref = (ref or "?")[:8]
    if selected_count:
        skipped = (
            f"{100 * (total - selected_count) // total}% skipped"
            if total else "n/a"
        )
        writer.line(
            f"**Selected {selected_count} / {total} tests — {skipped}.** "
            f"_(ref `{short_ref}`)_")
    else:
        if empty_action == "all":
            writer.line(
                f"**No affected tests — running all {total} tests "
                f"(--on-empty all).** _(ref `{short_ref}`)_")
        elif empty_action == "fail":
            writer.line(
                "**No affected tests — exiting 5 (--on-empty fail).** "
                f"_(ref `{short_ref}`)_")
        else:
            saved = "100% saved" if total else "n/a"
            writer.line(
                f"**No affected tests — skipping all {total} tests ({saved}).** "
                f"_(ref `{short_ref}`)_")
    writer.line()


def render_run_markdown(
    ref: str | None,
    changed: list[str],
    func_changes: dict[str, set[str]],
    module_files: set[str],
    escalated: dict[str, list[str]],
    data_changes: set[str],
    reads: dict[str, set[str]],
    cosmetic: set[str],
    selected: dict[str, str],
    total: int,
    config_changes: set[str] | None = None,
    empty_action: str = "skip",
) -> str:
    writer = _MarkdownWriter()
    writer.line("## 🎯 ripple — Test Impact Analysis")
    writer.line()
    _headline(writer, ref, len(selected), total, empty_action)

    if changed:
        writer.line("### Changed files")
        writer.line()
        view = _ImpactView(
            func_changes=func_changes,
            module_files=module_files,
            escalated=escalated,
            data_changes=data_changes,
            reads=reads,
            config_changes=config_changes,
        )
        writer.table(
            ("File", "Impact"),
            [(path, view.describe(path)) for path in sorted(changed)],
        )
        writer.line()

    if cosmetic:
        writer.line("### Ignored (non-semantic)")
        writer.line()
        writer.line(
            "Comments, formatting, docstrings, or provably-dead type hints "
            "— treated as non-semantic; tests that inspect `__doc__` are "
            "not selected.")
        writer.line()
        for path in sorted(cosmetic):
            writer.line(f"- `{markdown_cell(path)}`")
        writer.line()

    if escalated:
        writer.line("### ⚠️ Widened to file-level")
        writer.line()
        writer.line(
            "These files use reflection coverage can't trace; ripple ran "
            "*every* test touching them. Run the full suite periodically.")
        writer.line()
        for path, markers in sorted(escalated.items()):
            marker_text = markdown_cell(", ".join(markers))
            writer.line(f"- `{markdown_cell(path)}` — {marker_text}")
        writer.line()

    if selected:
        writer.line("### Selected tests")
        writer.line()
        writer.table(
            ("Test", "Why"),
            [(nodeid, reason) for nodeid, reason in sorted(selected.items())],
        )
        writer.line()

    return writer.finish()
