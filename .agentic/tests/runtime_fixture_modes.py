"""Explicit modes for hand-built AWF-299 comparison fixtures."""
import os
from pathlib import Path
def set_runtime_fixture_modes(root, *, executables=()):
    """Set regular fixture modes without following optional directory aliases."""
    root = Path(root)
    for directory, directories, files in os.walk(root, followlinks=False):
        directory = Path(directory)
        directories[:] = [name for name in directories if not (directory / name).is_symlink()]
        directory.chmod(0o755)
        for name in files:
            path = directory / name
            if not path.is_symlink():
                path.chmod(0o755 if path.relative_to(root).as_posix() in executables else 0o644)
