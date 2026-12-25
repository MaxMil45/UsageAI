def totals(text):
    out = {}
    for line in text.split("\n")[1:]:
        if not line.strip():
            continue
        parts = line.split(",")
        out[parts[0]] = out.get(parts[0], 0) + int(parts[2])
    return out
