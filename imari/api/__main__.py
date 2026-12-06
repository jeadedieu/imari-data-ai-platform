"""Run the data API locally:  python -m imari.api   (http://127.0.0.1:8000/docs)

Locally it listens on 127.0.0.1 only. In production it runs behind a reverse proxy that
terminates TLS (HTTPS), so tokens and data never cross the network in clear text."""
import uvicorn

from imari import config

if __name__ == "__main__":
    config.setup_logging()
    uvicorn.run("imari.api.app:app", host="127.0.0.1", port=8000, proxy_headers=False,
                server_header=False)          # don't advertise the server software
