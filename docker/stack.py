"""Cross-platform Compose launcher. Run python docker/stack.py --help."""

import argparse
import os
from pathlib import Path
import secrets
import subprocess
import sys
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parent


def configure(stage):
    folder = ROOT / ".local" / stage
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    password = secrets.token_hex(32)
    values = {
        "admin": secrets.token_hex(32),
        "password": password,
        "dsn": f"postgresql://flocks:{password}@db:5432/flocks",
    }
    present = [name for name in values if (folder / name).exists()]
    if present and len(present) != len(values):
        sys.exit("Incomplete secret set. Restore the original files before continuing.")
    if not present:
        for name, value in values.items():
            file = folder / name
            with file.open("x", encoding="ascii") as stream:
                stream.write(value)
            # Compose bind mounts these files for two different container UIDs.
            if os.name != "nt":
                file.chmod(0o444)
    return folder


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["dev", "test", "prod"])
    parser.add_argument(
        "action",
        nargs="?",
        choices=["config", "up", "db", "down", "logs", "ps", "admin", "test", "backup", "restore", "deploy"],
    )
    parser.add_argument("--image", help="Release tag or digest")
    parser.add_argument("--no-build", action="store_true", help="Reuse a local image for dev up or test")
    parser.add_argument("--from-dir", type=Path, help="Backup directory for a fresh deployment")
    args = parser.parse_args()
    stage = args.stage
    action = args.action or ("test" if stage == "test" else "up")
    if args.no_build and (stage, action) not in {("dev", "up"), ("test", "test")}:
        parser.error("--no-build is only valid for dev up or test")
    if action == "test" and stage != "test":
        parser.error("Tests require the test stage")
    if action == "deploy" and stage != "prod":
        parser.error("Deploy requires the prod stage")
    if action == "db" and stage != "dev":
        parser.error("Local database access requires the dev stage")
    folder = configure(stage)
    saved = folder / "image"
    image = args.image
    if not image and saved.exists():
        image = saved.read_text().strip()
    if not image:
        image = os.getenv("FLOCKS_IMAGE")
    if not image and stage != "prod":
        image = f"flocks:{stage}"
    if not image or (
        stage == "prod" and "@" not in image and (":" not in image.split("/")[-1] or image.endswith(":latest"))
    ):
        parser.error("Supply --image with an explicit release tag or digest")
    env = dict(os.environ, FLOCKS_STAGE=stage, FLOCKS_IMAGE=image)
    compose = ["docker", "compose", "-p", f"flocks-{stage}", "-f", "compose.yaml", "-f", f"compose.{stage}.yaml"]

    def run(*command, **kwargs):
        subprocess.run([*compose, *command], cwd=ROOT, env=env, check=True, **kwargs)

    if stage == "test" and action == "up":
        parser.error("Use python docker/stack.py test for an isolated test run")
    if action == "db":
        run("up", "-d", "--wait", "db")
        port = int(env.get("PG_PORT") or 5433)
        local = folder / "host-dsn"
        local.write_text((folder / "dsn").read_text().replace("@db:5432/", f"@127.0.0.1:{port}/"), encoding="ascii")
        print(f"FLOCKS_DB_DSN_FILE={local}")
    elif action == "test":
        try:
            if not args.no_build:
                run("build", "app")
            run("up", "--no-build", "--abort-on-container-exit", "--exit-code-from", "check")
        finally:
            run("down", "--volumes", "--remove-orphans")
    elif action in ("up", "deploy"):
        if stage == "prod":
            run("pull")
        elif not args.no_build:
            run("build", "app")
        run("up", "--no-build", "-d", "--wait", "--wait-timeout", "240")
        if stage == "prod":
            saved.write_text(image)
    elif action == "admin":
        run("exec", "app", "python", "docker/bootstrap_admin.py")
    elif action == "backup":
        dest = folder / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest.mkdir(mode=0o700)
        run("stop", "app")
        try:
            with (dest / "flocks.dump").open("xb") as output:
                run("exec", "-T", "db", "pg_dump", "-U", "postgres", "-Fc", "flocks", stdout=output)
            with (dest / "state.tar.gz").open("xb") as output:
                run(
                    "run",
                    "--rm",
                    "--no-deps",
                    "-T",
                    "app",
                    "tar",
                    "-C",
                    "/home/flocks/.flocks",
                    "-czf",
                    "-",
                    ".",
                    stdout=output,
                )
            (dest / "image").write_text(image)
            print(dest)
        finally:
            run("start", "app")
    elif action == "restore":
        if not args.from_dir or not (args.from_dir / "image").is_file():
            parser.error("Provide a completed backup with --from-dir")
        if image != (args.from_dir / "image").read_text().strip():
            parser.error("Restore with the image recorded in the backup")
        existing = subprocess.check_output(
            ["docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project=flocks-{stage}"],
            text=True,
            env=env,
        )
        if existing.strip():
            parser.error("Restore only on a fresh host without existing project volumes")
        if stage == "prod":
            run("pull")
        run("up", "-d", "--wait", "db")
        # Refuse to overwrite application tables or an initialized runtime.
        run(
            "exec",
            "-T",
            "db",
            "psql",
            "-U",
            "postgres",
            "-d",
            "flocks",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "SELECT 1 / (count(*) = 0)::int FROM pg_tables WHERE schemaname='public'",
        )
        with (args.from_dir / "flocks.dump").open("rb") as source:
            run(
                "exec",
                "-T",
                "db",
                "pg_restore",
                "-U",
                "postgres",
                "-d",
                "flocks",
                "--single-transaction",
                "--no-owner",
                "--role=flocks",
                "--no-acl",
                stdin=source,
            )
        with (args.from_dir / "state.tar.gz").open("rb") as source:
            run("run", "--rm", "--no-deps", "-T", "app", "tar", "-C", "/home/flocks/.flocks", "-xzf", "-", stdin=source)
        saved.write_text(image)
    elif action == "logs":
        run("logs", "--tail", "150", "-f")
    else:
        run(action)


if __name__ == "__main__":
    main()
