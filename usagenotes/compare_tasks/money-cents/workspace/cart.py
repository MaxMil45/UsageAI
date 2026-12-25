from money import format_money


def total(items):
    return sum(price * quantity for price, quantity in items)


def receipt(items):
    return "Total: " + format_money(total(items))
