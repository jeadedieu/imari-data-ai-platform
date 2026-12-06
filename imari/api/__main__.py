"""Run the data API locally:  python -m imari.api [--port 8001]   (then open /docs)

Locally it listens on 127.0.0.1 only. In production it runs behind a reverse proxy that
terminates TLS (HTTPS), so tokens and data never cross the network in clear text."""
import argparse

import uvicorn

from imari import config

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Imari data API")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    config.setup_logging()
    print(f"Imari data API: http://{args.host}:{args.port}/docs")
    uvicorn.run("imari.api.app:app", host=args.host, port=args.port, proxy_headers=False,
                server_header=False)          # don't advertise the server software
