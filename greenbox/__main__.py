"""python -m greenbox: the window without arguments, the command line with them."""
import sys


def main() -> int:
    if len(sys.argv) > 1:
        from .cli import main as run
        return run(sys.argv[1:])
    try:
        from .gui import main as run
    except ImportError as exc:
        print(f"greenbox: the window needs PySide6 ({exc}).\n"
              "The command line works without it: greenbox --help", file=sys.stderr)
        return 1
    return run()


if __name__ == "__main__":
    sys.exit(main())
