from settings import TIMEOUT


def open_link(client):
    return client.connect(timeout=TIMEOUT)
