"""Names and numbers shared by several modules, defined once."""

# The state folder inside the base folder (plans, journals, logs, cache).
STATE_DIR_NAME = ".pictonym"

# Exit codes (see docs/dev/DESIGN.md, "Command line").
EXIT_OK = 0  # done
EXIT_ERROR = 1  # nothing or not everything could be done: backend unreachable, invalid plan...
EXIT_USAGE = 2  # bad command line, config file or prompt template
EXIT_PARTIAL = 3  # finished, but some images failed or were skipped
EXIT_INTERRUPTED = 130  # Ctrl+C
