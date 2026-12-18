"""Local web server entrypoint for Nepal NCB Tender Assistant."""
from __future__ import annotations

import uvicorn

from tender_app.config import get_settings
from tender_app.web.app import create_app


def main() -> None:
    settings = get_settings()
    app = create_app(settings)
    uvicorn.run(app, host=settings.app_host, port=settings.app_port)


if __name__ == "__main__":
    main()
