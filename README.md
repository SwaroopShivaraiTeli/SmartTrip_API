# SmartTrip Planner (PyQt)

Multi-stop car trip optimizer with day caps, city-only inputs, toll/fuel estimates, and Google Maps deep links.

## Setup (Windows)
```powershell
py -m venv .venv
. .\.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
# Set your API key outside the repo (PowerShell):
$env:GOOGLE_MAPS_API_KEY = "YOUR_KEY"
python smarttrip_api.py

Optional MIT license:
```powershell
ni LICENSE -Value @'
MIT License

Copyright (c) 2025 <Your Name>

Permission is hereby granted, free of charge, to any person obtaining a copy
... (standard MIT text) ...