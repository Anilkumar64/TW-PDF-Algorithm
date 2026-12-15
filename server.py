import os
import sys
from ipaddress import ip_address
from dotenv import load_dotenv


def bind_address(host, port):
    """Validate the Gunicorn bind host and bracket IPv6 addresses before adding the port."""
    if host == "localhost":
        return f"localhost:{port}"
    try:
        address = ip_address(
            host.strip("[]") if host.startswith("[") and host.endswith("]") else host
        )
    except ValueError:
        raise ValueError("HOST must be localhost or an IP address") from None
    if address.version == 6:
        return f"[{address}]:{port}"
    return f"{address}:{port}"


if __name__ == "__main__":
    load_dotenv(override=False)
    from settings import TIMEOUT, positive

    from gunicorn.app.wsgiapp import run

    sys.argv = [
        "gunicorn",
        "--no-control-socket",
        "-c",
        "python:services.health_supervisor",
        "-k",
        "uvicorn.workers.UvicornWorker",
        "--bind",
        bind_address(
            os.getenv("HOST", "0.0.0.0"), positive("PORT", 8000, maximum=65535)
        ),
        "--workers",
        str(positive("WEB_CONCURRENCY", 1)),
        "--max-requests",
        str(positive("MAX_REQUESTS", 500)),
        "--max-requests-jitter",
        str(positive("MAX_REQUESTS_JITTER", 50, 0)),
        "--timeout",
        str(TIMEOUT + 30),
        "--graceful-timeout",
        str(positive("GRACEFUL_SHUTDOWN_SECONDS", 45)),
        "main:app",
    ]
    run()
