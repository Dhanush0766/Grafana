import os

# Tests never ship telemetry anywhere.
os.environ.setdefault("TELEMETRY_EXPORT_DISABLED", "true")
