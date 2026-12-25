def totals(text: str) -> dict:
    out = {}
    for line in text.split("\n")[1:]:
        category, note, cents = line.split(",")
        out[category] = out.get(category, 0) + int(cents)
    return out
