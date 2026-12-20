# Tests run with pythonpath=["src"] (pyproject.toml); no shared fixtures yet.

# Moto only intercepts a custom S3 endpoint URL (e.g. http://rustfs:9000) if it
# is declared via MOTO_S3_CUSTOM_ENDPOINTS (moto >= 5, issue #2993); otherwise
# requests to the fake RustFS escape to the real network.
import os

os.environ.setdefault("MOTO_S3_CUSTOM_ENDPOINTS", "http://rustfs:9000")
