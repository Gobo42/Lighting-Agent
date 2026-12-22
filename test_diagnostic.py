import contextlib
import io
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import lighting_diagnostic as diag

DEVICE = "testlight123456789"
KEY = "fake-private-key"
IP = "192.168.23.17"


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "credentials" / "light.json"

    def invoke(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = diag.main(list(args))
        for value in (KEY, DEVICE, "sensitive", "UserCodeTest", "otherlight", "sessionToken"):
            self.assertNotIn(value, output.getvalue())
        return status, json.loads(output.getvalue())

    def test_filename_must_not_be_a_directory(self):
        with patch.object(diag, "prompt") as ask:
            for ending in ("/", "//", "/."):
                code, _ = self.invoke("link", "--credentials", str(self.path) + ending)
                self.assertNotEqual(code, 0)
            ask.assert_not_called()

    def test_comparison_handles_hidden_values(self):
        diag.save(self.path, DEVICE, KEY)
        with patch.object(diag, "pause") as pause, patch.object(diag.tinytuya, "Device") as factory:
            dev = factory.return_value
            dev.status.side_effect = [
                {"dps":{"20":True,"21":"sensitive","22":80,"23":50}},
                {"dps":{"20":True,"21":KEY,"22":500,"24":"sensitive"}}]
            code, data = self.invoke("status", IP, "--credentials", str(self.path), "--compare")
            self.assertEqual(code, 0)
            self.assertEqual(data["changed"], ["21","22","23","24"])
            self.assertEqual(data["dps"]["21"], "<str>")
            self.assertEqual(data["dps"]["22"], 500)
            self.assertEqual([call[0] for call in dev.method_calls], ["status","close"]*2)
            pause.assert_called_once()
            self.assertEqual(factory.call_args_list[0], factory.call_args_list[1])

    def test_sdk_constructor_without_network(self):
        diag.save(self.path, DEVICE, KEY)
        with patch.object(diag.tinytuya.Device, "status", return_value={"dps":{"20":True}}), \
             patch.object(diag.socket, "socket") as sock:
            code, _ = self.invoke("status", IP, "--credentials", str(self.path))
            self.assertEqual(code, 0)
            sock.assert_not_called()

    def test_narrow_connectivity_check(self):
        with patch.object(diag.socket, "create_connection") as connect:
            with self.assertRaises(SystemExit):
                self.invoke("probe", IP)
            for port in ("0", "-1", "65536"):
                self.assertNotEqual(self.invoke("probe", IP, "--port", port)[0], 0)
            for bad in ("0.0.0.0", "example.com", "1.1.1.1", "192.168.0.0/24", "127.0.0.1"):
                self.assertNotEqual(self.invoke("probe", bad, "--port", "16668")[0], 0)
            connect.assert_not_called()
            code, data = self.invoke("probe", IP, "--port", "16668")
            self.assertEqual(code, 0)
            self.assertEqual(data["tcp_16668"], "reachable")
            self.assertEqual(connect.call_args.args[0], (IP, 16668))
            connect.return_value.__enter__.return_value.sendall.assert_not_called()
            connect.side_effect = TimeoutError("sensitive")
            self.assertNotEqual(self.invoke("probe", IP, "--port", "16668")[0], 0)

    def test_credential_boundaries(self):
        diag.save(self.path, DEVICE, KEY)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        before = self.path.read_bytes()
        with self.assertRaises((diag.Failure, FileExistsError)):
            diag.save(self.path, DEVICE, "other-key-123456")
        self.assertEqual(self.path.read_bytes(), before)
        alias = self.path.with_suffix(".link")
        alias.symlink_to(self.path)
        via_dir = self.path.parents[1] / "shortcut"
        via_dir.symlink_to(self.path.parent)
        with patch.object(diag.tinytuya, "Device") as device:
            for path in [alias, via_dir / self.path.name]:
                self.assertNotEqual(self.invoke("status", IP, "--credentials", str(path))[0], 0)
            self.path.chmod(0o640)
            self.assertNotEqual(self.invoke("status", IP, "--credentials", str(self.path))[0], 0)
            device.assert_not_called()

    def test_status_exposes_only_numeric_dps_and_types(self):
        diag.save(self.path, DEVICE, KEY)
        with patch.object(diag.tinytuya, "Device") as factory:
            dev = factory.return_value
            dev.status.side_effect = [{"Error":"sensitive","Err":"904"},
                {"devId":DEVICE, "dps":{"20":True,"21":"sensitive","22":530,"23":310,"99":{"value":KEY}}}]
            code, data = self.invoke("status", IP, "--credentials", str(self.path))
            self.assertEqual(code, 0)
            self.assertEqual(data["dps"], {"20":True,"21":"<str>","22":530,"23":310,"99":"<dict>"})
            self.assertEqual([c[0] for c in dev.method_calls], ["status","close","status","close"])
            self.assertEqual(len(factory.call_args_list), 2)

    def test_wrong_device_or_invalid_reply_fails_closed(self):
        diag.save(self.path, DEVICE, KEY)
        with patch.object(diag.tinytuya, "Device") as factory:
            for reply in (None, {"dps":{}}, {"devId":"otherlight","dps":{"1":True}},
                          {"dps":{"sensitive":"bad"}}, {"Err":"904","Payload":KEY}):
                factory.return_value.status.return_value = reply
                code, _ = self.invoke("status", IP, "--version", "3.4", "--credentials", str(self.path))
                self.assertNotEqual(code, 0)

    def test_account_flow_scoped_to_selected_device(self):
        with patch.object(diag, "prompt", side_effect=[DEVICE, "UserCodeTest"]), \
             patch.object(diag, "show_qr"), patch.object(diag, "LoginControl") as login, \
             patch.object(diag, "CustomerApi") as api:
            login.return_value.qr_code.return_value = {"success":True, "result":{"qrcode":"sessionToken"}}
            login.return_value.login_result.return_value = True, {
                "endpoint":"https://apigw.iotbing.com", "access_token":"sessionToken",
                "refresh_token":"sensitive","t":100,"expire_time":5000}
            api.return_value.get.side_effect = [
                {"success":True,"result":[{"id":DEVICE,"local_key":KEY,"name":"sensitive"}]},
                {"success":True,"result":{"functions":[{"code":"bright_value_v2"},{"code":"sensitive"}]}},
                {"success":True,"result":{"dpStatusRelationDTOS":[{"dpId":22,"statusCode":"bright_value_v2"}]}}]
            code, data = self.invoke("link", "--credentials", str(self.path))
            self.assertEqual(code, 0)
            self.assertEqual(data["mapping"], {"22":"bright_value_v2"})
            self.assertEqual(api.return_value.get.call_args_list[0].args[1], {"devIds":DEVICE})
            self.assertEqual(json.loads(self.path.read_text()), {"device_id":DEVICE,"local_key":KEY})

    def test_no_key_saved_on_wrong_identity_or_rejected_account(self):
        with patch.object(diag, "prompt", side_effect=[DEVICE, "UserCodeTest"]*2), \
             patch.object(diag, "show_qr"), patch.object(diag, "LoginControl") as login, \
             patch.object(diag, "CustomerApi") as api:
            login.return_value.qr_code.side_effect = [
                {"success":False,"msg":"sensitive","code":1010},
                {"success":True,"result":{"qrcode":"sessionToken"}}]
            login.return_value.login_result.return_value = True, {
                "endpoint":"https://apigw.iotbing.com", "access_token":"sessionToken",
                "refresh_token":"sensitive","t":100,"expire_time":5000}
            api.return_value.get.return_value = {"success":True,"result":[{"id":"otherlight","local_key":KEY}]}
            for _ in range(2):
                self.assertNotEqual(self.invoke("link","--credentials",str(self.path))[0],0)
                self.assertFalse(self.path.exists())
