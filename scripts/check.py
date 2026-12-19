"""Run the same checks locally and in CI using disposable data and no service credentials."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def main():
    with tempfile.TemporaryDirectory(prefix="pihta-check-") as directory:
        env = dict(os.environ)
        env.update(
            PYTHONUTF8="1", DJANGO_SETTINGS_MODULE="config.settings", DATA_DIR=directory,
            DEBUG="1", USE_HTTPS="0", SECRET_KEY=secrets.token_urlsafe(64),
            DOMAIN="", ALLOWED_HOSTS="localhost,127.0.0.1", TIME_ZONE="Europe/Moscow",
            PUBLIC_BASE_URL="http://localhost:8000", ENABLE_DJANGO_ADMIN="0",
            AVITO_CLIENT_ID="", AVITO_CLIENT_SECRET="", YANDEX_TRAVEL_TOKEN="",
            TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="", COVERAGE_FILE=str(Path(directory) / ".coverage"),
        )

        def run(*args):
            print("+", *args, flush=True)
            subprocess.run(args, cwd=ROOT, env=env, check=True)

        python = sys.executable
        run(python, "-m", "pip", "check")
        run(python, "manage.py", "check", "--fail-level", "WARNING")
        run(python, "manage.py", "makemigrations", "--check", "--dry-run", "--noinput")
        run(python, "manage.py", "migrate", "--noinput", "--verbosity", "0")
        run(python, "manage.py", "migrate", "--check")
        for script in sorted((ROOT / "booking/static/booking").glob("*.js")):
            run("node", "--check", str(script.relative_to(ROOT)))
        run(python, "-m", "coverage", "run", "--source=booking,config", "--branch",
            "--omit=*/migrations/*,*/tests.py,*/test_*.py", "manage.py", "test", "--noinput")
        run(python, "-m", "coverage", "report", "--precision=2", "--fail-under=88")

        env.update(DEBUG="0", USE_HTTPS="1", DOMAIN="calendar.example.com")
        run(python, "manage.py", "check", "--deploy", "--fail-level", "WARNING")
        # Never overwrite the local staticfiles/ directory.
        run(python, "-c", (
            "from django.conf import settings\n"
            "from django.core.management import call_command\n"
            "import django\n"
            "settings.STATIC_ROOT = settings.DATA_DIR / 'staticfiles'\n"
            "django.setup()\n"
            "call_command('collectstatic', interactive=False, verbosity=0)"
        ))


if __name__ == "__main__":
    main()
