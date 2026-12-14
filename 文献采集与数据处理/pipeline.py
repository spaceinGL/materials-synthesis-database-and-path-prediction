"""文献采集与数据处理第三版，运行 python pipeline.py workbench 打开本地工作台。"""

import sys
from pathlib import Path

if __name__ == "__main__":
    if sys.version_info < (3, 11):
        sys.exit("请使用 Python 3.11 或以上版本。")
    program = Path(__file__).resolve().parent / ".program"
    required = ("cli.py", "workspaces.py", "workflow.py", "文献采集/collect.py", "文献采集/library.py",
                "字段提取/extract.py", "字段提取/processing.py", "字段提取/字段模板.toml",
                "数据清洗/clean.py", "数据清洗/report.py")
    if {"workbench", "review"}.intersection(sys.argv[1:]):
        required += ("workbench.py", "web/review.py", "web/review.html", "web/workbench.js")
    missing = [name for name in required if not (program / name).is_file()]
    if missing:
        sys.exit(f"缺少程序文件 {', '.join(missing)}。请从同版本恢复 .program 目录，保留 workspace 目录。")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(program))
    from cli import main

    main()
