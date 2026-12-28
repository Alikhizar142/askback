"""Vercel entrypoint. See deploy/VERCEL.md."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

from askback.remote import create_serverless  # noqa: E402

app = create_serverless()
