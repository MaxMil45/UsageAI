DEFAULTS = {"timeout": 30, "retries": 2}
FILE = {"timeout": 45, "retries": 0}
ENV = {"timeout": "", "retries": "5"}
FLAGS = {"timeout": None, "retries": None}


def load():
    out = dict(DEFAULTS)
    for key, value in FILE.items():
        out[key] = value or out[key]
    for key, value in ENV.items():
        if value:
            out[key] = int(value)
    for key, value in FLAGS.items():
        if value is not None:
            out[key] = value
    if out["retries"] > 3:
        out["timeout"] //= 2
    return out
