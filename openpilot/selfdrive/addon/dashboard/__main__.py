"""Run the dashboard with python3 -m openpilot.selfdrive.addon.dashboard."""
from openpilot.selfdrive.addon.dashboard.dashboard import main

if __name__ in {"__main__", "__mp_main__"}:
  main()
