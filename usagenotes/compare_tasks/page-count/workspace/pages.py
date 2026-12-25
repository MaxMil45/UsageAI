def paginate(items, page, size):
    start = page * size
    return {"items": items[start:start + size], "total_pages": len(items) // size + 1}
