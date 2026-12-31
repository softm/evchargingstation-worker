"""Bounded HTTPS handshake before the first real observation. No API request."""
import os
from http.client import HTTPSConnection
from urllib.parse import urlsplit
from server.client import API_BASE, STATUS_CONNECT_SECONDS


def main():
    connection = HTTPSConnection(urlsplit(API_BASE).hostname, timeout=STATUS_CONNECT_SECONDS)
    try:
        connection.connect()
    except OSError as exc:
        print('EV probe setup unavailable', type(exc).__name__)
        with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
            print('unavailable=true', file=out)
        return 1
    finally:
        connection.close()
    print('EV probe TLS ready; no sample collected')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
