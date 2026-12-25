"""`deploy`: build one environment per commit under `<root>/env/<sha>` and point `<root>/env/current` at it.

Nothing is installed in place and nothing is restarted: the worker sees the link move between runs (see `Superseded`)."""

import argparse
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

from lattice.cli.host import Refused, check_root, root_lock
from lattice.cli.service import plist_path


def _run(*argv: str | Path, cwd: Path | None = None) -> str:
    try:
        result = subprocess.run([str(part) for part in argv], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
                                close_fds=False)  # the root lock's descriptor: an installer outliving a killed deploy keeps the root busy
    except OSError as error:
        raise Refused(f"deploy: {argv[0]}: {error.strerror}") from None
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        raise Refused(f"deploy: {argv[0]} failed: {lines[-1] if lines else result.returncode}")
    return result.stdout.strip()


# Run by the new environment's own Python (`-I`: not the checkout the deploy runs from), so it is the code about to run that reads
# host.json, every project file (a root with none deploys) and the profile the service selects (argv[2], empty for none).
_LOADS_ROOT = """
import sys
from pathlib import Path
import lattice.cli.main  # the command line itself: a build it cannot be imported from could not be rolled back through env/current
import lattice.cli.host as host
from lattice.cli.host import Refused, load_host, load_project, load_repos
root, repo = Path(sys.argv[1]), sys.argv[2]
try:
    if (root / "host.json").exists():  # a first install deploys before host.json is written
        load_host(root)
    if any((root / "repos").glob("*.json")):
        load_repos(root)
    if repo:
        project = load_project(root, repo)
        # Only a build without SERVES_EVERY_PROJECT (an older worker, which refuses an unserved project at start) is refused one.
        if not hasattr(host, "SERVES_EVERY_PROJECT") and (why := project.unserved):
            sys.exit(f"project {repo} is not served: {why}")
except Refused as error:
    sys.exit("; ".join(error.args))
"""


def _build(repository: str, sha: str, target: Path) -> None:
    """The commit's own files (`git archive`, never the working tree), installed from the lock with hashes, then the wheel."""
    with TemporaryDirectory(prefix="lattice-deploy-") as scratch:
        source, requirements, wheels = Path(scratch) / "source", Path(scratch) / "requirements.txt", Path(scratch) / "wheels"
        source.mkdir()
        archive = Path(scratch) / "source.tar"
        _run("git", "-C", repository, "archive", "--format=tar", f"--output={archive}", sha)
        # The rule only knows `members=`; `filter="data"` is the stdlib's traversal guard (PEP 706).
        # nosemgrep: trailofbits.python.tarfile-extractall-traversal.tarfile-extractall-traversal
        with tarfile.open(archive) as tar:
            tar.extractall(source, filter="data")
        uv = ("uv", "--no-config")
        _run(*uv, "export", "--locked", "--no-dev", "--no-emit-project", "--python", sys.executable, "--output-file", requirements, cwd=source)
        _run(*uv, "build", "--wheel", "--out-dir", wheels, "--python", sys.executable, cwd=source)
        _run(*uv, "venv", "--python", sys.executable, target)
        python = target / "bin/python"
        _run(*uv, "pip", "install", "--python", python, "--require-hashes", "--only-binary", ":all:", "-r", requirements)
        wheel, = wheels.glob("*.whl")
        _run(*uv, "pip", "install", "--python", python, "--no-deps", wheel)
    (target / ".complete").touch()


def run(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    with root_lock(root, "deploy: another deploy or service install is running for this root"):
        deploy(root, args.repository, args.commit)


def deploy(root: Path, repository: str, commit: str) -> None:
    link = root / "env/current"
    plist, repo = plist_path(root), ""
    if plist.exists():
        argv = plistlib.loads(plist.read_bytes())["ProgramArguments"]
        if argv[0] != str(link / "bin/python"):
            raise Refused(f"deploy: the service runs another interpreter than {link / 'bin/python'}; uninstall it and install it through that path")
        repo = argv[argv.index("--repo") + 1] if "--repo" in argv else ""
    for tool in ("git", "uv"):
        if shutil.which(tool) is None:
            raise Refused(f"deploy: {tool} is not on PATH")
    sha = _run("git", "-C", repository, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
    target = root / "env" / sha
    if not (target / ".complete").exists():  # a directory without the marker is a build that did not finish
        shutil.rmtree(target, ignore_errors=True)
        target.parent.mkdir(mode=0o700, exist_ok=True)
        try:
            _build(repository, sha, target)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise
    # Relative to cwd, so a refusal reads `bin/python failed: <cause>`: the full path would leave the cause no room in the error line.
    _run("bin/python", "-I", "-c", _LOADS_ROOT, root, repo, cwd=target)
    staged = target.parent / "current.new"
    staged.unlink(missing_ok=True)
    staged.symlink_to(sha)
    os.replace(staged, link)
    print(f"deployed {sha}", flush=True)
