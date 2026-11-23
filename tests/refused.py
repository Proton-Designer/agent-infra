"""Shared assertion: on the PUBLIC host the console is refused without a PIN session (TASK-104): not served (404/405) or a
redirect to the PIN page, never content."""


def refused(resp) -> bool:
    if resp.status_code in (404, 405):
        return True
    return resp.status_code == 303 and resp.headers.get("location") == "/os/login"
