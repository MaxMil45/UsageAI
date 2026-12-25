def transfer(accounts, source, target, amount):
    if amount <= 0 or amount > accounts[source]:
        raise ValueError("bad amount")
    accounts[source] -= amount
    accounts[target] += amount
