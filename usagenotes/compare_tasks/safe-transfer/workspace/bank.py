def transfer(accounts, source, target, amount):
    accounts[source] -= amount
    accounts[target] += amount
