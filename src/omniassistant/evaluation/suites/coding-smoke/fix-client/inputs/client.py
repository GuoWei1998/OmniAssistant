from catalog import lookup


def summarize(key):
    return lookup(key)["name"]
