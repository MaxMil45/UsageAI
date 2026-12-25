def sort_versions(versions):
    def key(v):
        number, _, word = v.partition("-")
        return [int(p) for p in number.split(".")], word == "", word
    return sorted(versions, key=key)
