"""轉送函式的單元測試（只用標準函式庫，不連外網、不需要 boto3）。

    python3 -m unittest discover -b -s proxy-lambda -p 'test_*.py'
"""
import http.server
import io
import json
import pathlib
import re
import signal
import threading
import time
import unittest
from unittest import mock

import lambda_function as proxy

RESOURCES_URL = "https://opendata.judicial.gov.tw/data/api/rest/categories/051/resources"
FILE_URL = "https://opendata.judicial.gov.tw/api/FilesetLists/123/file"
JDOC_URL = "https://data.judicial.gov.tw/jdg/api/JDoc"


class FakeContext:
    def __init__(self, remaining_ms=300_000):
        self.remaining_ms = remaining_ms

    def get_remaining_time_in_millis(self):
        return self.remaining_ms


class FakeResponse(io.BytesIO):
    def __init__(self, status, body=b""):
        super().__init__(body)
        self.status = status


class FakeS3:
    def __init__(self):
        self.uploads = []
        self.presigned = []

    def upload_fileobj(self, fileobj, bucket, key, Config=None):
        chunks = []
        while True:
            chunk = fileobj.read(1024)
            if not chunk:
                break
            chunks.append(chunk)
        self.uploads.append((bucket, key, b"".join(chunks)))

    def generate_presigned_url(self, operation, Params=None, ExpiresIn=None):
        self.presigned.append((operation, Params, ExpiresIn))
        return f"https://s3.example/{Params['Key']}?X-Amz-Signature=signed"


def invoke(event, context=None):
    return proxy.lambda_handler(event, context or FakeContext())


class CheckUrlTest(unittest.TestCase):
    def test_allows_the_judicial_endpoints_the_crawler_uses(self):
        for url in (
            RESOURCES_URL,
            "https://opendata.judicial.gov.tw/api/MemberTokens",
            FILE_URL,
            "https://data.judicial.gov.tw/jdg/api/Auth",
            "https://data.judicial.gov.tw/jdg/api/JList",
            JDOC_URL,
            "https://OPENDATA.judicial.gov.tw:443/api/FilesetLists/9/file",
        ):
            with self.subTest(url=url):
                self.assertTrue(proxy.check_url(url).startswith("https://"))

    def test_rebuilds_the_url_from_the_allowlisted_host(self):
        self.assertEqual(
            proxy.check_url("https://OPENDATA.judicial.gov.tw:443/api/FilesetLists/9/file?x=1#frag"),
            "https://opendata.judicial.gov.tw/api/FilesetLists/9/file?x=1",
        )

    def test_rejects_everything_else(self):
        cases = {
            "http://opendata.judicial.gov.tw/api/MemberTokens": "scheme-not-allowed",
            "file:///etc/passwd": "scheme-not-allowed",
            "https://example.com/api/MemberTokens": "host-not-allowed",
            "https://opendata.judicial.gov.tw.evil.example/api/MemberTokens": "host-not-allowed",
            "https://evil-opendata.judicial.gov.tw/api/MemberTokens": "host-not-allowed",
            "https://opendata.judicial.gov.tw./api/MemberTokens": "host-not-allowed",
            "https://169.254.169.254/latest/meta-data/": "host-not-allowed",
            "https://127.0.0.1/api/MemberTokens": "host-not-allowed",
            "https://[::1]/api/MemberTokens": "host-not-allowed",
            "https://2130706433/api/MemberTokens": "host-not-allowed",
            "https://opendata.judicial.gov.tw@evil.example/api/MemberTokens": "userinfo-not-allowed",
            "https://user:pw@opendata.judicial.gov.tw/api/MemberTokens": "userinfo-not-allowed",
            "https://opendata.judicial.gov.tw:8443/api/MemberTokens": "port-not-allowed",
            "https://opendata.judicial.gov.tw/": "path-not-allowed",
            "https://opendata.judicial.gov.tw/admin": "path-not-allowed",
            "https://data.judicial.gov.tw/api/MemberTokens": "path-not-allowed",
            "https://opendata.judicial.gov.tw/api/MemberTokensEvil": "path-not-allowed",
            "https://opendata.judicial.gov.tw/api/MemberTokens.json": "path-not-allowed",
            "https://opendata.judicial.gov.tw/api/MemberTokens/extra": "path-not-allowed",
            "https://opendata.judicial.gov.tw/api/FilesetLists/../../admin": "path-not-allowed",
            "https://opendata.judicial.gov.tw/api/FilesetLists/%2e%2e/%2e%2e/admin": "path-not-allowed",
            "https://opendata.judicial.gov.tw/api/FilesetLists/%252e%252e/admin": "path-not-allowed",
            "https://opendata.judicial.gov.tw/api/FilesetLists//9/file": "path-not-allowed",
            "https://opendata.judicial.gov.tw\\@evil.example/api/MemberTokens": "invalid-url",
            "https://opendata.judicial.gov.tw/api/Member Tokens": "invalid-url",
            "https://opendata.judicial.gov.tw/api/MemberTokens\r\nHost: evil.example": "invalid-url",
            "https://opendata.judicial.gov.tw:port/api/MemberTokens": "invalid-url",
            "": "invalid-url",
            "https://opendata.judicial.gov.tw/api/FilesetLists/" + "9" * 3000: "invalid-url",
        }
        for url, code in cases.items():
            with self.subTest(url=url):
                with self.assertRaises(proxy.Rejected) as caught:
                    proxy.check_url(url)
                self.assertEqual(caught.exception.code, code)

    def test_rejects_non_string_urls(self):
        for url in (None, 123, ["https://opendata.judicial.gov.tw/api/MemberTokens"]):
            with self.subTest(url=url):
                with self.assertRaises(proxy.Rejected):
                    proxy.check_url(url)


