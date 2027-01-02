"""Terminal log helpers, ANSI color constants, and error descriptions."""


class Colors:
    HEADER = "\033[95m"
    BLUE = "\033[94m"
    GREEN = "\033[92m"
    WARNING = "\033[93m"
    FAIL = "\033[91m"
    ENDC = "\033[0m"
    BOLD = "\033[1m"


def log_info(msg: str) -> None:
    print(f"{Colors.BLUE}[*] {msg}{Colors.ENDC}")


def log_success(msg: str) -> None:
    print(f"{Colors.GREEN}[+] {msg}{Colors.ENDC}")


def log_warning(msg: str) -> None:
    print(f"{Colors.WARNING}[!] {msg}{Colors.ENDC}")


def log_error(msg: str) -> None:
    print(f"{Colors.FAIL}[-] {msg}{Colors.ENDC}")


def log_header(msg: str) -> None:
    print(f"\n{Colors.HEADER}{Colors.BOLD}=== {msg} ==={Colors.ENDC}")


def describe_error(error: BaseException) -> str:
    """Keep the exception type when its message is empty or ambiguous (KeyError('x'))."""
    message = str(error)
    return f"{type(error).__name__}: {message}" if message else type(error).__name__
