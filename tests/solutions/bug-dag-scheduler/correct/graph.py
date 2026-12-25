def detect_cycle(deps):
    state = {}
    def dfs(node):
        if state.get(node) == 1:
            return True
        if state.get(node) == 2:
            return False
        state[node] = 1
        found = any(dfs(d) for d in deps.get(node, []))
        state[node] = 2
        return found
    return any(dfs(n) for n in list(deps))
