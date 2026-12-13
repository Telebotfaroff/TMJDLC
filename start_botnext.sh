#!/usr/bin/env bash
set -euo pipefail

# Ensure the Playwright Chromium binary exists in the Botnext runtime.
python -m playwright install chromium

exec python -m tmjdlc.bot
