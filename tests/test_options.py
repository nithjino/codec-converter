"""The switches that change while the app runs: app/ffmpeg/options.py."""
import ast
from pathlib import Path

from app import ffmpeg as ff


def test_values_that_change_while_running_are_never_copied():
    """from .options import GPU_DECODE keeps the value it had then. Read these through their file: options.GPU_DECODE."""
    trees = {p: ast.parse(p.read_text()) for p in Path(ff.__file__).parents[1].rglob("*.py")}
    names = {t.id for p, tree in trees.items() if p.stem == "options" for t in ast.walk(tree)
             if isinstance(t, ast.Name) and isinstance(t.ctx, ast.Store)}
    names |= {x for tree in trees.values() for n in ast.walk(tree) if isinstance(n, ast.Global) for x in n.names}
    assert {"GPU_DECODE", "job_ids"} <= names
    copied = [f"{p.name}: {a.name}" for p, tree in trees.items() for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
              for a in n.names if a.name in names]
    assert not copied
