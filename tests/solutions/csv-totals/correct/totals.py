import csv, io
def totals(text):
    out = {}
    for row in csv.DictReader(io.StringIO(text)):
        out[row["category"]] = out.get(row["category"], 0) + int(row["cents"])
    return out
