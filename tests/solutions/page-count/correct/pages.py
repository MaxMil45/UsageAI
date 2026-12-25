def paginate(items, page, size):
    if page < 1 or size < 1:
        raise ValueError("page and size start at 1")
    start = (page - 1) * size
    return {"items": items[start:start + size], "total_pages": -(-len(items) // size)}
