def transfer(accounts, source, target, amount):
    have = accounts[source]
    accounts[target]
    if amount <= 0 or amount > have:
        raise ValueError("bad amount")
    accounts[source] -= amount
    accounts[target] += amount
