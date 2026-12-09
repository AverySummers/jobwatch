#!/bin/bash
# Runs one job watch cycle inside the repo. History lives in state.json.
set -e
cd "$(dirname "$0")"
mkdir -p out
cp state.json out/state.json
cp gmail_state.json out/gmail_state.json
python3 -c "import requests, yaml" 2>/dev/null || pip install -q --break-system-packages requests pyyaml
python3 jobwatch.py import-state --out out
python3 jobwatch.py run --config config.yaml --out out
python3 jobwatch.py export-state --out out
cp out/state.json state.json
cp out/digest.html digest.html
cp out/latest.json latest.json
