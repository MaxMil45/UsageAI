def evaluate(text):
    try:
        return int(eval(text))
    except Exception:
        raise ValueError("bad") from None
