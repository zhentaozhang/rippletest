import re
import subprocess

_HUNK_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_ESCAPE_BYTES = {
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
    "\\": b"\\",
    '"': b'"',
}


# git 对含引号/换行等特殊字符的路径会输出 C 风格转义;按字节还原后再用
# UTF-8 替换非法字节,避免后续路径匹配漏掉被 quote 的文件名。
def _decode_quoted_path(text: str) -> str:
    if len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return text
    body = text[1:-1]
    decoded = bytearray()
    index = 0
    size = len(body)
    while index < size:
        char = body[index]
        if char != "\\":
            decoded.extend(char.encode("utf-8"))
            index += 1
            continue
        if index + 1 >= size:
            decoded.extend(b"\\")
            break
        escaped = body[index + 1]
        octal = body[index + 1:index + 4]
        if len(octal) == 3 and all(c in "01234567" for c in octal):
            decoded.append(int(octal, 8))
            index += 4
            continue
        decoded.extend(_ESCAPE_BYTES.get(escaped, escaped.encode("utf-8")))
        index += 2
    return decoded.decode("utf-8", errors="replace")


def _path_after_marker(raw: str, marker: str) -> str:
    path = _decode_quoted_path(raw.rstrip("\t\r\n"))
    return path.removeprefix(marker)


def diff_git_header_path(raw_line: str) -> str | None:
    """Extract path from `diff --git a/<p> b/<p>` under --no-renames."""
    rest = raw_line[len("diff --git "):].rstrip("\r\n")
    if not rest:
        return None
    # 引号路径按配对右引号截取;未加引号时 `--no-renames` 保证左右两侧路径
    # 相同,通过长度/中点校验避免把含空格的路径误拆成 a/ 与 b/。
    if rest.startswith('"'):
        end = 1
        while end < len(rest):
            if rest[end] == "\\" and end + 1 < len(rest):
                end += 2
                continue
            if rest[end] == '"':
                first = _path_after_marker(rest[: end + 1], "a/")
                return first or None
            end += 1
        return None
    if rest.startswith("a/") and len(rest) % 2 == 1:
        mid = len(rest) // 2
        if rest[mid] == " ":
            left = rest[:mid]
            right = rest[mid + 1:]
            if (left.startswith("a/") and right.startswith("b/")
                    and left[2:] == right[2:]):
                return left[2:]
    return None


_path_from_diff_git_header = diff_git_header_path


class _UnifiedDiffParser:
    def __init__(self) -> None:
        self.old_side: dict[str, dict[str, set[int]]] = {}
        self.new_side: dict[str, set[int]] = {}
        self.current_old: str | None = None
        self.current_new: str | None = None
        self.in_header = True

    def _bucket(self, path: str) -> dict[str, set[int]]:
        if path not in self.old_side:
            self.old_side[path] = {"mod": set(), "ins": set()}
        return self.old_side[path]

    def feed(self, text: str) -> None:
        # 只有文件头阶段接受 ---/+++;hunk 正文里被删除的行也可能以 '--- ' 开头,
        # 用 in_header 状态避免误判为新文件头。
        for raw_line in text.splitlines():
            if raw_line.startswith("diff --git "):
                self.in_header = True
                self.current_old = None
                self.current_new = None
                header_path = _path_from_diff_git_header(raw_line)
                if header_path:
                    self._bucket(header_path)
                    self.new_side.setdefault(header_path, set())
                continue
            if self.in_header and raw_line.startswith("--- "):
                raw = raw_line[4:].rstrip("\t\r\n")
                self.current_old = (
                    None if raw == "/dev/null"
                    else _path_after_marker(raw, "a/")
                )
                continue
            if self.in_header and raw_line.startswith("+++ "):
                raw = raw_line[4:].rstrip("\t\r\n")
                self.current_new = (
                    self.current_old if raw == "/dev/null"
                    else _path_after_marker(raw, "b/")
                )
                if self.current_new is not None and raw != "/dev/null":
                    self.new_side.setdefault(self.current_new, set())
                self.in_header = False
                continue
            if not raw_line.startswith("@@"):
                continue
            match = _HUNK_RE.match(raw_line)
            if match is None:
                continue
            self.in_header = False
            old_start = int(match.group(1))
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            if self.current_new is not None:
                # diff 行号以 old side 为坐标;纯新增块(old_count == 0)
                # 记下插入点前后的旧行号,其余 hunk 记 old_start..old_start+count-1。
                if old_count == 0:
                    self._bucket(self.current_new)["ins"].update(
                        {line for line in (old_start, old_start + 1)
                         if line >= 1})
                else:
                    self._bucket(self.current_new)["mod"].update(
                        range(old_start, old_start + old_count))
                if new_count > 0:
                    self.new_side.setdefault(self.current_new, set()).update(
                        range(new_start, new_start + new_count))

    def old_result(self) -> dict[str, dict[str, set[int]]]:
        return dict(self.old_side)

    def new_result(self) -> dict[str, set[int]]:
        return dict(self.new_side)


def _parse_patch(stdout: str) -> tuple[
        dict[str, dict[str, set[int]]], dict[str, set[int]]]:
    parser = _UnifiedDiffParser()
    parser.feed(stdout)
    return parser.old_result(), parser.new_result()


def _changed_lines_dict(stdout: str) -> dict[str, dict[str, set[int]]]:
    old_side, _ = _parse_patch(stdout)
    return old_side


def new_side_lines_from_diff(stdout: str) -> dict[str, set[int]]:
    _, new_side = _parse_patch(stdout)
    return new_side


# 强制统一 a/ b/ 前缀、关闭重命名/外部 diff/textconv 与颜色,避免用户 git
# 配置改变输出格式;--relative 让路径相对 cwd,--unified=0 只输出变更行。
def _run_git_diff(cwd: str, extra_args: list[str]) -> subprocess.CompletedProcess:
    command = [
        "git",
        "-c", "core.quotepath=false",
        "-c", "diff.noprefix=false",
        "-c", "diff.mnemonicPrefix=false",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--no-renames",
        "--relative",
        *extra_args,
    ]
    return subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def diff_lines(
    ref: str = "HEAD",
    cwd: str = ".",
) -> tuple[dict[str, dict[str, set[int]]], dict[str, set[int]]]:
    try:
        patch = _run_git_diff(cwd, ["--unified=0", ref])
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"git diff failed: {exc}") from exc
    if patch.returncode != 0:
        raise RuntimeError(f"git diff failed: {patch.stderr.strip()}")
    return _parse_patch(patch.stdout)


def changed_lines(
    ref: str = "HEAD",
    cwd: str = ".",
) -> dict[str, dict[str, set[int]]]:
    old_side, _ = diff_lines(ref, cwd=cwd)
    return old_side


def changed_lines_new_side(
    ref: str = "HEAD",
    cwd: str = ".",
) -> dict[str, set[int]]:
    _, new_side = diff_lines(ref, cwd=cwd)
    return new_side
