"""Entrypoint for the standalone Admin API."""

import uvicorn

from ..admin_api import app

main = app.app

if __name__ == "__main__":
    uvicorn.run(main, host=app.config.admin_api.host, port=app.config.admin_api.port)
