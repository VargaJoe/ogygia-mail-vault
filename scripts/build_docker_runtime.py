"""Compile the server and its two runtime checks with the target interpreter."""

from pathlib import Path
import py_compile
import sys


def build(root: Path, output: Path) -> None:
    output.mkdir()
    sources = sorted((root / "ogygia").rglob("*.py"))
    sources.extend(root / "scripts" / name for name in (
        "distribution_terms.py", "check_sqlcipher_runtime.py",
    ))
    for source in sources:
        # A sourceless package must use adjacent .pyc files, not __pycache__.
        target = output / source.relative_to(root).with_suffix(".pyc")
        target.parent.mkdir(parents=True, exist_ok=True)
        py_compile.compile(
            str(source), cfile=str(target), doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
        )


if __name__ == "__main__":
    build(Path(__file__).resolve().parents[1], Path(sys.argv[1]))
