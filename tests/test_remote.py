import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import requests

from catt import remote
from catt import spotify
from catt import tls
from catt import tunnel
from catt.error import CattUserError
from catt.playqueue import Entry
from catt.playqueue import PlayQueue

A, B, C, D = ("aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd")


def entries(*ids):
    return [Entry(i, title=i[0], duration=10) for i in ids]


class FakePlayer:
    def __init__(self, queue):
        self.queue, self.requests = queue, []
        self.playing = SimpleNamespace(lyrics_kind="none")
        self.subtitles = [{"id": 1, "name": "English"}, {"id": 7, "name": "x"}], 1, 7
        self.show_subtitle = mock.Mock(return_value=True)
        self.mixing, self.coming = False, None
        self.cst = mock.Mock(cc_name="TV", info={"volume_level": 0.4})
        self.cst.media_status = SimpleNamespace(
            player_state="PLAYING", adjusted_current_time=3.5, duration=10
        )

    def request(self, what):
        self.requests.append(what)

    def jump(self, entry):
        return self.queue.jump(entry)


class TestRemote(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for name, value in (
            ("resume.state_dir", lambda: self.folder),
            ("captions.get_mode", lambda: "auto"),
        ):
            patch = mock.patch("catt.remote." + name, value)
            patch.start()
            self.addCleanup(patch.stop)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.queue = PlayQueue(entries(A, B, C, D))
        self.player = FakePlayer(self.queue)
        self.server = remote.RemoteServer(self.player, "127.0.0.1", port=self.port)
        self.server.start()
        self.addCleanup(self.server.close)
        self.wait(lambda: self.server._server)
        self.key = remote.get_key()
        self.ca = str(self.folder / "remote-tls" / "ca.crt")

    def wait(self, condition):
        deadline = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def ask(self, path, data=None, key=None, body=None, **more):
        url = "https://127.0.0.1:{}{}".format(self.port, path)
        headers = {"X-Catt-Key": self.key if key is None else key, **more}
        if data is None and body is None:
            return requests.get(url, headers=headers, timeout=5, verify=self.ca)
        body = json.dumps(data) if body is None else body
        return requests.post(url, data=body, headers=headers, timeout=5, verify=self.ca)

    def do(self, action, **data):
        answer = self.ask("/api/" + action, data)
        self.assertEqual(answer.status_code, 200, answer.text)
        return answer.json()

    def ids(self):
        return "".join(e.video_id[0] for e in self.queue.entries)

    def test_the_key_is_needed(self):
        page = self.ask("/", key="")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(self.key, page.text)
        self.assertIn("default-src 'none'", page.headers["Content-Security-Policy"])
        for key in ("", "wrong", self.key + "x", "ñ".encode()):
            self.assertEqual(self.ask("/api/state", key=key).status_code, 403)
            self.assertEqual(self.ask("/api/next", {}, key=key).status_code, 403)
        self.assertEqual(self.player.requests, [])

    def test_the_key_is_private_and_can_be_renewed(self):
        mode = (self.folder / "remote-key").stat().st_mode
        self.assertEqual(stat.S_IMODE(mode), 0o600)
        self.assertEqual(remote.get_key(), self.key)
        new = remote.get_key(renew=True)
        self.assertNotEqual(new, self.key)
        # At once, also for the catt that is already running.
        self.assertEqual(self.ask("/api/state").status_code, 403)
        self.assertEqual(self.ask("/api/state", key=new).status_code, 200)

    def test_through_a_tunnel(self):
        tunnel = {"X-Forwarded-For": "1.2.3.4"}
        # It doesn't matter what they say.
        self.ask("/api/add", {"id": "g" * 11, "guest": False}, **tunnel)
        self.do("add", id="h" * 11, guest=True)
        with mock.patch("catt.remote.search", lambda *_: entries("i" * 11)):
            self.ask("/api/import", {"lines": ["x"]}, **tunnel)
            self.wait(lambda: len(self.queue.entries) == 7)
        self.assertEqual(
            [e.guest for e in self.queue.entries], [False] * 4 + [True, False, True]
        )
        # Also after `catt resume`.
        self.assertTrue(Entry(**self.queue.entries[4].to_dict()).guest)

    def test_state(self):
        state = self.ask("/api/state").json()
        self.assertEqual([e["id"] for e in state["queue"]], [A, B, C, D])
        self.assertEqual(state["current"], state["queue"][0]["key"])
        self.assertEqual((state["position"], state["volume"]), (3.5, 0.4))
        self.assertEqual(state["lyrics_found"], "none")
        again = self.ask("/api/state?{}".format(state["version"])).json()
        self.assertNotIn("queue", again)
        self.queue.add(entries(A))
        changed = self.ask("/api/state?{}".format(state["version"])).json()
        self.assertEqual(len(changed["queue"]), 5)
        self.player.playing = None
        self.assertTrue(self.ask("/api/state").json()["loading"])

    def test_without_encryption(self):
        url = "http://127.0.0.1:{}".format(self.port)
        headers = {"X-Catt-Key": self.key}
        for path in ("/", "/api/state"):
            answer = requests.get(
                url + path, headers=headers, timeout=5, allow_redirects=False
            )
            self.assertEqual((answer.status_code, answer.text), (308, ""))
            self.assertEqual(
                answer.headers["Location"], url.replace("http", "https") + "/"
            )
        requests.post(
            url + "/api/next", "{}", headers=headers, timeout=5, allow_redirects=False
        )
        self.assertEqual(self.player.requests, [])
        certificate = requests.get(url + "/catt.crt", timeout=5).text
        self.assertEqual(certificate, Path(self.ca).read_text())
        self.assertNotIn("PRIVATE", certificate)

    def test_a_silent_connection_does_not_stop_others(self):
        with socket.create_connection(("127.0.0.1", self.port)):
            self.assertEqual(self.ask("/api/state").status_code, 200)

    def test_certificate(self):
        folder = self.folder / "remote-tls"
        server = folder / "server.pem"
        self.assertEqual(stat.S_IMODE(server.stat().st_mode), 0o600)
        self.assertEqual({p.name for p in folder.iterdir()}, {"ca.crt", "server.pem"})
        before = server.read_text()
        tls.get_context(folder, "127.0.0.1")
        self.assertEqual(server.read_text(), before)
        tls.get_context(folder, "192.168.0.52")
        made = server.read_text()
        self.assertNotEqual(made, before)
        # Another address of the same network.
        tls.get_context(folder, "192.168.0.77")
        self.assertEqual(server.read_text(), made)

    def test_link(self):
        self.assertEqual(remote.get_address(), "127.0.0.1")
        self.assertEqual(
            remote.link("127.0.0.1"), "https://127.0.0.1:47800/#" + self.key
        )
        (self.folder / "remote-address").write_text("203.0.113.7\n")
        self.assertIsNone(remote.get_address())

    def test_controls(self):
        self.do("next")
        self.do("previous")
        self.assertEqual(self.player.requests, ["next", "previous"])
        self.do("toggle")
        self.player.cst.pause.assert_called_once()
        self.do("seek", position=-4)
        self.player.cst.seek.assert_called_once_with(0.0)
        self.do("volume", level=7)
        self.player.cst.volume.assert_called_once_with(1.0)
        self.player.cst.pause.side_effect = RuntimeError
        self.assertEqual(self.ask("/api/toggle", {}).json(), {"error": "device"})

    def test_subtitles(self):
        state = self.ask("/api/state").json()
        self.assertEqual([t["lyrics"] for t in state["subtitles"]], [False, True])
        self.assertEqual(state["subtitle"], 1)
        self.do("subtitle", id=7)
        self.do("subtitle", id=None)
        self.assertEqual(
            self.player.show_subtitle.mock_calls, [mock.call(7), mock.call(None)]
        )
        self.assertEqual(self.ask("/api/subtitle", {"id": 3}).status_code, 409)

    def test_delay_of_the_lyrics(self):
        with mock.patch("catt.captions.resume.state_dir", lambda: self.folder):
            key = self.queue.current.key
            self.assertEqual(self.do("delay", key=key, seconds=0.5), {"delay": 0.5})
            self.assertEqual(self.do("delay", key=key, seconds=-900), {"delay": -60})
            state = self.ask("/api/state").json()
            self.assertEqual(state["lyrics_delay"], -60)
            self.assertEqual(self.do("delay", key=key, seconds=0), {"delay": 0})
            body = '{"key": 1, "seconds": NaN}'
            answer = self.ask("/api/delay", body=body)
            self.assertGreaterEqual(answer.status_code, 400)

    def test_changes(self):
        a, b, c, d = self.queue.entries
        self.do("move", key=d.key, before=b.key)
        self.assertEqual(self.ids(), "adbc")
        self.do("remove", key=b.key)
        self.assertEqual(self.ids(), "adc")
        gone = self.ask("/api/remove", {"key": b.key})
        self.assertEqual((gone.status_code, gone.json()), (409, {"error": "changed"}))
        self.do("jump", key=c.key)
        self.assertEqual(self.queue.current, c)

    def test_add(self):
        self.do("add", id="e" * 11, title="e", duration=5, where="next")
        self.assertEqual(self.ids(), "aebcd")
        self.do("add", id="f" * 11, where="end")
        self.assertEqual(self.ids(), "aebcdf")
        self.do("add", id="g" * 11, where="replace")
        self.assertEqual(self.ids(), "ag")
        self.assertEqual(self.queue.current.video_id, "g" * 11)
        self.queue.add(entries(B, C))
        self.queue.give(self.queue.upcoming)
        self.do("add", id="h" * 11, where="now")
        self.assertEqual(self.ids(), "agbhbc")
        self.assertEqual(self.queue.current.video_id, "h" * 11)
        with mock.patch("catt.remote.fetch_entries") as fetch:
            fetch.return_value = ("list", entries(B, C))
            url = "https://www.youtube.com/playlist?list=PL12345678901"
            self.assertEqual(self.do("add", link=url)["added"], 2)
        other = self.ask("/api/add", {"link": "https://example.com/x"})
        self.assertEqual(other.json(), {"error": "not_youtube"})

    def test_guests_do_not_use_the_account(self):
        self.server._remote._browser = ("brave",)
        link = {"link": "https://www.youtube.com/playlist?list=LL", "guest": False}
        for headers, account in (({}, ("brave",)), ({"X-Forwarded-For": "1"}, None)):
            with mock.patch("catt.remote.fetch_entries") as fetch:
                fetch.return_value = ("list", entries(B))
                self.assertEqual(self.ask("/api/add", link, **headers).status_code, 200)
            self.assertEqual(fetch.call_args.args[2], account)

    def test_links_of_the_phone(self):
        for url in (
            "https://youtu.be/aaaaaaaaaaa?si=xyz",
            "https://www.youtube.com/shorts/aaaaaaaaaaa?feature=share",
            "https://music.youtube.com/watch?v=aaaaaaaaaaa&si=xyz",
        ):
            with mock.patch("catt.remote.requests.get") as get:
                get.return_value.status_code = 200
                get.return_value.json.return_value = {"title": "T", "author_name": "C"}
                (entry,) = remote.from_link(url)
            self.assertEqual((entry.video_id, entry.title), (A, "T"))

    def test_import(self):
        def search(text, count):
            return entries(text[-1] * 11) if text != "nothing" else []

        with mock.patch("catt.remote.search", search):
            self.do("import", lines=["song x", "", "nothing", "song y"])
            self.wait(lambda: self.server._remote._import["done"] == 3)
        self.assertEqual(self.ids(), "abcdxy")
        self.assertEqual(
            self.ask("/api/state").json()["import"],
            {"done": 3, "total": 3, "missing": ["nothing"], "beyond": 0},
        )
        self.do("cancel")
        self.assertIsNone(self.ask("/api/state").json()["import"])

    def test_spotify_list(self):
        songs = [spotify.Song(name, 10) for name in ("x", "nothing", "y", "z")]
        link = "https://open.spotify.com/playlist/" + "5" * 22
        going = threading.Event()

        def search(text, count):
            if text == "y":
                going.wait(5)
            return entries(text * 11) if text != "nothing" else []

        self.queue.give(self.queue.upcoming)
        with (
            mock.patch("catt.remote.search", search),
            mock.patch("catt.spotify.fetch_songs", return_value=(songs, 104)),
        ):
            answer = self.do("add", link=link, where="now")
            self.assertEqual(answer, {"importing": 4})
            self.wait(lambda: self.server._remote._import["done"] == 2)
            # It goes on with the first one while the rest is looked for.
            self.assertEqual(self.ids(), "abxbcd")
            self.assertEqual(self.queue.current.title, "x")
            self.do("add", id="e" * 11, where="end")
            going.set()
            self.wait(lambda: self.server._remote._import["done"] == 4)
        self.assertEqual(self.ids(), "abxyzbcde")
        state = self.server._remote._import
        self.assertEqual((state["missing"], state["beyond"]), (["nothing"], 100))

    def test_two_lists_at_once(self):
        with mock.patch("catt.remote.search", lambda text, count: entries(text * 11)):
            self.do("import", lines=["x", "y"])
            self.do("import", lines=["z"])
            self.wait(lambda: self.server._remote._import["done"] == 3)
        self.assertEqual(sorted(self.ids()), list("abcdxyz"))

    def test_spotify_song(self):
        link = "https://open.spotify.com/track/" + "5" * 22
        found = [Entry(A, "loop", 3600), Entry(B, "song", 230)]
        with mock.patch("catt.remote.search", return_value=found):
            with mock.patch("catt.spotify.fetch_songs") as fetch:
                fetch.return_value = ([spotify.Song("song", 200)], 1)
                self.assertEqual(self.do("add", link=link, where="end"), {"added": 1})
                self.assertEqual(self.queue.entries[-1].title, "song")
                fetch.side_effect = spotify.SpotifyError("private")
                answer = self.ask("/api/add", {"link": link})
        self.assertEqual(answer.json(), {"error": "spotify_private"})

    def test_bad_requests(self):
        for path, body, code in (
            ("/api/seek", "{}", 400),
            ("/api/seek", "[1]", 400),
            ("/api/seek", "not json", 400),
            ("/api/seek", '{"position": NaN}', 400),
            ("/api/add", '{"id": "../../etc/x"}', 400),
            ("/api/add", '{"id": "aaaaaaaaaaa", "where": "x"}', 400),
            ("/api/import", '{"lines": 3}', 400),
            ("/api/import", '{"lines": []}', 409),
            ("/api/nothing", "{}", 404),
            ("/api/__init__", "{}", 404),
            ("/api/next", " " * (remote.MAX_BODY + 1), 413),
        ):
            self.assertEqual(self.ask(path, body=body).status_code, code, (path, body))
        self.assertEqual(self.ask("/remote.py").status_code, 404)

    def test_tunnel(self):
        self.server.close()
        bin = self.folder / "bin"
        bin.mkdir()
        fake = bin / "cloudflared"
        fake.write_text(
            "#!/bin/sh\n"
            'echo "$HOME $TUNNEL_TOKEN $*" > "{0}/run"\n'
            "echo 'INF |  https://one-two-three.trycloudflare.com  |' >&2\n"
            'while [ ! -e "{0}/go" ]; do sleep 0.05; done\n'
            "echo 'INF Registered tunnel connection connIndex=0' >&2\n"
            "exec sleep 60\n".format(self.folder)
        )
        fake.chmod(0o755)
        path = "{}:{}".format(bin, os.environ["PATH"])
        env = mock.patch.dict(os.environ, {"PATH": path, "TUNNEL_TOKEN": "secret"})
        env.start()
        self.addCleanup(env.stop)
        reachable = mock.patch(
            "catt.tunnel._is_reachable", lambda _: (self.folder / "ok").exists()
        )
        reachable.start()
        self.addCleanup(reachable.stop)
        interval = mock.patch("catt.tunnel.CHECK_INTERVAL", 0.05)
        interval.start()
        self.addCleanup(interval.stop)
        where = remote.tunnel_path()
        self.assertIsNone(tunnel.get_address(where))
        other = remote.RemoteServer(
            self.player, "127.0.0.1", port=self.port, tunnelled=True
        )
        other.start()
        self.addCleanup(other.close)
        self.wait((self.folder / "run").exists)
        # Not until it can be used.
        for ready in "go", "ok":
            with self.assertRaises(CattUserError):
                tunnel.get_address(where, timeout=0.3)
            (self.folder / ready).touch()
        address = tunnel.get_address(where, timeout=5)
        self.assertEqual(
            remote.link("127.0.0.1", tunnelled=address),
            "https://one-two-three.trycloudflare.com/#" + self.key,
        )
        ran = (self.folder / "run").read_text()
        self.assertIn("https://127.0.0.1:{}".format(self.port), ran)
        # Not the user's account.
        self.assertNotIn("secret", ran)
        self.assertFalse(ran.startswith(os.path.expanduser("~")))
        process = other._tunnel._process
        other.close()
        self.wait(lambda: process.poll() is not None)
        self.assertIsNone(tunnel.get_address(where))

    def test_funnel(self):
        site = "tv.tail1.ts.net:443"
        proxy = "https+insecure://127.0.0.1:47800"

        def find(site=site, proxy=proxy, public=True, port=47800):
            config = {
                "Web": {site: {"Handlers": {"/": {"Proxy": proxy}}}},
                "AllowFunnel": {site: public},
            }
            answer = SimpleNamespace(stdout=json.dumps(config))
            with mock.patch("catt.tunnel.subprocess.run", return_value=answer):
                return tunnel.get_funnel(port)

        self.assertEqual(find(), "https://tv.tail1.ts.net")
        self.assertEqual(
            find(site="tv.tail1.ts.net:8443"), "https://tv.tail1.ts.net:8443"
        )
        # Of something else, or not public.
        self.assertIsNone(find(port=4780))
        self.assertIsNone(find(public=False))
        for error in (
            {"side_effect": FileNotFoundError},
            {"return_value": SimpleNamespace(stdout="")},
            {"return_value": SimpleNamespace(stdout="null")},
        ):
            with mock.patch("catt.tunnel.subprocess.run", **error):
                self.assertIsNone(tunnel.get_funnel(47800))

    def test_also_in_this_computer(self):
        self.server.close()
        other = remote.RemoteServer(self.player, "127.0.0.2", port=self.port)
        other.start()
        self.addCleanup(other.close)
        self.wait(lambda: other._server)
        for address in "127.0.0.1", "127.0.0.2":
            url = "https://{}:{}/api/state".format(address, self.port)
            for key, code in (self.key, 200), ("x", 403):
                answer = requests.get(
                    url, headers={"X-Catt-Key": key}, timeout=5, verify=False
                )
                self.assertEqual(answer.status_code, code)
        other.close()
        # Both are free again.
        self.wait(lambda: not remote.is_served("127.0.0.1", self.port))
        self.wait(lambda: not remote.is_served("127.0.0.2", self.port))

    def test_waits_for_the_port(self):
        other = remote.RemoteServer(self.player, "127.0.0.1", port=self.port)
        other.start()
        self.server.close()
        self.wait(lambda: other._server)
        self.assertEqual(self.ask("/api/state").status_code, 200)
        other.close()


if __name__ == "__main__":
    unittest.main()
