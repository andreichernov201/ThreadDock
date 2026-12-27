"""Run unittest with periodic stack dumps, without changing its timeout."""

import faulthandler
import unittest


def main() -> None:
    faulthandler.dump_traceback_later(300, repeat=True)
    try:
        unittest.main(module=None)
    finally:
        faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":
    main()
