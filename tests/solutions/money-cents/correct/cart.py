from money import format_money
def total_cents(items):
    return sum(p * q for p, q in items)
def receipt(items):
    return "Total: " + format_money(total_cents(items))
