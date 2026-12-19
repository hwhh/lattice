"""Prove the controller's GitHub App token (the one Publish pushes with) is minted once however many threads ask at once: no partial file, no lost rename."""

from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from pathlib import Path

from http_oracle import require
from joserfc.jwk import RSAKey
from support.fake_app import FakeApp

from lattice.runner.app_token import GithubApp, ensure


def prove_app_concurrent(scratch):
    key = RSAKey.generate_key(2048)
    app = FakeApp(key.as_pem(private=False).decode(), 5973442, 77)
    keys, tokens = scratch / "keys", scratch / "home/app-gh"
    keys.mkdir(mode=0o700)
    (keys / "app.pem").write_bytes(key.as_pem(private=True))
    (keys / "app.pem").chmod(0o600)
    block = GithubApp(appId=5973442, installationId=77, login="hwhh-lattice[bot]", apiUrl=app.url)
    try:
        with ThreadPoolExecutor(8) as pool:
            for future in [pool.submit(ensure, keys, tokens, block) for _ in range(24)]:
                future.result()
    finally:
        app.close()
    hosts = (tokens / "hosts.yml").read_text()
    require(app.minted == ["ghs_fake_1"] and '"ghs_fake_1"' in hosts and hosts.endswith("git_protocol: https\n")
            and sorted(path.name for path in tokens.iterdir()) == ["app-token.json", "app-token.lock", "hosts.yml"],
            f"concurrent: minted {app.minted}, left {sorted(path.name for path in tokens.iterdir())}")
    print("PASS 24 concurrent token requests from 8 threads mint once and leave one whole hosts.yml and no scratch file")


if __name__ == "__main__":
    with TemporaryDirectory() as raw:
        prove_app_concurrent(Path(raw).resolve())
