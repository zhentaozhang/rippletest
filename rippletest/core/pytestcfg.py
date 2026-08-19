import configparser
import json
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class _ConfigSpec:
    syntax: str
    section: str | None = None

    @property
    def tag(self) -> str:
        return self.syntax if self.section is None else (
            f"{self.syntax}:{self.section}")


# pytest 支持的配置文件及各自读取的 ini section;pyproject.toml 通过
# tool.pytest 子树整体归一化,其他配置文件改动不应视为 pytest 配置变化。
_SPECS = {
    "pytest.ini": _ConfigSpec("ini", "pytest"),
    ".pytest.ini": _ConfigSpec("ini", "pytest"),
    "tox.ini": _ConfigSpec("ini", "pytest"),
    "setup.cfg": _ConfigSpec("ini", "tool:pytest"),
    "pyproject.toml": _ConfigSpec("toml"),
}
CONFIG_FILES = {name: spec.tag for name, spec in _SPECS.items()}


def is_config_file(path: str) -> bool:
    return os.path.basename(path) in _SPECS


# 无法使用 tomllib/tomli 或 TOML 解析失败时返回原始文本,让任何内容变化
# 都保守视为 pytest 配置可能变化;缺少 tool.pytest 时返回 None。
def _load_toml_pytest(text: str):
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError:
            return text
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return text
    tool = document.get("tool")
    if not isinstance(tool, dict):
        return None
    value = tool.get("pytest")
    return None if value is None else json.dumps(
        value, sort_keys=True, ensure_ascii=False, default=str)


# ini 解析失败返回原文;缺少 pytest section 返回 None(视为无配置);
# 存在时返回排序后的 items,忽略顺序/空白/注释差异。
def _load_ini_section(text: str, section: str):
    reader = configparser.ConfigParser(interpolation=None)
    try:
        reader.read_string(text)
    except configparser.Error:
        return text
    if not reader.has_section(section):
        return None
    return tuple(sorted(reader.items(section)))


def _normalized_section(text: str | None, spec: _ConfigSpec):
    if text is None:
        return None
    if spec.syntax == "toml":
        return _load_toml_pytest(text)
    return _load_ini_section(text, spec.section or "")


# 只比较归一化后的 pytest 配置片段,不把 setup.cfg 其他 section 或
# pyproject.toml 其他表的改动算作配置变化。
def is_pytest_section_changed(path: str, old: str | None, new: str | None) -> bool:
    spec = _SPECS[os.path.basename(path)]
    return _normalized_section(old, spec) != _normalized_section(new, spec)
