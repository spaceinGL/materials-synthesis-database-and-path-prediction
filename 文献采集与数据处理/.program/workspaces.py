"""工作区目录、旧版迁移与当前选择。网页和命令行共用这些操作。"""

import re
import shutil
import sqlite3
import unicodedata
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory, mkdtemp

from workflow import DATABASE, connect, stable_id

DEFAULT_WORKSPACE = "default"
WORKSPACE_DIR = "workspace"


def validate(name):
    if (not isinstance(name, str) or not re.fullmatch(r"[^\W_][\w-]{0,63}", name)
            or re.fullmatch(r"con|prn|aux|nul|com[1-9]|lpt[1-9]", name, re.I)):
        raise ValueError("请用中英文字母或数字开头，可含下划线和连字符，最多 64 字符，避免系统保留名")
    return name


def check_path(path):
    if path.is_symlink():
        raise ValueError(f"工作区不能使用符号链接（{path.name}）")
    return path


def workspace_path(project, name):
    base = check_path(project / WORKSPACE_DIR)
    return check_path(base / validate(name))


@contextmanager
def access(project, *, exclusive=False):
    """SQLite 文件锁跨进程协调目录变更。读写数据期间不允许移动工作区。"""
    base = check_path(project / WORKSPACE_DIR)
    base.mkdir(exist_ok=True)
    with closing(sqlite3.connect(check_path(base / ".lock"), timeout=0.3)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN")
            lock.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.OperationalError as error:
            raise ValueError("工作区正在使用，请稍后再试") from error
        yield


def names(project):
    base = check_path(project / WORKSPACE_DIR)
    entries = []
    for path in base.iterdir():
        if path.name.startswith(".") or path.is_symlink() or not path.is_dir():
            continue
        # 普通目录（例如用户存放导出副本的文件夹）不会被当成工作区。
        if (path / DATABASE.parent).is_dir() and not (path / DATABASE.parent).is_symlink():
            entries.append(validate(unicodedata.normalize("NFC", path.name)))
    return sorted(entries, key=lambda n: (n != DEFAULT_WORKSPACE, n.casefold()))


def current_workspace(project):
    active = check_path(check_path(project / WORKSPACE_DIR) / ".active")
    if not active.exists():
        return DEFAULT_WORKSPACE
    return validate(active.read_text(encoding="utf-8").strip())


def select_workspace(project, name):
    base = check_path(project / WORKSPACE_DIR)
    active = check_path(base / ".active")
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=base, prefix=".active-",
                            delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(validate(name) + "\n")
            stream.close()
            temporary.replace(active)
        finally:
            temporary.unlink(missing_ok=True)


def open_workspace(project, name):
    root = workspace_path(project, name)
    if not root.is_dir():
        raise ValueError(f"工作区 {name} 不存在，请从工作区列表选择或新建")
    for child in (".state", DATABASE, "文献采集", "文献采集/pdfs", "数据清洗"):
        check_path(root / child)
    if not (root / DATABASE).is_file():
        raise ValueError(f"工作区 {name} 缺少数据库，请从备份恢复，已停止写入")
    if name not in names(project):
        raise ValueError("请按列表中的大小写选择工作区")
    return root


def init_database(root):
    state = check_path(root / DATABASE.parent)
    state.mkdir(exist_ok=True)
    with connect(check_path(root / DATABASE), create=True):
        pass


# 只处理各阶段约定的文件。旧版题录若留在原处，启动空库时会被再次导入。
STAGE_FILES = {
    "文献采集": {"assets.jsonl", "candidates.jsonl", "query_log.jsonl", "manifest.jsonl"},
    "字段提取": {"pages.jsonl", "page_hints.jsonl", "parse_errors.jsonl", "extracted.jsonl",
                 "blocks.auto.jsonl", "blocks.review.jsonl", "blocks.auto.evidence.jsonl"},
    "数据清洗": {"清洗结果.csv", "待复核.csv", "cleaned_candidates.jsonl", "review_queue.jsonl"},
}


def reset_snapshot(root):
    """仅从固定目录收集待移除文件，不接受请求或题录中提供的路径。"""
    files = []
    for folder, filenames in STAGE_FILES.items():
        directory = check_path(root / folder)
        if directory.exists():
            files.extend(path for path in directory.iterdir() if path.name.removesuffix(".part") in filenames)
    for folder in ("pdfs", "search_raw"):
        directory = check_path(root / "文献采集" / folder)
        if not directory.exists():
            continue
        # 显式列目录，让读权限错误中止还原，避免漏掉磁盘文件却清空了数据库。
        for path in directory.iterdir():
            if folder == "pdfs" and path.suffix.lower() in {".pdf", ".part"}:
                files.append(path)
            if folder == "search_raw" and re.fullmatch(r"query-\d+-page-\d+\.jsonl(?:\.part)?", path.name):
                files.append(path)
    metadata = []
    for path in [root / DATABASE, *sorted(files)]:
        if not check_path(path).is_file():
            raise ValueError(f"工作区文件异常，请先检查 {path.name}")
        info = path.stat()
        metadata.append((path.relative_to(root).as_posix(), info.st_ino, info.st_size, info.st_mtime_ns))
    return files, stable_id(root.name, metadata)


def reset_workspace(root, confirmation, revision):
    """调用者持有独占锁。先暂存输出，最后原子替换数据库，替换失败则放回原文件。"""
    if confirmation != root.name:
        raise ValueError("请输入完整的当前工作区名称")
    files, current = reset_snapshot(root)
    if revision != current:
        raise ValueError("工作区内容已变化，请取消后重新点击「还原」核对数据")
    database = root / DATABASE
    if any(database.parent.glob(database.name + "-*")):
        raise ValueError("数据库仍有临时文件，请关闭其他程序并检查数据库后再试")

    staged = Path(mkdtemp(dir=root.parent, prefix=".reset-"))
    moved = []
    try:
        init_database(staged)
        for source in files:
            dest = staged / source.relative_to(root)
            dest.parent.mkdir(parents=True, exist_ok=True)
            source.rename(dest)
            moved.append((source, dest))
        (staged / DATABASE).replace(database)
    except BaseException:
        # 若回滚也因磁盘错误中断，保留暂存目录供恢复。
        for source, dest in reversed(moved):
            dest.rename(source)
        shutil.rmtree(staged)
        raise

    for folder in ("文献采集/pdfs", "文献采集/search_raw", *STAGE_FILES):
        with suppress(OSError):
            (root / folder).rmdir()  # 仅移除空目录，保留使用者另存的文件。
    try:
        shutil.rmtree(staged)
    except OSError:
        return f"工作区已还原，部分旧文件未能删除，请检查 {staged}"


def migrate_layout(project):
    """先核对全部目标，再按原相对路径移动。重名时保留两边，禁止覆盖。"""
    base = project / WORKSPACE_DIR
    legacy = check_path(project / ".workspaces")
    default = workspace_path(project, DEFAULT_WORKSPACE)
    moves = []
    old_names = []
    if legacy.exists():
        for old in legacy.iterdir():
            check_path(old)
            if old.name == ".active":
                moves.append((old, base / ".active"))
            elif old.is_dir() and not old.name.startswith("."):
                name = validate(unicodedata.normalize("NFC", old.name))
                old_names.append(name)
                moves.append((old, workspace_path(project, name)))

    for folder, items in (("文献采集", ("pdfs", "search_raw")), ("字段提取", ()),
                          ("数据清洗", ("清洗结果.csv", "待复核.csv"))):
        source = check_path(project / folder)
        for entry in [*(source / item for item in items), *source.glob("*.jsonl")]:
            if check_path(entry).exists():
                moves.append((entry, default / folder / entry.name))

    old_db = check_path(project / "workflow.sqlite")
    if old_db.exists():
        moves.append((old_db, default / DATABASE))
    has_default = any(default in dst.parents for _, dst in moves)
    if has_default and (default.exists() or DEFAULT_WORKSPACE in old_names):
        raise ValueError("旧版和新版均有 default 数据，请分别备份两边，不能自动合并")
    for source, dest in moves:
        if check_path(dest).exists():
            raise ValueError(f"迁移目标已存在，未覆盖 {dest}")
        if source.is_dir() and source.parent == legacy:
            check_path(source / DATABASE.parent)
            check_path(source / DATABASE)
            check_path(source / "workflow.sqlite")
            if (source / DATABASE).exists() and (source / "workflow.sqlite").exists():
                raise ValueError(f"{source.name} 存在两份数据库，已停止迁移")
    for directory in [project, *(legacy / name for name in old_names)]:
        if any(directory.glob("workflow.sqlite-*")):
            raise ValueError(f"请先关闭旧版程序并检查数据库临时文件（{directory}）")

    moved = []
    created = []
    try:
        for source, dest in moves:
            missing = []
            parent = dest.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for folder in reversed(missing):
                folder.mkdir()
                created.append(folder)
            source.rename(dest)
            moved.append((source, dest))
        for name in old_names:
            root = workspace_path(project, name)
            source = check_path(root / "workflow.sqlite")
            if source.exists():
                state = root / DATABASE.parent
                if not state.exists():
                    state.mkdir()
                    created.append(state)
                source.rename(root / DATABASE)
                moved.append((source, root / DATABASE))
    except BaseException:
        for source, dest in reversed(moved):
            dest.rename(source)
        for folder in reversed(created):
            if folder.exists() and not any(folder.iterdir()):
                folder.rmdir()
        raise
    if legacy.is_dir() and not any(legacy.iterdir()):
        legacy.rmdir()
    return old_names, has_default


def prepare(project):
    base = check_path(project / WORKSPACE_DIR)
    if ((base / ".active").is_file() and not (project / ".workspaces").exists()
            and not (project / "workflow.sqlite").exists()):
        return
    with access(project, exclusive=True):
        old_names, had_default = migrate_layout(project)
        for name in old_names + ([DEFAULT_WORKSPACE] if had_default else []):
            root = workspace_path(project, name)
            if not (root / DATABASE).exists():
                init_database(root)
        entries = names(project)
        if not entries or (old_names and DEFAULT_WORKSPACE not in entries):
            default = workspace_path(project, DEFAULT_WORKSPACE)
            if default.exists():
                raise ValueError("default 目录缺少工作区数据，请先检查备份")
            create_empty(default)
        if not (base / ".active").exists():
            available = names(project)
            select_workspace(project, available[0])


def create_empty(root, *, activate=False):
    """只在空库完整创建后才公布名称。选择失败时撤回本次新建。"""
    with TemporaryDirectory(dir=root.parent, prefix=".new-") as temporary:
        staged = Path(temporary) / "data"
        staged.mkdir()
        init_database(staged)
        staged.rename(root)
        if activate:
            try:
                select_workspace(root.parent.parent, root.name)
            except BaseException:
                root.rename(staged)
                raise


def manage_workspaces(project, action, name=None, new_name=None):
    """调用者持有目录独占锁。重命名非当前工作区时保留原选择。"""
    active = current_workspace(project)
    entries = names(project)
    if action == "list":
        for entry in entries:
            print(f"{'*' if entry == active else ' '} {entry}\t{workspace_path(project, entry)}")
        return
    if action not in {"new", "use", "rename"}:
        raise ValueError("未知的工作区操作")
    if action == "use":
        root = open_workspace(project, name)
        select_workspace(project, name)
        return root
    destination = new_name if action == "rename" else name
    root = workspace_path(project, destination)
    if root.exists() or any(n.casefold() == destination.casefold() for n in entries):
        raise ValueError(f"工作区 {destination} 已存在，请换一个名称")
    if action == "new":
        create_empty(root, activate=True)
    else:
        original = open_workspace(project, name)
        original.rename(root)
        if name == active:
            try:
                select_workspace(project, new_name)
            except BaseException:
                root.rename(original)
                raise
    return root
