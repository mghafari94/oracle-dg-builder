"""Entry point for PyInstaller and for `python run_dgbuilder.py`.

dgb/__main__.py uses a relative import and cannot be the PyInstaller entry script.
"""
import sys

from dgb.gui import main

if __name__ == "__main__":
    sys.exit(main())