class RequestActionTest(unittest.TestCase):
    def test_forwards_a_post_and_returns_status_and_body(self):
        with mock.patch.object(proxy, "_open", return_value=FakeResponse(200, '{"Token":"t"}'.encode())) as opened:
            result = invoke(
                {
                    "action": "request",
                    "method": "POST",
                    "url": "https://data.judicial.gov.tw/jdg/api/Auth",
                    "headers": {"Content-Type": "application/json"},
                    "body": '{"user":"u","password":"p"}',
                }
            )

        self.assertEqual(result, {"ok": True, "status": 200, "body": '{"Token":"t"}'})
        method, url, headers, body, _timeout = opened.call_args.args
        self.assertEqual((method, url), ("POST", "https://data.judicial.gov.tw/jdg/api/Auth"))
        self.assertEqual(headers, {"content-type": "application/json"})
        self.assertEqual(body, b'{"user":"u","password":"p"}')

    def test_forwards_only_allowlisted_headers(self):
        with mock.patch.object(proxy, "_open", return_value=FakeResponse(200, b"[]")) as opened:
            invoke(
                {
                    "action": "request",
                    "method": "GET",
                    "url": RESOURCES_URL,
                    "headers": {
                        "Authorization": "Bearer abc",
                        "Accept": "application/json",
                        "Host": "evil.example",
                        "Cookie": "a=b",
                        "X-Forwarded-For": "1.2.3.4",
                        "Range": "bytes=0-1",
                    },
                }
            )

        self.assertEqual(
            opened.call_args.args[2], {"authorization": "Bearer abc", "accept": "application/json"}
        )

    def test_returns_non_2xx_responses_without_failing(self):
        with mock.patch.object(proxy, "_open", return_value=FakeResponse(503, b"busy")):
            result = invoke({"action": "request", "method": "GET", "url": RESOURCES_URL})

        self.assertEqual(result, {"ok": True, "status": 503, "body": "busy"})

    def test_keeps_chinese_text_intact(self):
        body = '{"error":"查無資料"}'.encode("utf-8")
        with mock.patch.object(proxy, "_open", return_value=FakeResponse(200, body)):
            result = invoke({"action": "request", "method": "POST", "url": JDOC_URL, "body": "{}"})

        self.assertEqual(result["body"], '{"error":"查無資料"}')

    def test_rejects_bad_requests_without_calling_upstream(self):
        cases = [
            ({"action": "request", "method": "GET", "url": "https://example.com/"}, "host-not-allowed"),
            ({"action": "request", "method": "PUT", "url": RESOURCES_URL}, "method-not-allowed"),
            ({"action": "request", "method": "DELETE", "url": RESOURCES_URL}, "method-not-allowed"),
            ({"action": "request", "url": RESOURCES_URL}, "method-not-allowed"),
            ({"action": "request", "method": "GET", "url": RESOURCES_URL, "body": "x"}, "body-not-allowed"),
            ({"action": "request", "method": "POST", "url": JDOC_URL, "body": {"a": 1}}, "invalid-body"),
            ({"action": "request", "method": "POST", "url": JDOC_URL, "body": "x" * 70_000}, "body-too-large"),
            ({"action": "request", "method": "POST", "url": JDOC_URL, "body": "\ud800"}, "invalid-body"),
            ({"action": "\ud800"}, "unknown-action"),
            ({"action": "request", "method": "GET", "url": RESOURCES_URL, "headers": ["a"]}, "invalid-headers"),
            (
                {"action": "request", "method": "GET", "url": RESOURCES_URL, "headers": {"Accept": "a\r\nHost: x"}},
                "invalid-headers",
            ),
            ({"action": "request", "method": "GET", "url": RESOURCES_URL, "headers": {"Accept": 1}}, "invalid-headers"),
            ({"action": "exec", "url": RESOURCES_URL}, "unknown-action"),
            ({}, "unknown-action"),
            ("not-an-object", "unknown-action"),
        ]
        for event, code in cases:
            with self.subTest(code=code, event=str(event)[:60]):
                with mock.patch.object(proxy, "_open") as opened:
                    result = invoke(event)
                self.assertEqual(result, {"ok": False, "error": {"kind": "rejected", "code": code}})
                opened.assert_not_called()

    def test_reports_connection_failures_as_upstream_errors_without_details(self):
        failure = TimeoutError("timed out talking to https://data.judicial.gov.tw with Bearer secret-token")
        with mock.patch.object(proxy, "_open", side_effect=failure):
            result = invoke({"action": "request", "method": "POST", "url": JDOC_URL, "body": '{"token":"secret-token"}'})

        self.assertEqual(result, {"ok": False, "error": {"kind": "upstream", "code": "TimeoutError"}})
        self.assertNotIn("secret", json.dumps(result))

    def test_reports_an_oversized_response(self):
        with mock.patch.object(proxy, "MAX_TEXT_BYTES", 10), mock.patch.object(
            proxy, "_open", return_value=FakeResponse(200, b"x" * 11)
        ):
            result = invoke({"action": "request", "method": "GET", "url": RESOURCES_URL})

        self.assertEqual(result, {"ok": False, "error": {"kind": "too-large", "code": "response-too-large"}})

    def test_reports_a_response_that_would_exceed_the_lambda_payload_limit(self):
        # 控制字元在 JSON 裡會變成 6 個位元組：原始內容沒超過上限，序列化後卻超過
        with mock.patch.object(proxy, "MAX_RESPONSE_BYTES", 200), mock.patch.object(
            proxy, "_open", return_value=FakeResponse(200, b"\x01" * 100)
        ):
            result = invoke({"action": "request", "method": "GET", "url": RESOURCES_URL})

        self.assertEqual(result, {"ok": False, "error": {"kind": "too-large", "code": "response-too-large"}})

    def test_lets_programming_errors_surface(self):
        with mock.patch.object(proxy, "_open", side_effect=KeyError("bug")):
            with self.assertRaises(KeyError):
                invoke({"action": "request", "method": "GET", "url": RESOURCES_URL})

    def test_logs_no_headers_bodies_or_query_strings(self):
        with mock.patch.object(proxy, "_open", return_value=FakeResponse(200, b"response-secret")), mock.patch(
            "builtins.print"
        ) as printed:
            invoke(
                {
                    "action": "request",
                    "method": "POST",
                    "url": JDOC_URL + "?q=query-secret",
                    "headers": {"Authorization": "Bearer header-secret"},
                    "body": '{"token":"body-secret"}',
                }
            )

        logged = " ".join(str(call) for call in printed.call_args_list)
        self.assertIn("/jdg/api/JDoc", logged)
        self.assertNotIn("secret", logged)


    def test_logs_a_fixed_label_instead_of_an_unknown_action(self):
        with mock.patch("builtins.print") as printed:
            invoke({"action": "A" * 5000, "url": RESOURCES_URL})

        logged = " ".join(str(call) for call in printed.call_args_list)
        self.assertIn('"action": "other"', logged)
        self.assertLess(len(logged), 500)


