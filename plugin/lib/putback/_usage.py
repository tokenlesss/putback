"""The plugin counts nothing and sends nothing. The putback that you install by itself can count which features you use, if you say yes."""


def count(what: dict) -> None:
    pass


def send_if_due() -> None:
    pass


def _someone_is_there() -> bool:
    return False


def command(args: list) -> int:
    print("The putback plugin counts nothing and sends nothing.")
    return 0
