import os
import subprocess
import sys

import rippletest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(rippletest.__file__)))


# 使用固定提交身份并禁用 GPG 签名,避免宿主 git 配置影响测试仓库操作。
def git(root, *args):
    return subprocess.run(
        [
            "git", "-c", "user.email=t@t", "-c", "user.name=t",
            "-c", "commit.gpgSign=false", *args,
        ],
        cwd=root, check=True, capture_output=True, text=True,
    ).stdout.strip()


def write(root, files):
    for rel, text in files.items():
        path = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)


def commit(root, msg):
    git(root, "add", "-A")
    git(root, "commit", "-qm", msg)
    return git(root, "rev-parse", "HEAD")


def commit_files(root, files, msg="head"):
    write(root, files)
    git(root, "add", "-A")
    git(root, "commit", "-qm", msg)


# 创建包含初始文件并提交一次 base 的临时 git 仓库,返回仓库路径。
def init_repo(tmp_path, files, *, name="repo"):
    root = str(tmp_path / name)
    os.makedirs(root)
    write(root, files)
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return root


# 构造 CLI 子进程测试环境:清除 step summary 与 LLM key,禁用字节码,
# 将 ripple 源码目录和目标仓库置于 PYTHONPATH。
def env(root, extra=None):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env.pop("GITHUB_STEP_SUMMARY", None)
    env.pop("RIPPLE_LLM_API_KEY", None)
    env["PYTHONPATH"] = os.pathsep.join([REPO_ROOT, str(root)])
    if extra:
        env.update(extra)
    return env


# 在指定仓库目录以隔离环境运行 python -m rippletest,返回 CompletedProcess。
def run_cli(root, *args, env_extra=None):
    return subprocess.run(
        [sys.executable, "-m", "rippletest", *args],
        cwd=root, env=env(root, extra=env_extra), capture_output=True,
        text=True, encoding="utf-8", errors="replace", check=False,
    )