class DownloadActionTest(unittest.TestCase):
    def setUp(self):
        self.s3 = FakeS3()
        patches = [
            mock.patch.object(proxy, "_s3", return_value=self.s3),
            mock.patch.object(proxy, "_bucket", return_value="proxy-bucket"),
            mock.patch.object(proxy, "_transfer_config", return_value=None),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_stores_the_file_and_returns_a_short_lived_url(self):
        content = b"RAR-bytes" * 1000
        with mock.patch.object(proxy, "_open", return_value=FakeResponse(200, content)) as opened:
            result = invoke({"action": "download", "url": FILE_URL, "headers": {"Authorization": "Bearer t"}})

        self.assertEqual(opened.call_args.args[:4], ("GET", FILE_URL, {"authorization": "Bearer t"}, None))
        bucket, key, stored = self.s3.uploads[0]
        self.assertEqual((bucket, stored), ("proxy-bucket", content))
        self.assertTrue(key.startswith("downloads/"))
        self.assertEqual(self.s3.presigned, [("get_object", {"Bucket": "proxy-bucket", "Key": key}, 120)])
        self.assertEqual(
            result,
            {
                "ok": True,
                "status": 200,
                "downloadUrl": f"https://s3.example/{key}?X-Amz-Signature=signed",
                "bytes": len(content),
            },
        )

    def test_uses_a_fresh_unguessable_key_for_every_download(self):
        for _ in range(2):
            with mock.patch.object(proxy, "_open", return_value=FakeResponse(200, b"x")):
                invoke({"action": "download", "url": FILE_URL})

        keys = [key for _bucket, key, _stored in self.s3.uploads]
        self.assertEqual(len(set(keys)), 2)
        self.assertTrue(all(len(key) >= len("downloads/") + 32 for key in keys))

    def test_returns_the_status_without_storing_a_failed_download(self):
        with mock.patch.object(proxy, "_open", return_value=FakeResponse(401, b"denied")):
            result = invoke({"action": "download", "url": FILE_URL})

        self.assertEqual(result, {"ok": True, "status": 401})
        self.assertEqual(self.s3.uploads, [])

    def test_stops_a_download_that_exceeds_the_size_cap(self):
        with mock.patch.object(proxy, "MAX_DOWNLOAD_BYTES", 2000), mock.patch.object(
            proxy, "_open", return_value=FakeResponse(200, b"x" * 5000)
        ):
            result = invoke({"action": "download", "url": FILE_URL})

        self.assertEqual(result, {"ok": False, "error": {"kind": "too-large", "code": "response-too-large"}})
        self.assertEqual(self.s3.presigned, [])

    def test_reports_storage_failures_without_details(self):
        self.s3.upload_fileobj = mock.Mock(side_effect=RuntimeError("AccessDenied for arn:aws:s3:::proxy-bucket"))
        with mock.patch.object(proxy, "_open", return_value=FakeResponse(200, b"x")):
            result = invoke({"action": "download", "url": FILE_URL})

        self.assertEqual(result, {"ok": False, "error": {"kind": "storage", "code": "RuntimeError"}})

    def test_rejects_urls_outside_the_allowlist(self):
        with mock.patch.object(proxy, "_open") as opened:
            result = invoke({"action": "download", "url": "https://example.com/file.rar"})

        self.assertEqual(result, {"ok": False, "error": {"kind": "rejected", "code": "host-not-allowed"}})
        opened.assert_not_called()

    def test_does_not_log_the_download_url(self):
        with mock.patch.object(proxy, "_open", return_value=FakeResponse(200, b"x")), mock.patch(
            "builtins.print"
        ) as printed:
            invoke({"action": "download", "url": FILE_URL})

        self.assertNotIn("X-Amz-Signature", " ".join(str(call) for call in printed.call_args_list))


DIRECT_CLIENT_SOURCE = pathlib.Path(__file__).resolve().parent.parent / "src" / "judicial" / "http.ts"


def direct_request_timeout_seconds():
    """直接連線的用戶端（src/judicial/http.ts）一般請求的逾時秒數。"""
    source = DIRECT_CLIENT_SOURCE.read_text(encoding="utf-8")
    milliseconds = re.search(r"^const REQUEST_TIMEOUT_MS = ([\d_]+);$", source, re.MULTILINE).group(1)
    return int(milliseconds.replace("_", "")) / 1000


class TimeLimitTest(unittest.TestCase):
    def test_cuts_off_an_upstream_that_never_answers(self):
        started = time.monotonic()
        with mock.patch.object(proxy, "_open", side_effect=lambda *args: time.sleep(5)):
            # 函式剩 3.3 秒，扣掉保留的緩衝後只給 0.3 秒
            result = invoke({"action": "request", "method": "GET", "url": RESOURCES_URL}, FakeContext(remaining_ms=3_300))

        self.assertEqual(result, {"ok": False, "error": {"kind": "upstream", "code": "TimeoutError"}})
        self.assertLess(time.monotonic() - started, 2)

    def test_cuts_off_a_download_stuck_in_storage(self):
        s3 = FakeS3()
        s3.upload_fileobj = lambda *args, **kwargs: time.sleep(5)
        started = time.monotonic()
        with mock.patch.object(proxy, "_s3", return_value=s3), mock.patch.object(
            proxy, "_bucket", return_value="proxy-bucket"
        ), mock.patch.object(proxy, "_transfer_config", return_value=None), mock.patch.object(
            proxy, "_open", return_value=FakeResponse(200, b"x")
        ):
            result = invoke({"action": "download", "url": FILE_URL}, FakeContext(remaining_ms=3_300))

        self.assertEqual(result, {"ok": False, "error": {"kind": "upstream", "code": "TimeoutError"}})
        self.assertLess(time.monotonic() - started, 2)

    def test_does_not_call_upstream_when_no_time_is_left(self):
        with mock.patch.object(proxy, "_open") as opened:
            result = invoke({"action": "request", "method": "GET", "url": RESOURCES_URL}, FakeContext(remaining_ms=1_000))

        self.assertEqual(result, {"ok": False, "error": {"kind": "upstream", "code": "TimeoutError"}})
        opened.assert_not_called()

    def test_clears_the_alarm_after_a_normal_request(self):
        previous = signal.getsignal(signal.SIGALRM)
        with mock.patch.object(proxy, "_open", return_value=FakeResponse(200, b"[]")):
            invoke({"action": "request", "method": "GET", "url": RESOURCES_URL})

        self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0], 0)
        self.assertIs(signal.getsignal(signal.SIGALRM), previous)

    def test_waits_for_a_slow_answer_as_long_as_a_direct_connection_would(self):
        # 直接連線的逾時（axios 的 timeout）是「連線多久沒有動靜就放棄」，沒有總時間上限。
        # 轉送函式單次收發的逾時要一樣長；總時間限制只用來擋慢慢滴資料的回應，必須比它寬，
        # 否則司法院忙碌時，快到逾時才開始回應的請求經轉送會失敗、直接連線卻會成功。
        direct_seconds = direct_request_timeout_seconds()
        with mock.patch.object(proxy, "_open", return_value=FakeResponse(200, b"[]")) as opened:
            invoke({"action": "request", "method": "GET", "url": RESOURCES_URL})

        self.assertEqual(opened.call_args.args[4], direct_seconds)
        self.assertGreater(proxy.REQUEST_BUDGET_SECONDS, direct_seconds)

    def test_leaves_a_margin_before_the_function_timeout(self):
        # 剩 5 秒時，可用的時間不超過 5 秒減去保留的緩衝
        budget = proxy._budget_seconds(FakeContext(remaining_ms=5_000), 60)
        self.assertLessEqual(budget, 5 - proxy.TIMEOUT_MARGIN_SECONDS)
        self.assertEqual(proxy._budget_seconds(FakeContext(remaining_ms=300_000), 60), 60)
        self.assertEqual(proxy._budget_seconds(FakeContext(remaining_ms=1_000), 60), 0)


