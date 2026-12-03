"""Create a standalone offline report from a workspace or an explicit JSON progress file."""

import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reporting import main, write_report
from storage import exclusive, work_dir


def build_report(progress_file=None, output_path=None):
    source = Path(progress_file) if progress_file else None
    root = work_dir(source.parent if source else None)
    with exclusive(root, "report"):
        return str(write_report(root, progress=source, output=output_path))


if __name__ == "__main__":
    main()
