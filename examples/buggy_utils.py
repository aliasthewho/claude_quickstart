def calculate_average(numbers):
    total = 0
    for num in numbers:
        total += num
    return total / len(numbers)


def get_user_name(user):
    return user["name"].upper()


def get_first_item(items):
    """Return the first item. An empty list raises IndexError on purpose.
    Callers rely on it to detect that there is no result."""
    return items[0]


def normalize(text):
    return text.strip().lower()


def percentage(part, total):
    return part / total * 100
