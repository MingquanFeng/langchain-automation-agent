"""P3.2 任务级隔离工作区副本：基于实际工作树创建隔离副本并保留原目录与暂存区摘要。

主要职责：
1. 以授权范围内的实际工作树为起点创建副本，包含必要的未跟踪文件和未提交修改
   （不能只复制 Git 已提交版本）。
2. 继承原工作区的禁止访问与只读规则（WorkspaceRules）。
3. 排除密钥/凭证、真实业务数据库、构建/运行缓存及外部/任意符号链接。
4. 保留原目录文件 SHA-256 摘要与 Git 暂存区摘要，用于后续核对原工作树和暂存区未被改动。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
from typing import Any
import uuid

from .config import APP_HOME
from .sandbox import sandbox_backend, verify_reliable_sandbox_isolation
from .workspace import WorkspaceRules, load_workspace_rules, match_workspace_rule


# ============================================================
# 1. 安全排除规则（缓存、密钥、真实业务数据）
# ============================================================

# 始终排除的目录名（版本库元数据、依赖、缓存、构建产物）
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    ".cache",
    ".idea",
    ".vscode",
    "htmlcov",
})

# 明确允许复制的环境变量示例文件（非真实密钥）
ALLOWED_ENV_EXAMPLES: frozenset[str] = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
})

# 密钥与凭证文件名 / 后缀
SECRET_FILE_NAMES: frozenset[str] = frozenset({
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_dsa",
    "id_ecdsa",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "credentials.json",
    "secrets.json",
    "service-account.json",
})

SECRET_FILE_SUFFIXES: frozenset[str] = frozenset({
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".secret",
})

# 真实业务数据库与大体积数据转储后缀
BUSINESS_DATA_SUFFIXES: frozenset[str] = frozenset({
    ".sqlite",
    ".sqlite3",
    # SQLite 仍在运行时，旁文件也可能包含尚未写回主库的数据。
    ".sqlite3-wal",
    ".sqlite3-shm",
    ".sqlite3-journal",
    ".sqlite-journal",
    ".db-journal",
    ".sqlite-wal",
    ".sqlite-shm",
    ".db",
    ".db-wal",
    ".db-shm",
    ".dump",
    ".parquet",
})

# 始终忽略的杂项文件
EXCLUDED_FILE_NAMES: frozenset[str] = frozenset({
    ".DS_Store",
    "Thumbs.db",
})

EXCLUDED_CACHE_SUFFIXES: frozenset[str] = frozenset({
    ".pyc",
    ".pyo",
})

# P3.3 隔离副本内准备独立运行环境的固定目录名（便于后续差异核对与清理跳过）
ISOLATED_ENV_DIRNAME = ".axu-env"
# P7.2 沙箱内受控临时复现脚本目录（仅用于调试复现，不计入源码变更且不同步回原工作区）
REPRO_DIRNAME = ".axu-repro"

# 常见锁定依赖清单文件名，用于在副本中盘点可复用的锁定依赖
LOCKFILE_NAMES: frozenset[str] = frozenset({
    "uv.lock",
    "poetry.lock",
    "pipfile.lock",
    "requirements.txt",
    "requirements-dev.txt",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "cargo.lock",
    "go.sum",
})

# 独立测试配置中必须重定向到副本隔离目录的环境变量键名
_TEST_DB_ENV_KEYS: frozenset[str] = frozenset({
    "DATABASE_URL",
    "DB_URL",
    "SQLITE_URL",
})
_TEST_DB_FILE_ENV_KEYS: frozenset[str] = frozenset({
    "DB_PATH",
    "SQLITE_PATH",
    "RUNTIME_DB_PATH",
    "MEMORY_DB_PATH",
})
_TEST_DATA_DIR_ENV_KEYS: frozenset[str] = frozenset({
    "DATA_DIR",
    "AXU_DATA_DIR",
    "APP_HOME",
})


# ============================================================
# 2. 数据结构
# ============================================================

@dataclass
class IsolatedRuntimeEnv:
    """P3.3 隔离副本内的可运行测试环境（独立测试库、测试配置与可信只读工具链引用）。"""

    env_root: str
    test_data_dir: str
    test_db_path: str
    test_config_path: str
    test_tmp_dir: str
    trusted_python: str | None = None
    source_venv: str | None = None
    source_node_modules: str | None = None
    lockfiles: list[str] = field(default_factory=list)
    env_vars: dict[str, str] = field(default_factory=dict)
    sandbox_backend: str = "none"
    sandbox_ready: bool = False
    isolation_error: str = ""

    def summary(self) -> dict[str, Any]:
        """返回可序列化的隔离运行环境摘要，供数据库持久化与权限预览展示。"""
        return {
            "env_root": self.env_root,
            "test_data_dir": self.test_data_dir,
            "test_db_path": self.test_db_path,
            "test_config_path": self.test_config_path,
            "trusted_python": self.trusted_python,
            "source_venv": self.source_venv,
            "source_node_modules": self.source_node_modules,
            "lockfiles": list(self.lockfiles),
            "sandbox_backend": self.sandbox_backend,
            "sandbox_ready": self.sandbox_ready,
            "isolation_error": self.isolation_error,
        }


@dataclass
class IsolatedWorkspaceCopy:
    """一次开发计划授权对应的隔离工作区副本及其原目录基线摘要。"""

    copy_id: str
    task_id: str
    authorization_id: str
    source_workspace: str
    copy_root: str
    inherited_rules: WorkspaceRules = field(default_factory=WorkspaceRules)
    copied_files: dict[str, str] = field(default_factory=dict)
    excluded: dict[str, list[str]] = field(default_factory=lambda: {
        "blocked_rules": [],
        "secrets": [],
        "business_data": [],
        "caches": [],
        "symlinks": [],
    })
    git_baseline: dict[str, Any] = field(default_factory=dict)
    runtime_env: IsolatedRuntimeEnv | None = None
    created_at: float = field(default_factory=time.time)

    def baseline_summary(self) -> dict[str, Any]:
        """返回可序列化的原目录与暂存区基线摘要，供数据库持久化。"""
        summary: dict[str, Any] = {
            "copy_id": self.copy_id,
            "source_workspace": self.source_workspace,
            "copy_root": self.copy_root,
            "copied_file_count": len(self.copied_files),
            "file_digests": dict(self.copied_files),
            "inherited_rules": {
                "blocked_paths": list(self.inherited_rules.blocked_paths),
                "read_only_paths": list(self.inherited_rules.read_only_paths),
            },
            "excluded": {k: list(v) for k, v in self.excluded.items()},
            "git_baseline": dict(self.git_baseline),
            "created_at": self.created_at,
        }
        if self.runtime_env is not None:
            summary["runtime_env"] = self.runtime_env.summary()
        return summary


# ============================================================
# 3. 摘要与过滤辅助函数
# ============================================================

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65_536):
            h.update(chunk)
    return h.hexdigest()


def _classify_exclusion(
    rel_posix: str,
    name: str,
    *,
    is_dir: bool,
    target: Path,
    source_root: Path,
    rules: WorkspaceRules,
) -> str | None:
    """判断路径应否被排除；返回排除类别名，None 表示允许复制到副本。"""
    if match_workspace_rule(target, source_root, rules) == "blocked":
        return "blocked_rules"

    lower = name.lower()
    if is_dir:
        if name in EXCLUDED_DIR_NAMES or lower in EXCLUDED_DIR_NAMES:
            return "caches"
        return None

    if name in EXCLUDED_FILE_NAMES or any(lower.endswith(sfx) for sfx in EXCLUDED_CACHE_SUFFIXES):
        return "caches"

    if lower in ALLOWED_ENV_EXAMPLES:
        return None
    if (
        lower in SECRET_FILE_NAMES
        or lower.startswith(".env.")
        or any(lower.endswith(sfx) for sfx in SECRET_FILE_SUFFIXES)
        or lower.endswith(".env")
    ):
        return "secrets"

    if any(lower.endswith(sfx) for sfx in BUSINESS_DATA_SUFFIXES) or lower.endswith(".sql.gz"):
        return "business_data"

    return None


def capture_git_baseline(source_workspace: Path) -> dict[str, Any]:
    """只读采集原目录的 Git HEAD、暂存区摘要、未暂存修改与未跟踪文件列表。"""
    ws = source_workspace.expanduser().resolve()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def _run_git(*args: str) -> subprocess.CompletedProcess[bytes] | None:
        try:
            return subprocess.run(
                ["git", *args],
                cwd=ws,
                env=env,
                capture_output=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None

    probe = _run_git("rev-parse", "--is-inside-work-tree")
    if probe is None or probe.returncode != 0 or probe.stdout.strip() != b"true":
        return {
            "is_git_repo": False,
            "head": "",
            "staged_files": [],
            "staged_digest": "",
            "unstaged_files": [],
            "untracked_files": [],
        }

    head_proc = _run_git("rev-parse", "HEAD")
    head = head_proc.stdout.decode("utf-8", errors="replace").strip() if head_proc and head_proc.returncode == 0 else ""

    staged_diff = _run_git("diff", "--cached", "--binary")
    staged_bytes = staged_diff.stdout if staged_diff and staged_diff.returncode == 0 else b""
    staged_digest = hashlib.sha256(staged_bytes).hexdigest()

    status_proc = _run_git("status", "--porcelain=v1", "-z")
    staged_files: list[str] = []
    unstaged_files: list[str] = []
    untracked_files: list[str] = []
    if status_proc and status_proc.returncode == 0:
        entries = status_proc.stdout.split(b"\x00")
        idx = 0
        while idx < len(entries):
            raw = entries[idx]
            idx += 1
            if len(raw) < 4:
                continue
            code = raw[:2].decode("ascii", errors="replace")
            rel = raw[3:].decode("utf-8", errors="replace")
            if code[0] in {"R", "C"} and idx < len(entries):
                # rename/copy 后面跟一条旧路径，跳过它
                idx += 1
            if code == "??":
                untracked_files.append(rel)
            else:
                if code[0] != " ":
                    staged_files.append(rel)
                if code[1] != " ":
                    unstaged_files.append(rel)

    return {
        "is_git_repo": True,
        "head": head,
        "staged_files": sorted(set(staged_files)),
        "staged_digest": staged_digest,
        "unstaged_files": sorted(set(unstaged_files)),
        "untracked_files": sorted(set(untracked_files)),
    }


# ============================================================
# 4. 创建、核对与清理隔离副本
# ============================================================

def _default_copy_base_dir(source_workspace: Path | None = None) -> Path:
    """确定任务隔离副本的根目录：显式环境变量优先，AXU 桌面测试目录默认落在 ~/Documents/AXU/workcopies。"""
    override = os.environ.get("AXU_WORKCOPIES_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    # 桌面开发任务的工作目录位于 ~/Documents/AXU/<项目> 时，将新副本统一放在 ~/Documents/AXU/workcopies，
    # 避免散落到应用支持目录，同时不影响已存在的历史副本路径（由数据库中的 copy_root 绝对路径继续关联）。
    if source_workspace is not None:
        try:
            source_resolved = source_workspace.expanduser().resolve()
            axu_root = (Path.home() / "Documents" / "AXU").resolve()
            if source_resolved != axu_root and source_resolved.is_relative_to(axu_root):
                return axu_root / "workcopies"
        except OSError:
            pass
    if APP_HOME is not None:
        return APP_HOME / "workcopies"
    return Path(tempfile.gettempdir()) / "axu-workcopies"


def _build_isolated_test_config(
    copy_root: Path,
    *,
    test_db_path: Path,
    test_data_dir: Path,
) -> str:
    """基于副本内的示例配置生成独立测试配置，绝不读取原目录真实 .env 密钥。"""
    overrides = {
        "AXU_ISOLATED_ENV": "1",
        "AXU_TEST_DB_PATH": str(test_db_path),
        "AXU_TEST_DATA_DIR": str(test_data_dir),
        "DATABASE_URL": f"sqlite:///{test_db_path}",
    }
    output_lines: list[str] = [
        "# 由阿序 P3.3 自动生成的隔离测试配置（与原目录真实配置与数据库完全隔离）",
    ]
    seen_keys: set[str] = set()

    template: Path | None = None
    for name in (".env.example", ".env.sample", ".env.template"):
        candidate = copy_root / name
        if candidate.is_file() and not candidate.is_symlink():
            template = candidate
            break

    if template is not None:
        try:
            raw_lines = template.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            raw_lines = []
        for line in raw_lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, val = stripped.partition("=")
            key_clean = key.strip()
            if not key_clean:
                continue
            key_upper = key_clean.upper()
            if key_upper in _TEST_DB_ENV_KEYS:
                output_lines.append(f"{key_clean}=sqlite:///{test_db_path}")
            elif key_upper in _TEST_DB_FILE_ENV_KEYS:
                output_lines.append(f"{key_clean}={test_db_path}")
            elif key_upper in _TEST_DATA_DIR_ENV_KEYS:
                output_lines.append(f"{key_clean}={test_data_dir}")
            else:
                output_lines.append(f"{key_clean}={val.strip()}")
            seen_keys.add(key_upper)

    for key, value in overrides.items():
        if key not in seen_keys:
            output_lines.append(f"{key}={value}")
    return "\n".join(output_lines) + "\n"


def prepare_isolated_runtime_env(copy: IsolatedWorkspaceCopy) -> IsolatedRuntimeEnv:
    """P3.3：在隔离副本内准备独立测试库与测试配置，并绑定可复用的只读可信工具链与锁定依赖。"""
    source_root = Path(copy.source_workspace).expanduser().resolve()
    copy_root = Path(copy.copy_root).expanduser().resolve()

    backend = sandbox_backend()
    sandbox_ready, isolation_error = verify_reliable_sandbox_isolation(source_root, copy_root)

    env_root = copy_root / ISOLATED_ENV_DIRNAME
    test_data_dir = env_root / "data"
    test_tmp_dir = env_root / "tmp"
    test_data_dir.mkdir(parents=True, exist_ok=True)
    test_tmp_dir.mkdir(parents=True, exist_ok=True)

    # 初始化独立的空 SQLite 测试数据库，完全隔离于原目录的真实业务数据库。
    test_db_path = test_data_dir / "test.sqlite3"
    conn = sqlite3.connect(test_db_path)
    conn.close()

    # 生成独立测试配置文件（仅参考副本内的 .env.example 等模板，不接触原目录真实 .env）。
    test_config_path = env_root / "test.env"
    test_config_path.write_text(
        _build_isolated_test_config(copy_root, test_db_path=test_db_path, test_data_dir=test_data_dir),
        encoding="utf-8",
    )

    # 盘点副本中随工作树复制过来的锁定依赖清单。
    lockfiles = sorted(
        rel for rel in copy.copied_files
        if Path(rel).name.lower() in LOCKFILE_NAMES
        or (Path(rel).name.lower().startswith("requirements") and Path(rel).name.lower().endswith(".txt"))
    )

    # 校验并复用原目录的可信 Python .venv（只读引用，OS 沙箱禁止脚本向原目录写入）。
    from .tools.commands import _project_venv_python

    trusted_python: str | None = None
    source_venv: str | None = None
    venv_dir = source_root / ".venv"
    if venv_dir.is_dir() and not venv_dir.is_symlink():
        py_name = "python" if os.name == "nt" else "python3"
        candidate_py = _project_venv_python(source_root, py_name)
        if candidate_py is None and os.name != "nt":
            candidate_py = _project_venv_python(source_root, "python")
        if candidate_py is not None:
            trusted_python = str(candidate_py)
            source_venv = str(venv_dir.resolve())

    # 校验并复用原目录的 node_modules（只读引用，非符号链接）。
    source_node_modules: str | None = None
    nm_dir = source_root / "node_modules"
    if nm_dir.is_dir() and not nm_dir.is_symlink():
        source_node_modules = str(nm_dir.resolve())

    env_vars: dict[str, str] = {
        "AXU_ISOLATED_ENV": "1",
        "AXU_TEST_DB_PATH": str(test_db_path),
        "AXU_TEST_DATA_DIR": str(test_data_dir),
        "AXU_TEST_CONFIG_PATH": str(test_config_path),
        "DATABASE_URL": f"sqlite:///{test_db_path}",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if source_node_modules is not None:
        env_vars["NODE_PATH"] = source_node_modules

    runtime_env = IsolatedRuntimeEnv(
        env_root=str(env_root),
        test_data_dir=str(test_data_dir),
        test_db_path=str(test_db_path),
        test_config_path=str(test_config_path),
        test_tmp_dir=str(test_tmp_dir),
        trusted_python=trusted_python,
        source_venv=source_venv,
        source_node_modules=source_node_modules,
        lockfiles=lockfiles,
        env_vars=env_vars,
        sandbox_backend=backend,
        sandbox_ready=sandbox_ready,
        isolation_error=isolation_error,
    )
    copy.runtime_env = runtime_env
    return runtime_env


def create_isolated_workspace_copy(
    source_workspace: str | Path,
    *,
    task_id: str,
    authorization_id: str,
    rules: WorkspaceRules | None = None,
    copy_base_dir: str | Path | None = None,
    prepare_env: bool = True,
) -> IsolatedWorkspaceCopy:
    """以实际工作树为起点创建隔离副本，继承规则、排除敏感/缓存/符号链接并保留基线摘要。"""
    source_root = Path(source_workspace).expanduser().resolve(strict=True)
    if not source_root.is_dir():
        raise ValueError("原工作目录不存在或不是文件夹。")

    inherited_rules = rules if rules is not None else load_workspace_rules(source_root)
    base_dir = Path(copy_base_dir).expanduser().resolve() if copy_base_dir else _default_copy_base_dir(source_root).resolve()
    if base_dir.is_relative_to(source_root):
        raise ValueError("隔离副本根目录不得位于原工作目录内部。")
    base_dir.mkdir(parents=True, exist_ok=True)

    copy_id = f"copy-{uuid.uuid4().hex[:8]}"
    copy_root = (base_dir / f"{task_id}-{copy_id}").resolve()
    copy_root.mkdir(parents=True, exist_ok=False)

    copied_files: dict[str, str] = {}
    excluded: dict[str, list[str]] = {
        "blocked_rules": [],
        "secrets": [],
        "business_data": [],
        "caches": [],
        "symlinks": [],
    }

    try:
        for dirpath, dirnames, filenames in os.walk(source_root, topdown=True, followlinks=False):
            current_dir = Path(dirpath)
            rel_dir = current_dir.relative_to(source_root)

            # 过滤子目录（原地修改 dirnames 阻止进入被排除目录或符号链接目录）
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                child = current_dir / dname
                rel_posix = (rel_dir / dname).as_posix() if rel_dir != Path(".") else dname
                if child.is_symlink():
                    excluded["symlinks"].append(rel_posix)
                    continue
                reason = _classify_exclusion(
                    rel_posix, dname, is_dir=True, target=child, source_root=source_root, rules=inherited_rules,
                )
                if reason is not None:
                    excluded[reason].append(rel_posix)
                    continue
                kept_dirs.append(dname)
                (copy_root / rel_posix).mkdir(parents=True, exist_ok=True)
            dirnames[:] = kept_dirs

            # 复制常规文件，跳过符号链接及被排除项
            for fname in sorted(filenames):
                child = current_dir / fname
                rel_posix = (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname
                if child.is_symlink():
                    excluded["symlinks"].append(rel_posix)
                    continue
                if not child.is_file():
                    continue
                reason = _classify_exclusion(
                    rel_posix, fname, is_dir=False, target=child, source_root=source_root, rules=inherited_rules,
                )
                if reason is not None:
                    excluded[reason].append(rel_posix)
                    continue
                dest = copy_root / rel_posix
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(child, dest)
                copied_files[rel_posix] = _sha256_file(child)
    except Exception:
        shutil.rmtree(copy_root, ignore_errors=True)
        raise

    git_baseline = capture_git_baseline(source_root)
    copy = IsolatedWorkspaceCopy(
        copy_id=copy_id,
        task_id=task_id,
        authorization_id=authorization_id,
        source_workspace=str(source_root),
        copy_root=str(copy_root),
        inherited_rules=inherited_rules,
        copied_files=copied_files,
        excluded=excluded,
        git_baseline=git_baseline,
    )
    if prepare_env:
        prepare_isolated_runtime_env(copy)
    return copy


def verify_source_workspace_unchanged(copy: IsolatedWorkspaceCopy) -> tuple[bool, list[str]]:
    """核对原目录已复制文件摘要与 Git 暂存区摘要是否仍与创建副本时完全一致。"""
    source_root = Path(copy.source_workspace)
    diffs: list[str] = []
    for rel_posix, expected_digest in copy.copied_files.items():
        target = source_root / rel_posix
        if not target.is_file() or target.is_symlink():
            diffs.append(f"原文件缺失或变为链接：{rel_posix}")
            continue
        if _sha256_file(target) != expected_digest:
            diffs.append(f"原文件内容已变更：{rel_posix}")

    if copy.git_baseline.get("is_git_repo"):
        current_git = capture_git_baseline(source_root)
        if current_git.get("head") != copy.git_baseline.get("head"):
            diffs.append("原仓库 HEAD 提交已变更")
        if current_git.get("staged_digest") != copy.git_baseline.get("staged_digest"):
            diffs.append("原仓库暂存区内容已变更")
    return not diffs, diffs


def cleanup_isolated_workspace_copy(copy: IsolatedWorkspaceCopy | str | Path | None) -> bool:
    """安全删除隔离副本目录。"""
    if copy is None:
        return False
    target = Path(copy.copy_root) if isinstance(copy, IsolatedWorkspaceCopy) else Path(copy)
    if not target.exists():
        return False
    shutil.rmtree(target, ignore_errors=True)
    return not target.exists()
