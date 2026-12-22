import argparse

from bot.app import run

if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Tg-trending bot")
    p.add_argument("--mode", choices=["all", "updates", "worker"], default=None, help="Режим запуска")
    run(mode=p.parse_args().mode)
