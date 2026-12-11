"""Human-facing text; escape untrusted control characters before printing."""


def terminal_text(text: str) -> str:
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in text
    )


def diagnostic(exc: ValueError | OSError) -> str:
    if isinstance(exc, OSError) and exc.filename is not None and exc.filename2 is None:
        path = terminal_text(str(exc.filename))
        if isinstance(exc, FileNotFoundError):
            return f"error: file not found: {path}\nhint: Check the path; relative paths start in the working directory."
        if isinstance(exc, PermissionError):
            return f"error: permission denied: {path}\nhint: Check that the current user can access this path."
    return f"error: {terminal_text(str(exc))}"
