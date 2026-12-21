#!/bin/bash
# Double-click to start Token Tracker and open it in your browser.
cd "$(dirname "$0")"
(sleep 2; open "http://localhost:8765") &
python3 tracker.py
