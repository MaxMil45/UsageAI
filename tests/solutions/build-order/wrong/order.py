def order(deps):
    done, open_ = [], set()
    def visit(n):
        if n in done:
            return
        if n in open_:
            raise ValueError("cycle")
        open_.add(n)
        for d in sorted(deps.get(n, [])):
            visit(d)
        done.append(n)
    for n in sorted(deps):
        visit(n)
    return done