class OpenTest(unittest.TestCase):
    """以本機 HTTP 伺服器驗證連線設定：不跟隨轉址、非 2xx 仍回傳狀態碼。"""

    @classmethod
    def setUpClass(cls):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{cls.port}/secret")
                    self.end_headers()
                    return
                if self.path == "/drip":
                    self.send_response(200)
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    try:
                        for _ in range(40):
                            self.wfile.write(b"x")
                            self.wfile.flush()
                            time.sleep(0.2)
                    except OSError:
                        pass
                    return
                if self.path == "/missing":
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"nope")
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"secret" if self.path == "/secret" else b"hello")

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(self.headers.get("Content-Type", "").encode() + b"|" + body)

            def log_message(self, *args):
                pass

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def test_does_not_follow_redirects(self):
        with proxy._open("GET", self.url("/redirect"), {}, None, 5) as response:
            self.assertEqual(proxy._status(response), 302)
            self.assertNotIn(b"secret", response.read())

    def test_returns_error_statuses_as_responses(self):
        with proxy._open("GET", self.url("/missing"), {}, None, 5) as response:
            self.assertEqual((proxy._status(response), response.read()), (404, b"nope"))

    def test_sends_the_method_headers_and_body(self):
        with proxy._open("POST", self.url("/echo"), {"content-type": "application/json"}, b'{"a":1}', 5) as response:
            self.assertEqual((proxy._status(response), response.read()), (200, b'application/json|{"a":1}'))

    def test_time_limit_stops_a_response_that_drips_slower_than_the_socket_timeout(self):
        # 每次收發都在 socket 逾時（5 秒）內，只有總時間限制擋得住
        started = time.monotonic()
        with self.assertRaises(proxy.BudgetSpent):
            with proxy._time_limit(0.5):
                with proxy._open("GET", self.url("/drip"), {}, None, 5) as response:
                    proxy._read_all(proxy._BoundedReader(response, 10_000))

        self.assertLess(time.monotonic() - started, 3)

    def test_raises_for_a_closed_port(self):
        closed = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
        port = closed.server_address[1]
        closed.server_close()

        with self.assertRaises(OSError):
            proxy._open("GET", f"http://127.0.0.1:{port}/", {}, None, 5)


if __name__ == "__main__":
    unittest.main()
