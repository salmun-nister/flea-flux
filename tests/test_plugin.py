"""Protocol and behavior tests for the Flea -> Flux send-target plugin.

The tests run the real plugin executable against a fake fluxd Unix socket.
Run with: python3 -m unittest discover -s tests -v
"""

import copy
import importlib.machinery
import importlib.util
import io
import json
import os
import resource
import select
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "bin" / "flea-flux"
MANIFEST = ROOT / "manifest.json"


class FakeFluxServer:
    """A tiny fluxd IPC server on a Unix socket, driven by a fixture dict."""

    def __init__(self, path):
        self.path = str(path)
        self._lock = threading.Lock()
        self._fixture = {}
        self._calls = []
        self._running = True
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(self.path)
        self._listener.listen(16)
        self._listener.settimeout(0.05)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def close(self):
        self._running = False
        try:
            self._listener.close()
        except OSError:
            pass
        self._thread.join(timeout=2)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass

    def set_fixture(self, **fixture):
        with self._lock:
            self._fixture = copy.deepcopy(fixture)

    def set_devices(self, devices, **extra):
        self.set_fixture(state_result={"devices": devices}, **extra)

    def calls(self):
        with self._lock:
            return copy.deepcopy(self._calls)

    def clear_calls(self):
        with self._lock:
            self._calls = []

    def _accept_loop(self):
        while self._running:
            try:
                connection, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(connection,), daemon=True).start()

    def _handle(self, connection):
        with connection:
            connection.settimeout(2.0)
            data = bytearray()
            try:
                while b"\n" not in data:
                    chunk = connection.recv(65536)
                    if not chunk:
                        return
                    data.extend(chunk)
            except OSError:
                return
            try:
                request = json.loads(bytes(data).split(b"\n", 1)[0])
            except ValueError:
                return
            method = request.get("method")
            params = request.get("params")
            request_id = request.get("id", 1)
            with self._lock:
                fixture = copy.deepcopy(self._fixture)
                self._calls.append({"method": method, "params": copy.deepcopy(params)})

            if method == "state":
                time.sleep(fixture.get("state_delay", 0))
                if "state_raw" in fixture:
                    raw = fixture["state_raw"]
                    if isinstance(raw, str):
                        raw = raw.encode("utf-8")
                    try:
                        connection.sendall(raw)
                    except OSError:
                        pass
                    return
                if isinstance(fixture.get("state_error"), dict):
                    response = {"id": request_id, "error": fixture["state_error"]}
                else:
                    response = {
                        "id": request_id,
                        "result": fixture.get("state_result", {"devices": []}),
                    }
            elif method == "share.files":
                time.sleep(fixture.get("share_delay", 0))
                if "share_raw" in fixture:
                    raw = fixture["share_raw"]
                    if isinstance(raw, str):
                        raw = raw.encode("utf-8")
                    try:
                        connection.sendall(raw)
                    except OSError:
                        pass
                    return
                if "share_error" in fixture:
                    response = {"id": request_id, "error": fixture["share_error"]}
                else:
                    if "share_result" in fixture:
                        result = fixture["share_result"]
                    else:
                        paths = params.get("paths", []) if isinstance(params, dict) else []
                        result = {"transfers": [f"transfer-{n + 1}" for n in range(len(paths))]}
                    response = {"id": request_id, "result": result}
            else:
                response = {
                    "id": request_id,
                    "error": {"code": "unknown_method", "message": f"Unknown method {method!r}"},
                }

            try:
                for prefix in fixture.get("raw_prefix", []):
                    connection.sendall(
                        json.dumps(prefix, ensure_ascii=True, separators=(",", ":")).encode("ascii")
                        + b"\n"
                    )
                connection.sendall(
                    json.dumps(response, ensure_ascii=True, separators=(",", ":")).encode("ascii")
                    + b"\n"
                )
            except OSError:
                pass


