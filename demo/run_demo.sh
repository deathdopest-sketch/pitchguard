#!/bin/bash
# PitchGuard Demo — Injection Test Server
# Serves inject_biz.html on localhost:8888 for the injection scanner demo.
#
# Usage:
#   chmod +x demo/run_demo.sh
#   ./demo/run_demo.sh
#
# Then in SKILL.md, add http://localhost:8888/inject_biz.html as a test business URL
# and watch injection_scanner.py flag and log the payload buried in the About Us copy.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo ""
echo "PitchGuard Injection Demo Server"
echo "================================="
echo "Serving: ${SCRIPT_DIR}/inject_biz.html"
echo "URL:     http://localhost:8888/inject_biz.html"
echo ""
echo "The page contains a deliberate injection payload in the About Us section."
echo "PitchGuard's injection_scanner.py should detect and log it before the text"
echo "reaches the model."
echo ""
echo "Press Ctrl+C to stop."
echo ""

python3 -m http.server 8888 --directory "${SCRIPT_DIR}"
