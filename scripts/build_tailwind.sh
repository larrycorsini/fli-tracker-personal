#!/bin/bash
# Rebuild public/tailwind.css after changing Tailwind classes.
# Requires tailwindcss standalone CLI v3.4.17 on PATH.
set -euo pipefail
cd "$(dirname "$0")/.."
printf '@tailwind base;\n@tailwind components;\n@tailwind utilities;\n' > /tmp/tailwind-input.css
tailwindcss -i /tmp/tailwind-input.css -o public/tailwind.css \
  --content 'public/*.html' --content 'generate_flight_report.py' --minify