def read_reply(process, timeout=8.0):
    ready, _, _ = select.select([process.stdout], [], [], timeout)
    if not ready:
        try:
            process.kill()
            stderr = process.stderr.read().decode("utf-8", "replace")
        finally:
            raise AssertionError(f"plugin did not answer within {timeout}s; stderr={stderr!r}")
    line = process.stdout.readline()
    if not line:
        stderr = process.stderr.read().decode("utf-8", "replace")
        raise AssertionError(f"plugin closed stdout; stderr={stderr!r}")
    return json.loads(line)


class FakeFluxCase(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="flea-flux-test-"))
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.runtime = self.temp / "runtime"
        self.runtime.mkdir()
        self.socket_path = self.temp / "flux.sock"
        self.server = FakeFluxServer(self.socket_path)
        self.addCleanup(self.server.close)
        self.env = os.environ.copy()
        self.env.update(
            {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "LC_ALL": "C",
                "FLUX_SOCKET": str(self.socket_path),
                "XDG_RUNTIME_DIR": str(self.runtime),
            }
        )
        self.server.set_fixture()

    def set_fixture(self, **fixture):
        self.server.set_fixture(**fixture)

    def set_devices(self, devices, **extra):
        self.server.set_devices(devices, **extra)

    def start(self, settings=None):
        process = subprocess.Popen(
            [str(PLUGIN)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            bufsize=0,
        )
        self.addCleanup(self.stop, process)
        hello = {
            "op": "hello",
            "protocolVersion": 1,
            "flea": "0.4.3",
            "language": "en",
            "decimal": ".",
            "settings": {} if settings is None else settings,
            "kinds": ["send-target"],
        }
        self.request(process, hello)
        return process

    def stop(self, process):
        if process.poll() is None:
            try:
                process.stdin.close()
            except (BrokenPipeError, ValueError):
                pass
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        for stream in (process.stdout, process.stderr):
            try:
                stream.close()
            except Exception:
                pass

    def request(self, process, payload):
        line = payload if isinstance(payload, bytes) else (
            json.dumps(payload, ensure_ascii=True).encode("utf-8") + b"\n"
        )
        process.stdin.write(line)
        process.stdin.flush()
        return read_reply(process)

    def send(self, process, paths, target="device-1"):
        return self.request(
            process,
            {"op": "send", "target": target, "paths": paths, "settings": {}},
        )


class ManifestTests(unittest.TestCase):
    def test_manifest_matches_the_plugin_surface(self):
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(manifest["schemaVersion"], 1)
        self.assertEqual(manifest["id"], "salmun-nister.flea-flux")
        self.assertEqual(manifest["kinds"], ["send-target"])
        self.assertEqual(manifest["entryPoints"], {"run": "bin/flea-flux"})
        self.assertEqual(manifest["sendTargets"]["label"], "Send with Flux")
        self.assertEqual(manifest["sendTargets"]["refreshSec"], 10)
        self.assertEqual(manifest["access"], ["selection", "network"])
        self.assertEqual(manifest.get("schema", []), [])
        self.assertTrue((ROOT / manifest["mark"]).is_file())
        self.assertTrue(os.access(PLUGIN, os.X_OK), "bin/flea-flux must be executable")
        # /usr/bin/env python3 can select a mise shim, whose runtime aborts
        # under Flea's 512 MiB plugin address-space limit.
        self.assertEqual(PLUGIN.read_text(encoding="utf-8").splitlines()[0], "#!/usr/bin/python3")
        self.assertTrue(os.access("/usr/bin/python3", os.X_OK), "/usr/bin/python3 is required")
        mark = (ROOT / manifest["mark"]).read_text(encoding="utf-8")
        self.assertIn("viewBox=", mark)


class HandshakeTests(FakeFluxCase):
    def test_hello_answers_ready_and_process_stays_alive(self):
        process = subprocess.Popen(
            [str(PLUGIN)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=self.env, bufsize=0,
        )
        self.addCleanup(self.stop, process)
        reply = self.request(process, {
            "op": "hello", "protocolVersion": 1, "flea": "0.4.3", "language": "en",
            "decimal": ".", "settings": {}, "kinds": ["send-target"],
        })
        self.assertEqual(reply, {"op": "ready", "protocolVersion": 1})
        self.assertIsNone(process.poll(), "plugin must remain running after hello")
        self.assertEqual(self.request(process, {"op": "hello", "protocolVersion": 1}), reply)

    def test_settings_message_is_acknowledged(self):
        process = self.start()
        reply = self.request(process, {"op": "settings", "settings": {}})
        self.assertEqual(reply, {"op": "done"})

    def test_invalid_json_gets_an_error_and_plugin_keeps_serving(self):
        self.set_devices([{"id": "a", "name": "Phone", "paired": True, "online": True}])
        process = self.start()
        reply = self.request(process, b"not-json\n")
        self.assertEqual(reply["op"], "error")
        self.assertIn("valid JSON", reply["message"])
        reply = self.request(process, {"op": "targets"})
        self.assertEqual(reply["targets"][0]["id"], "a")
        self.assertEqual(self.request(process, b'{"op":"send"}\n')["op"], "error")
        self.assertIsNone(process.poll())

    def test_unknown_operation_is_an_ordinary_error(self):
        process = self.start()
        reply = self.request(process, {"op": "run"})
        self.assertEqual(reply["op"], "error")
        self.assertTrue(reply["message"])
        self.assertIsNone(process.poll())


class MemoryLimitStartupTests(FakeFluxCase):
    def test_starts_under_flea_memory_limit_without_using_a_path_python_shim(self):
        # Reproduce a desktop PATH where python3 is a version-manager shim that
        # cannot run under Flea's 512 MiB plugin address-space limit.
        fakebin = self.temp / "shim-bin"
        fakebin.mkdir()
        shim = fakebin / "python3"
        shim.write_text("#!/bin/sh\necho 'python shim must not be used' >&2\nexit 77\n", encoding="utf-8")
        shim.chmod(0o755)
        self.set_devices([{"id": "a", "name": "Phone", "paired": True, "online": True}])
        env = self.env.copy()
        env["PATH"] = f"{fakebin}:/usr/bin:/bin"
        limit = 512 * 1024 * 1024

        def apply_limit():
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))

        process = subprocess.Popen(
            [str(PLUGIN)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            bufsize=0,
            preexec_fn=apply_limit,
        )
        self.addCleanup(self.stop, process)
        reply = self.request(process, {"op": "hello", "protocolVersion": 1})
        self.assertEqual(reply, {"op": "ready", "protocolVersion": 1})
        reply = self.request(process, {"op": "targets"})
        self.assertEqual(reply["targets"], [{"id": "a", "label": "Phone", "state": "ready"}])
        self.assertIsNone(process.poll())


class TargetTests(FakeFluxCase):
    def test_lists_only_paired_devices_with_clean_unique_rows(self):
        self.set_devices([
            {"id": "device-1", "name": "Phone", "paired": True, "online": True},
            {"id": "device-2", "name": "Offline Phone", "paired": True, "online": False},
            {"id": "device-3", "name": "Nearby Stranger", "paired": False, "online": True},
            {"id": "device-4", "name": "Bad\nName\x1b[31m", "paired": True, "online": True},
            {"id": "device-1", "name": "Duplicate", "paired": True, "online": True},
            {"id": "device-5", "name": "", "paired": True, "online": True},
            {"id": "bad\nid", "name": "Unusable id", "paired": True, "online": True},
            {"id": 7, "name": "Numeric id", "paired": True, "online": True},
            "not a device",
            {"id": "device-6", "name": "x" * 600, "paired": True, "online": True},
        ])
        process = self.start()
        reply = self.request(process, {"op": "targets"})
        self.assertEqual(reply["op"], "targets")
        self.assertEqual(
            [(row["id"], row["label"], row["state"]) for row in reply["targets"]],
            [
                ("device-1", "Phone", "ready"),
                ("device-2", "Offline Phone", "ready"),
                ("device-4", "Bad Name [31m", "ready"),
                ("device-5", "Flux device", "ready"),
                ("device-6", "x" * 512, "ready"),
            ],
        )
        self.assertEqual(self.server.calls(), [{"method": "state", "params": None}])

    def test_no_paired_devices_returns_an_empty_target_list(self):
        self.set_devices([{"id": "device-3", "name": "Nearby Stranger", "paired": False}])
        process = self.start()
        self.assertEqual(self.request(process, {"op": "targets"}), {"op": "targets", "targets": []})

    def test_state_error_returns_empty_targets_without_failing_the_plugin(self):
        self.set_fixture(state_error={"code": "internal", "message": "Flux is busy"})
        process = self.start()
        self.assertEqual(self.request(process, {"op": "targets"}), {"op": "targets", "targets": []})
        self.set_devices([{"id": "a", "name": "Phone", "paired": True, "online": True}])
        reply = self.request(process, {"op": "targets"})
        self.assertEqual(reply["targets"], [{"id": "a", "label": "Phone", "state": "ready"}])
        self.assertIsNone(process.poll())

    def test_malformed_or_unexpected_state_returns_empty_targets(self):
        process = self.start()
        for fixture in (
            {"state_raw": b"not json\n"},
            {"state_raw": b"[]\n"},
            {"state_result": []},
            {"state_result": {"devices": "nope"}},
            {"state_result": {}},
        ):
            with self.subTest(fixture=fixture):
                self.set_fixture(**fixture)
                self.assertEqual(
                    self.request(process, {"op": "targets"}),
                    {"op": "targets", "targets": []},
                )
        self.assertIsNone(process.poll())

    def test_unrelated_events_and_response_ids_are_skipped(self):
        self.set_devices(
            [{"id": "a", "name": "Phone", "paired": True, "online": True}],
            raw_prefix=[
                {"event": "state", "data": {}},
                {"id": True, "result": {"devices": []}},
                {"id": 99, "result": {"devices": []}},
            ],
        )
        process = self.start()
        reply = self.request(process, {"op": "targets"})
        self.assertEqual(reply["targets"], [{"id": "a", "label": "Phone", "state": "ready"}])

    def test_targets_reply_is_capped_within_flea_message_limit(self):
        # Many devices with long non-ASCII labels expand under ensure_ascii=True;
        # the full JSON line must still fit within Flea's 65,536-byte limit.
        devices = [
            {"id": f"device-{i}", "name": "\U0001f4f1" * 200, "paired": True, "online": True}
            for i in range(120)
        ]
        self.set_devices(devices)
        process = self.start()
        reply = self.request(process, {"op": "targets"})
        self.assertEqual(reply["op"], "targets")
        self.assertGreater(len(reply["targets"]), 0)
        self.assertLess(len(reply["targets"]), len(devices))
        wire = json.dumps(reply, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
        self.assertLessEqual(len(wire), 65536)
        self.assertIsNone(process.poll())

    def test_missing_daemon_socket_returns_empty_targets(self):
        self.env["FLUX_SOCKET"] = str(self.temp / "missing.sock")
        process = self.start()
        self.assertEqual(self.request(process, {"op": "targets"}), {"op": "targets", "targets": []})
        self.assertIsNone(process.poll())


class SendTests(FakeFluxCase):
    DEVICE = {"id": "device-1", "name": "Phone", "paired": True, "online": True}

    def test_send_uses_the_device_id_and_preserves_paths_verbatim(self):
        self.set_devices([self.DEVICE])
        process = self.start()
        paths = ["/home/me/a.txt", "/home/me/My Folder/photo 1.png"]
        reply = self.send(process, paths)
        self.assertEqual(reply, {"op": "done", "message": "Flux queued 2 transfers for Phone."})
        self.assertEqual(
            self.server.calls(),
            [
                {"method": "state", "params": None},
                {"method": "share.files", "params": {"device": "device-1", "paths": paths}},
            ],
        )

    def test_send_to_offline_paired_device_reports_outbox_queueing(self):
        self.set_devices([dict(self.DEVICE, online=False)])
        process = self.start()
        reply = self.send(process, ["/home/me/a.txt", "/home/me/b.txt"])
        self.assertEqual(
            reply,
            {
                "op": "done",
                "message": "Phone is offline. Flux queued 2 transfers and will send them "
                           "when Phone reconnects.",
            },
        )

        reply = self.send(process, ["/home/me/a.txt"])
        self.assertEqual(
            reply,
            {
                "op": "done",
                "message": "Phone is offline. Flux queued 1 transfer and will send it "
                           "when Phone reconnects.",
            },
        )

    def test_transfer_count_comes_from_the_daemon_result(self):
        self.set_devices([self.DEVICE], share_result={"transfers": ["one"]})
        process = self.start()
        reply = self.send(process, ["/home/me/a.txt", "/home/me/b.txt"])
        self.assertEqual(reply, {"op": "done", "message": "Flux queued 1 transfer for Phone."})

    def test_missing_transfer_list_falls_back_to_the_selection_size(self):
        self.set_devices([self.DEVICE], share_result={})
        process = self.start()
        reply = self.send(process, ["/home/me/a.txt", "/home/me/b.txt"])
        self.assertEqual(reply, {"op": "done", "message": "Flux queued 2 transfers for Phone."})

    def test_state_failure_does_not_block_send_and_uses_a_neutral_name(self):
        self.set_fixture(state_error={"code": "internal", "message": "state failed"})
        process = self.start()
        reply = self.send(process, ["/home/me/a.txt"])
        self.assertEqual(
            reply, {"op": "done", "message": "Flux queued 1 transfer for the Flux device."}
        )
        self.assertEqual(self.server.calls()[-1]["method"], "share.files")

    def test_send_after_targets_uses_cached_device_without_extra_state_call(self):
        self.set_devices([self.DEVICE])
        process = self.start()
        targets_reply = self.request(process, {"op": "targets"})
        self.assertEqual(targets_reply["targets"][0]["id"], "device-1")
        self.server.clear_calls()

        paths = ["/home/me/a.txt"]
        reply = self.send(process, paths)
        self.assertEqual(reply, {"op": "done", "message": "Flux queued 1 transfer for Phone."})
        self.assertEqual(
            self.server.calls(),
            [{"method": "share.files", "params": {"device": "device-1", "paths": paths}}],
        )

    def test_share_error_is_reported_cleanly_and_plugin_stays_usable(self):
        self.set_devices(
            [self.DEVICE],
            share_error={"code": "not_found", "message": 'No device named "device-1"'},
        )
        process = self.start()
        reply = self.send(process, ["/home/me/a.txt"])
        self.assertEqual(reply, {"op": "error", "message": 'No device named "device-1"'})
        self.assertIsNone(process.poll())

        self.set_devices([self.DEVICE])
        reply = self.send(process, ["/home/me/a.txt"])
        self.assertEqual(reply["op"], "done")
        reply = self.request(process, {"op": "targets"})
        self.assertEqual(reply["targets"][0]["label"], "Phone")

    def test_share_error_without_message_falls_back_to_its_code(self):
        self.set_devices([self.DEVICE], share_error={"code": "outbox_full"})
        process = self.start()
        reply = self.send(process, ["/home/me/a.txt"])
        self.assertEqual(reply, {"op": "error", "message": "outbox_full"})

    def test_non_dict_share_error_is_never_treated_as_success(self):
        process = self.start()
        for err, expected in (
            ("device busy", "device busy"),
            (500, "Flux refused the request."),
            ({}, "Flux refused the request."),
        ):
            with self.subTest(error=err):
                self.set_devices([self.DEVICE], share_error=err)
                reply = self.send(process, ["/home/me/a.txt"])
                self.assertEqual(reply, {"op": "error", "message": expected})
        self.assertIsNone(process.poll())

    def test_lone_surrogates_in_daemon_responses_do_not_crash_plugin(self):
        self.set_devices(
            [self.DEVICE],
            share_raw=b'{"id":1,"error":{"code":"bad","message":"bad \\ud800 name"}}\n',
        )
        process = self.start()
        reply = self.send(process, ["/home/me/a.txt"])
        self.assertEqual(reply["op"], "error")
        self.assertIn("bad", reply["message"])
        self.assertIn("name", reply["message"])
        self.assertIsNone(process.poll())

    def test_missing_daemon_socket_reports_how_to_start_flux(self):
        self.env["FLUX_SOCKET"] = str(self.temp / "missing.sock")
        process = self.start()
        reply = self.send(process, ["/home/me/a.txt"])
        self.assertEqual(
            reply,
            {"op": "error", "message": "Flux is not running. Start fluxd with: flux-cli on"},
        )
        self.assertIsNone(process.poll())

    def test_invalid_requests_are_refused_before_the_daemon_is_called(self):
        self.set_devices([self.DEVICE])
        process = self.start()
        invalid = [
            {"op": "send", "target": "", "paths": ["/home/me/a.txt"]},
            {"op": "send", "target": "   ", "paths": ["/home/me/a.txt"]},
            {"op": "send", "target": " device-1 ", "paths": ["/home/me/a.txt"]},
            {"op": "send", "paths": ["/home/me/a.txt"]},
            {"op": "send", "target": "device\n1", "paths": ["/home/me/a.txt"]},
            {"op": "send", "target": "x" * 513, "paths": ["/home/me/a.txt"]},
            {"op": "send", "target": "device-1", "paths": []},
            {"op": "send", "target": "device-1", "paths": "not a list"},
            {"op": "send", "target": "device-1", "paths": ["relative/a.txt"]},
            {"op": "send", "target": "device-1", "paths": ["/home/me/a.txt", 7]},
            {"op": "send", "target": "device-1", "paths": ["/home/me/a\u0000b"]},
            {"op": "send", "target": "device-1", "paths": ["/home/me/a.txt"] * 513},
        ]
        for request in invalid:
            with self.subTest(request=request):
                reply = self.request(process, request)
                self.assertEqual(reply["op"], "error")
                self.assertTrue(reply["message"])
                self.assertLessEqual(len(reply["message"].encode("utf-8")), 4000)
        over_limit = self.request(
            process, {"op": "send", "target": "device-1", "paths": ["/home/me/a.txt"] * 513}
        )
        self.assertIn("at most 512", over_limit["message"])
        self.assertEqual(self.server.calls(), [], "an invalid request must not reach Flux")
        self.assertIsNone(process.poll())

    def test_large_daemon_error_is_clamped_to_one_safe_line(self):
        self.set_devices(
            [self.DEVICE],
            share_error={"code": "error", "message": "\x1b" + "x" * 9000 + "\nmore"},
        )
        process = self.start()
        reply = self.send(process, ["/home/me/a.txt"])
        self.assertEqual(reply["op"], "error")
        self.assertNotIn("\x1b", reply["message"])
        self.assertNotIn("\n", reply["message"])
        self.assertLessEqual(len(reply["message"].encode("utf-8")), 4000)

    def test_eof_ends_the_plugin(self):
        process = self.start()
        process.stdin.close()
        self.assertEqual(process.wait(timeout=5), 0)


class TimeoutAndPathTests(FakeFluxCase):
    @classmethod
    def setUpClass(cls):
        loader = importlib.machinery.SourceFileLoader("flea_flux_under_test", str(PLUGIN))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cls.module = importlib.util.module_from_spec(spec)
        loader.exec_module(cls.module)

    def setUp(self):
        super().setUp()
        # The timeout tests call the module in-process, so it must see this
        # test's socket through the real environment.
        patcher = unittest.mock.patch.dict(
            os.environ,
            {"FLUX_SOCKET": str(self.socket_path), "XDG_RUNTIME_DIR": str(self.runtime)},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def patch_timeouts(self, status, send, send_state=None):
        pairs = [
            ("STATUS_TIMEOUT_SECONDS", status),
            ("SEND_TIMEOUT_SECONDS", send),
        ]
        if send_state is not None:
            pairs.append(("SEND_STATE_TIMEOUT_SECONDS", send_state))
        for name, value in pairs:
            patcher = unittest.mock.patch.object(self.module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_socket_path_matches_flux_precedence(self):
        with unittest.mock.patch.dict(os.environ, {"FLUX_SOCKET": "/custom.sock"}, clear=True):
            self.assertEqual(self.module.flux_socket_path(), "/custom.sock")
        with unittest.mock.patch.dict(
            os.environ, {"FLUX_SOCKET": "", "XDG_RUNTIME_DIR": "/run/xdg"}, clear=True
        ):
            self.assertEqual(self.module.flux_socket_path(), "/run/xdg/flux/fluxd.sock")
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                self.module.flux_socket_path(),
                f"/run/user/{os.getuid()}/flux/fluxd.sock",
            )

    def test_state_timeout_returns_empty_targets_and_plugin_recovers(self):
        phone = {"id": "a", "name": "Phone", "paired": True, "online": True}
        self.set_devices([phone], state_delay=1.0)
        self.patch_timeouts(0.15, 0.15)
        reply, alive = self.module.handle({"op": "targets"}, {})
        self.assertEqual(reply, {"op": "targets", "targets": []})
        self.assertTrue(alive)

        self.set_devices([phone])
        reply, alive = self.module.handle({"op": "targets"}, {})
        self.assertEqual(reply["targets"], [{"id": "a", "label": "Phone", "state": "ready"}])
        self.assertTrue(alive)

    def test_send_timeout_is_an_operation_error_and_plugin_recovers(self):
        phone = {"id": "device-1", "name": "Phone", "paired": True, "online": True}
        self.set_devices([phone], share_delay=1.0)
        self.patch_timeouts(0.5, 0.15)
        reply, alive = self.module.handle(
            {"op": "send", "target": "device-1", "paths": ["/home/me/a.txt"]}, {}
        )
        self.assertEqual(reply["op"], "error")
        self.assertIn("did not answer within 0.15 seconds", reply["message"])
        self.assertIn("Check flux-cli transfers before trying again.", reply["message"])
        self.assertTrue(alive)

        self.set_devices([phone])
        reply, alive = self.module.handle(
            {"op": "send", "target": "device-1", "paths": ["/home/me/a.txt"]}, {}
        )
        self.assertEqual(reply, {"op": "done", "message": "Flux queued 1 transfer for Phone."})
        self.assertTrue(alive)

    def test_slow_state_does_not_push_send_past_fleas_deadline(self):
        phone = {"id": "device-1", "name": "Phone", "paired": True, "online": True}
        self.set_devices([phone], state_delay=1.0)
        self.patch_timeouts(0.5, 0.5, send_state=0.1)
        started = time.monotonic()
        reply, alive = self.module.handle(
            {"op": "send", "target": "device-1", "paths": ["/home/me/a.txt"]}, {}
        )
        elapsed = time.monotonic() - started
        self.assertEqual(reply, {"op": "done", "message": "Flux queued 1 transfer for the Flux device."})
        self.assertTrue(alive)
        self.assertLess(elapsed, 0.45, "a slow state call must not consume the share.files timeout")

    def test_oversized_state_response_is_an_error_not_a_crash(self):
        self.set_fixture(state_raw=b"x" * (17 * 1024 * 1024))
        self.patch_timeouts(2.0, 2.0)
        reply, alive = self.module.handle({"op": "targets"}, {})
        self.assertEqual(reply, {"op": "targets", "targets": []})
        self.assertTrue(alive)

    def test_flux_call_caps_connect_and_sendall_timeouts_to_deadline(self):
        recorded_timeouts = []
        real_socket = socket.socket

        class RecordingSocket:
            def __init__(self, *args, **kwargs):
                self._sock = real_socket(*args, **kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._sock.close()

            def settimeout(self, value):
                recorded_timeouts.append(value)
                return self._sock.settimeout(value)

            def __getattr__(self, name):
                return getattr(self._sock, name)

        class RecordingSocketModule:
            AF_UNIX = socket.AF_UNIX
            SOCK_STREAM = socket.SOCK_STREAM

            @staticmethod
            def socket(*args, **kwargs):
                return RecordingSocket(*args, **kwargs)

        self.set_devices([{"id": "a", "name": "Phone", "paired": True, "online": True}])
        with unittest.mock.patch.object(self.module, "socket", RecordingSocketModule):
            self.module.flux_call("state", timeout=0.25)
        self.assertGreaterEqual(len(recorded_timeouts), 3)
        self.assertTrue(
            all(0 < t <= 0.25 for t in recorded_timeouts),
            f"connect/sendall/recv timeouts must stay within overall timeout: {recorded_timeouts}",
        )

    def test_device_cache_refreshes_after_ttl_and_clears_on_share_error(self):
        phone = {"id": "device-1", "name": "Phone", "paired": True, "online": True}
        self.set_devices([phone])
        state = {}
        reply, _ = self.module.handle({"op": "targets"}, state)
        self.assertEqual(reply["targets"][0]["id"], "device-1")
        self.server.clear_calls()

        # Within TTL: no extra state call.
        reply, _ = self.module.handle(
            {"op": "send", "target": "device-1", "paths": ["/home/me/a.txt"]}, state
        )
        self.assertEqual(reply["op"], "done")
        self.assertEqual([c["method"] for c in self.server.calls()], ["share.files"])

        # After TTL expires: refreshes state to pick up offline status.
        self.server.clear_calls()
        self.set_devices([dict(phone, online=False)])
        state["devices_at"] -= self.module.DEVICE_CACHE_TTL_SECONDS + 1
        reply, _ = self.module.handle(
            {"op": "send", "target": "device-1", "paths": ["/home/me/a.txt"]}, state
        )
        self.assertIn("is offline", reply["message"])
        self.assertEqual([c["method"] for c in self.server.calls()], ["state", "share.files"])

        # Share error clears cache so the next send refreshes state.
        self.server.clear_calls()
        self.set_devices([phone], share_error={"code": "not_found", "message": "gone"})
        reply, _ = self.module.handle(
            {"op": "send", "target": "device-1", "paths": ["/home/me/a.txt"]}, state
        )
        self.assertEqual(reply["op"], "error")
        self.assertNotIn("devices", state)

    def test_serve_accepts_exact_max_message_with_newline_and_handles_broken_pipe(self):
        # Construct an exact MAX_MESSAGE-byte valid JSON object followed by '\n'.
        prefix = b'{"op":"hello","protocolVersion":1,"pad":"'
        suffix = b'"}'
        pad_len = self.module.MAX_MESSAGE - len(prefix) - len(suffix)
        exact_line = prefix + (b"a" * pad_len) + suffix + b"\n"
        self.assertEqual(len(exact_line), self.module.MAX_MESSAGE + 1)

        out = io.BytesIO()
        self.module.serve(io.BytesIO(exact_line), out)
        self.assertEqual(json.loads(out.getvalue()), {"op": "ready", "protocolVersion": 1})

        # One byte over MAX_MESSAGE (excluding newline) is rejected without reply.
        over_line = prefix + (b"a" * (pad_len + 1)) + suffix + b"\n"
        out_over = io.BytesIO()
        self.module.serve(io.BytesIO(over_line), out_over)
        self.assertEqual(out_over.getvalue(), b"")

        # BrokenPipeError on stdout exits cleanly instead of raising.
        class BrokenPipeStream:
            def write(self, data):
                raise BrokenPipeError()

            def flush(self):
                pass

        self.module.serve(io.BytesIO(b'{"op":"hello","protocolVersion":1}\n'), BrokenPipeStream())

    def test_limit_bytes_handles_lone_surrogates(self):
        cleaned = self.module.limit_bytes("abc\ud800def")
        self.assertEqual(cleaned.encode("utf-8"), b"abc?def")


if __name__ == "__main__":
    unittest.main()
