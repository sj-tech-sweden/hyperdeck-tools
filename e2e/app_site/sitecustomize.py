"""Python loads this file in the app's processes, because conftest.py puts this folder on PYTHONPATH.

HyperDecks always serve their files on port 21, which needs administrator rights to listen on. The
simulated decks use another port, so this makes that one the default. Nothing else in the app changes.
"""
import ftplib
import os

ftplib.FTP.port = int(os.environ["E2E_FTP_PORT"])
