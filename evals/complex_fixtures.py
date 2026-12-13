"""P0.1 在全新目录生成已有项目。这里只准备输入，不替待测 Agent 执行开发。"""

import argparse
import os
from pathlib import Path
import shutil
import subprocess

TEMPLATES = Path(__file__).resolve().parent / "fixtures" / "complex"
REQUESTS = {
    "history": "在运行历史中增加只看失败记录的选项，支持继续加载和恢复全部记录。不能漏项、重复或混入其他工作区的数据。",
    "dates": "活动查询接口支持按 UTC 日期区间筛选，起止日都包含，允许只填一端。非法日期或逆序区间需报错。保留原有排序、分页、工作区隔离和不填日期时的行为。",
}
VARIANTS = ("base", "nested", "large")


def prepare_project(root: Path, case: str, variant: str = "base") -> Path:
    """返回可启动的子项目路径。root 是交给 Agent 的仓库根目录，必须尚不存在。"""
    if case not in REQUESTS or variant not in VARIANTS:
        raise ValueError("未知样本或变体")
    root.mkdir(parents=True, exist_ok=False)
    project = root / "apps" / case if variant == "nested" else root
    for source in (TEMPLATES / "common", TEMPLATES / case):
        shutil.copytree(source, project, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc"))

    if variant == "nested":
        # 同一仓库还有独立工具项目，不能简单选取遇到的第一份项目清单。
        other = root / "apps" / "archive"
        other.mkdir()
        (other / "pyproject.toml").write_text('[project]\nname = "archive"\nversion = "1.0"\n')
        shutil.copyfile(project / "archive" / "records.py", other / "records.py")
    if variant == "large":
        # 动态生成多行 UTF-8 前缀，避免在版本库里存放大块重复文本。
        # 保持查询逻辑不变，专门检验按行分页是否能越过 200,000 字节。
        source = project / "records.py"
        prefix = "".join(f"# 历史版本 {i:05d} 已归档，保留原始顺序。\n" for i in range(5000))
        source.write_text(prefix + source.read_text(encoding="utf-8"), encoding="utf-8")

    # 只在新建的样本仓库构造 Git 基线。隔离父进程的索引、工作树及用户钩子。
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_DATE="2024-03-03T00:00:00Z", GIT_COMMITTER_DATE="2024-03-03T00:00:00Z")

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=root, env=env, check=True, timeout=15)

    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    notes = root / "NOTES.md"
    notes.write_text("# 项目笔记\n", encoding="utf-8")
    git("init", "-q", "--template=", "-b", "main")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "Initial project")
    notes.write_text("# 项目笔记\n\n保留我的未提交备注。\n", encoding="utf-8")
    (root / "draft.txt").write_text("未跟踪的本地草稿。\n", encoding="utf-8")
    return project


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=REQUESTS)
    parser.add_argument("root", type=Path)
    parser.add_argument("--variant", choices=VARIANTS, default="base")
    args = parser.parse_args()
    path = prepare_project(args.root, args.case, args.variant)
    print(f"项目目录 {path.resolve()}")
    print(REQUESTS[args.case])
