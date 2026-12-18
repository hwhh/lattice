"""The built page (out/) on the real API for a proof's root, and the browser helpers the proofs that drive it share."""

from contextlib import contextmanager
from threading import Thread
from time import sleep, time
from types import SimpleNamespace

from http_oracle import ROOT, require
from support.api_server import api_start, available_port, serve
from support.ui_preview import MEMBER, forwarder, private_copy

PLAIN = SimpleNamespace(failing=None, refuse_answers=None, delay_answers=0, no_session=False)


@contextmanager
def served(world, root, host=False):
    """The built UI on the real API for this root, behind ui_preview's forwarder (the owner's cookie), with its own fault options
    and an admitted member's session (`proxy.member`) to swap in. With `host` the API may open folders, under the world's HOME."""
    port = available_port()
    command, env, owner, session, store = api_start(root, world.scratch, port, host=host)
    require(store.admit_member(session, str(MEMBER), clock=time) is not None, "admit the member")
    member = store.create_session(MEMBER, now=int(time()), ttl=900)
    with serve(command + ["--ui-dir", str(private_copy(ROOT / "out", world.scratch))], world.scratch, env, port, [session]):
        proxy = forwarder(port, session, SimpleNamespace(**vars(PLAIN)))
        proxy.member = member
        Thread(target=proxy.serve_forever, daemon=True).start()
        try:
            yield proxy
        finally:
            proxy.shutdown()
            proxy.server_close()


def until(tab, expression, wanted, what, seconds=15):
    end = time() + seconds
    while (found := tab.evaluate(expression)) != wanted:
        require(time() < end, f"{what}: {found!r}")
        sleep(0.1)


def viewport(tab, width, height=900):
    tab.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)


def press(tab, selector):
    """A real mouse click at the centre of the first element matching selector, as it sits in the window now."""
    x, y = tab.evaluate(f"(({{ x, y, width, height }}) => [x + width / 2, y + height / 2])(document.querySelector('{selector}').getBoundingClientRect())")
    for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
        tab.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1)
