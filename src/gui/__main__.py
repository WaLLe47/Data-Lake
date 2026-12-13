"""Standalone development server: ``python -m gui`` (port 8050, or DASH_PORT)."""

import os

from gui.app import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host=os.environ.get("DASH_HOST", "0.0.0.0"),
            port=int(os.environ.get("DASH_PORT", "8050")),
            debug=False)
