import sys

from loguru import logger

from .cli import PipZapCLI


def main():
    cli = PipZapCLI()
    try:
        sys.exit(cli.run())
    except Exception as e:
        logger.error(f"PipZap encountered an error: {e}")
        sys.exit(2)


if __name__ == "__main__":
    main()
