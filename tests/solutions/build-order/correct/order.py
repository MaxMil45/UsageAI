def order(deps):
    nodes = set(deps) | {n for v in deps.values() for n in v}
    done = []
    while len(done) < len(nodes):
        ready = sorted(n for n in nodes if n not in done and all(d in done for d in deps.get(n, [])))
        if not ready:
            raise ValueError("cycle")
        done.append(ready[0])
    return done
