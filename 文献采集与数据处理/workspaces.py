"""为统一入口选择各阶段共用的数据目录。"""

import re
from pathlib import Path
from tempfile import NamedTemporaryFile

DEFAULT_WORKSPACE = "default"
WORKSPACE_DIR = ".workspaces"


def workspace_path(project, name):
    if name == DEFAULT_WORKSPACE:
        return project
    if (not re.fullmatch(r"[^\W_][\w-]{0,63}", name)
            or name.casefold() == DEFAULT_WORKSPACE):
        raise ValueError("工作区名称须以字母或数字开头，可含中文、数字、下划线和连字符，最多 64 字符")
    base = project / WORKSPACE_DIR
    path = base / name
    if base.is_symlink() or path.is_symlink():
        raise ValueError(f"工作区目录不能是符号链接（{name}）")
    return path


def current_workspace(project):
    try:
        return (project / WORKSPACE_DIR / ".active").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return DEFAULT_WORKSPACE


def open_workspace(project, name):
    path = workspace_path(project, name)
    if not path.is_dir():
        raise ValueError(f"工作区 {name} 不存在，请用 workspace new {name} 创建")
    return path


def select_workspace(project, name):
    base = project / WORKSPACE_DIR
    if base.is_symlink():
        raise ValueError("工作区目录不能是符号链接")
    base.mkdir(exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=base, prefix=".active-",
                            delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(name + "\n")
            stream.close()
            temporary.replace(base / ".active")
        finally:
            temporary.unlink(missing_ok=True)


def manage_workspaces(project, action, name=None):
    if action == "list":
        active = current_workspace(project)
        base = project / WORKSPACE_DIR
        active_path = open_workspace(project, active)
        entries = [(DEFAULT_WORKSPACE, project)]
        if base.is_dir():
            entries.extend((path.name, path) for path in sorted(base.iterdir())
                           if not path.name.startswith(".") and path.is_dir() and not path.is_symlink())
        for entry, path in entries:
            print(f"{'*' if path.samefile(active_path) else ' '} {entry}\t{path}")
        return
    if action == "new":
        if name == DEFAULT_WORKSPACE:
            raise ValueError("default 是原有文献库，创建空工作区请使用新名称")
        path = workspace_path(project, name)
        try:
            path.mkdir(parents=True)
        except FileExistsError as error:
            raise ValueError(f"工作区 {name} 已存在，可用 workspace use {name} 继续") from error
    else:
        path = open_workspace(project, name)
    select_workspace(project, name)
    print(f"当前工作区 {name}（{path}）")
