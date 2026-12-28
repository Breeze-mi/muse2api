"""Find Chromium for isolated browser fixtures on Windows, Linux and macOS."""
import os
from pathlib import Path
import shutil


def find_chromium():
    candidates = [os.environ.get('MUSE2API_TEST_CHROMIUM'), os.environ.get('MUSE2API_CHROMIUM'),
                  'chromium', 'chromium-browser', 'google-chrome',
                  r'C:\Program Files\Google\Chrome\Application\chrome.exe',
                  r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
                  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome']
    for candidate in candidates:
        if candidate and (Path(candidate).is_file() or shutil.which(candidate)):
            return shutil.which(candidate) or str(Path(candidate).resolve())
    raise RuntimeError('Set MUSE2API_TEST_CHROMIUM to a Chromium executable')
