#!/usr/bin/env python3
"""Exit with an error unless both services answer. Used by the Docker image."""
import os
import urllib.request

hd_port = os.environ.get("HD_PORT") or os.environ.get("HYPERDECK_PORT") or "8008"
wp_port = os.environ.get("WP_PORT") or "8009"

for port in (hd_port, wp_port):
    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/auth/status", timeout=4).close()
