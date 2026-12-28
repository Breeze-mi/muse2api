#!/usr/bin/env python3
"""Generate the maintainer badge without downloading avatars."""
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "web" / "contributors.svg"

def build_svg():
    return '\n'.join([
        '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="56" viewBox="0 0 240 56" role="img" aria-label="Breeze-mi">',
        '<a href="https://github.com/Breeze-mi" target="_blank">',
        '<rect width="240" height="56" rx="12" fill="#11192b"/>',
        '<text x="120" y="34" text-anchor="middle" font-family="system-ui,sans-serif" font-size="20" fill="#edf1f9">Breeze-mi</text>',
        '</a></svg>', '',
    ])

if __name__ == "__main__":
    OUTPUT.write_text(build_svg(), encoding="utf-8")
    print("Generated maintainer badge: Breeze-mi")
