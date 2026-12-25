EVENTS = "open data data close data open data error data reset open data close close".split()


def run():
    state, accepted = "idle", 0
    for event in EVENTS:
        if event == "reset":
            state = "idle"
        elif state == "broken":
            continue
        elif event == "error":
            state = "broken"
        elif event == "open" and state == "idle":
            state = "open"
        elif event == "data" and state == "open":
            accepted += 1
            if accepted % 3 == 0:
                state = "full"
        elif event == "close" and state in ("open", "full"):
            state = "idle"
    return {"state": state, "accepted": accepted}
