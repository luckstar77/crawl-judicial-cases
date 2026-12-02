"""司法院 API 轉送函式（AWS 台北 ap-east-2）。

司法院的資料開放平臺與裁判書開放 API 擋境外 IP。主機不在台灣時，同步工作把請求交給這個函式，
由它從台北發出去再把結果傳回（用戶端在 src/judicial/http-lambda-proxy.ts）。

- 只轉送到 ALLOWED_PATHS 列出的主機與路徑，只用 https，不跟隨轉址。
- 不記錄標頭、內容與查詢字串：裡面有司法院帳密與 Token。
- 大檔（每月 RAR 約 260 MB）超過 Lambda 單次回傳 6 MB 的上限，而且司法院不支援 Range，
  所以先存到同區的 S3，再回傳 2 分鐘內有效的下載網址；物件由 bucket 的生命週期規則隔天刪除。

事件格式：
  {"action": "request", "method": "GET" | "POST", "url": "...", "headers": {...}, "body": "..."}
  {"action": "download", "url": "...", "headers": {...}}
回應格式：
  {"ok": true, "status": 200, "body": "..."}
  {"ok": true, "status": 200, "downloadUrl": "...", "bytes": 123}
  {"ok": false, "error": {"kind": "rejected" | "upstream" | "too-large" | "storage", "code": "..."}}
"""
import contextlib
import http.client
import json
import os
import re
import secrets
import signal
import time
import urllib.error
import urllib.parse
import urllib.request

# 主機 → 允許的路徑。以 / 結尾的是路徑開頭，其餘必須完全相同。新增司法院端點時，這裡和用戶端要一起改。
ALLOWED_PATHS = {
    "opendata.judicial.gov.tw": ("/data/api/rest/", "/api/MemberTokens", "/api/FilesetLists/"),
    "data.judicial.gov.tw": ("/jdg/api/",),
}
ALLOWED_METHODS = ("GET", "POST")
ACTIONS = ("request", "download")
FORWARDED_HEADERS = ("accept", "authorization", "content-type")
HTTPS_PORT = 443

MAX_URL_LENGTH = 2048
MAX_REQUEST_BODY_BYTES = 64 * 1024
MAX_TEXT_BYTES = 3 * 1024 * 1024
# Lambda 同步呼叫的回應上限是 6 MB；JSON 跳脫後會變大，所以以序列化後的大小為準
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024
MAX_LOGGED_TARGET_LENGTH = 200

# 單次收發（連線、每次讀取）多久沒有動靜就放棄。要和直接連線的用戶端一樣（src/judicial/http.ts 的
# REQUEST_TIMEOUT_MS，axios 的 timeout 也是算沒有動靜的時間）：司法院忙碌時一筆 JDoc 會超過 30 秒才開始回應，
# 設得比較短，轉送就會比直接連線多出逾時的失敗。
SOCKET_TIMEOUT_SECONDS = 60
# 整個請求的總時間上限，用來擋每隔幾秒才送一點資料的回應。直接連線沒有這個上限，所以要比單次收發的逾時寬，
# 讓快到逾時才開始回應的請求還有時間收完內容。
REQUEST_BUDGET_SECONDS = 120
DOWNLOAD_BUDGET_SECONDS = 270
# 在函式逾時前留時間回傳錯誤，而不是被 Lambda 直接中斷
TIMEOUT_MARGIN_SECONDS = 3

DOWNLOAD_PREFIX = "downloads/"
# 用戶端拿到網址後立刻下載，S3 只在開始下載時檢查期限；期限短，網址外流也很快失效
DOWNLOAD_URL_TTL_SECONDS = 120
DOWNLOAD_KEY_BYTES = 32
BUCKET_ENV = "PROXY_BUCKET"

SUCCESS_STATUS_MIN = 200
SUCCESS_STATUS_MAX = 299

# 可見的 ASCII 字元，不含空白與反斜線：擋掉換行（標頭注入）與各家解析結果不一致的寫法
_URL_CHARACTERS = re.compile(r"^[\x21-\x5b\x5d-\x7e]+$")
_PATH_CHARACTERS = re.compile(r"^[A-Za-z0-9._~/-]+$")
_HEADER_VALUE = re.compile(r"^[\x20-\x7e]*$")


class Rejected(Exception):
    """請求不在允許範圍內；重試也不會成功。"""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class TooLarge(Exception):
    """回應超過大小上限。"""


class StorageError(Exception):
    """S3 存檔或產生下載網址失敗。"""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class BudgetSpent(BaseException):
    """這次請求的時間用完。

    繼承 BaseException：urllib 與 boto3 會把一般的逾時例外接住後重試，那樣時間限制就失效了。
    """


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟隨轉址：3xx 當成一般回應交還給呼叫端，轉址目標不會被連線。"""

    def redirect_request(self, *args, **kwargs):
        return None


# 不讀環境變數裡的 proxy 設定，也不跟隨轉址
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

_s3_client = None


def check_url(url):
    """驗證網址並以允許清單上的主機名稱重組；不符合時丟出 Rejected。"""
    if not isinstance(url, str) or len(url) > MAX_URL_LENGTH or not _URL_CHARACTERS.match(url):
        raise Rejected("invalid-url")
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        raise Rejected("invalid-url") from None
    if parts.scheme != "https":
        raise Rejected("scheme-not-allowed")
    if parts.username is not None or parts.password is not None:
        raise Rejected("userinfo-not-allowed")
    host = parts.hostname or ""
    allowed = ALLOWED_PATHS.get(host)
    if allowed is None:
        raise Rejected("host-not-allowed")
    if port not in (None, HTTPS_PORT):
        raise Rejected("port-not-allowed")
    if not _is_allowed_path(parts.path, allowed):
        raise Rejected("path-not-allowed")
    query = f"?{parts.query}" if parts.query else ""
    return f"https://{host}{parts.path}{query}"


def _is_allowed_path(path, allowed):
    # 不接受 % 編碼、空的路徑段與 . / ..，避免繞過路徑的比對
    if not _PATH_CHARACTERS.match(path):
        return False
    segments = path.split("/")[1:]
    if any(segment in ("", ".", "..") for segment in segments[:-1]) or segments[-1] in (".", ".."):
        return False
    return any(path.startswith(entry) if entry.endswith("/") else path == entry for entry in allowed)


def _forwarded_headers(headers):
    if headers is None:
        return {}
    if not isinstance(headers, dict):
        raise Rejected("invalid-headers")
    forwarded = {}
    for name, value in headers.items():
        lowered = name.lower() if isinstance(name, str) else ""
        if lowered not in FORWARDED_HEADERS:
            continue
        if not isinstance(value, str) or not _HEADER_VALUE.match(value):
            raise Rejected("invalid-headers")
        forwarded[lowered] = value
    return forwarded


def _request_body(method, body):
    if body is None:
        return None
    if method != "POST":
        raise Rejected("body-not-allowed")
    if not isinstance(body, str):
        raise Rejected("invalid-body")
    try:
        encoded = body.encode("utf-8")
    except UnicodeEncodeError:
        # 不成對的代理字元無法編碼成 UTF-8
        raise Rejected("invalid-body") from None
    if len(encoded) > MAX_REQUEST_BODY_BYTES:
        raise Rejected("body-too-large")
    return encoded


def _open(method, url, headers, body, timeout):
    """送出請求；非 2xx（含 3xx）也當成回應傳回，連線失敗才丟出例外。"""
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        return _OPENER.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        return error


def _status(response):
    return response.code if isinstance(response, urllib.error.HTTPError) else response.status


def _is_success(status):
    return SUCCESS_STATUS_MIN <= status <= SUCCESS_STATUS_MAX


def _budget_seconds(context, wanted):
    """這次請求可用的秒數：不超過 wanted，也不超過函式剩餘時間減去緩衝。"""
    remaining = context.get_remaining_time_in_millis() / 1000 - TIMEOUT_MARGIN_SECONDS
    return max(0, min(wanted, remaining))


def _on_alarm(signum, frame):
    raise BudgetSpent()


@contextlib.contextmanager
def _time_limit(seconds):
    """以鬧鐘訊號限制整段操作的總時間。

    urllib 的逾時只管單次收發，擋不住每隔幾秒才送一點資料的回應；訊號能打斷連線、讀取與 S3 上傳。
    Lambda 在主執行緒執行 handler，所以可以設定訊號。
    """
    if seconds <= 0:
        raise BudgetSpent()
    previous = signal.signal(signal.SIGALRM, _on_alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class _BoundedReader:
    """限制總大小的讀取器；記下讀取時的錯誤，讓呼叫端分辨是司法院還是 S3 出的問題。"""

    def __init__(self, response, max_bytes):
        self._response = response
        self._max_bytes = max_bytes
        self.count = 0
        self.failure = None

    def read(self, size=-1):
        try:
            chunk = self._response.read(READ_CHUNK_BYTES if size is None or size < 0 else size)
            self.count += len(chunk)
            if self.count > self._max_bytes:
                raise TooLarge()
            return chunk
        except Exception as error:
            self.failure = error
            raise


def _read_all(reader):
    chunks = []
    while True:
        chunk = reader.read(READ_CHUNK_BYTES)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _request(event, context):
    method = event.get("method")
    if method not in ALLOWED_METHODS:
        raise Rejected("method-not-allowed")
    url = check_url(event.get("url"))
    headers = _forwarded_headers(event.get("headers"))
    body = _request_body(method, event.get("body"))
    with _time_limit(_budget_seconds(context, REQUEST_BUDGET_SECONDS)):
        with _open(method, url, headers, body, SOCKET_TIMEOUT_SECONDS) as response:
            status = _status(response)
            raw = _read_all(_BoundedReader(response, MAX_TEXT_BYTES))
    result = {"ok": True, "status": status, "body": raw.decode("utf-8", errors="replace")}
    # Python 3.12 的 Lambda 以不跳脫非 ASCII 字元的 JSON 回傳；控制字元仍會膨脹成 6 個位元組
    if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > MAX_RESPONSE_BYTES:
        raise TooLarge()
    return result


def _bucket():
    return os.environ[BUCKET_ENV]


def _s3():
    """boto3 用到時才載入：request 動作不需要它，單元測試也不必安裝。"""
    global _s3_client
    if _s3_client is None:
        import boto3
        from botocore.config import Config

        region = os.environ["AWS_REGION"]
        # 2019 年後開放的區域（例如台北）只接受帶區域的網址與 SigV4
        _s3_client = boto3.client(
            "s3",
            region_name=region,
            endpoint_url=f"https://s3.{region}.amazonaws.com",
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        )
    return _s3_client


def _transfer_config():
    from boto3.s3.transfer import TransferConfig

    # 不開執行緒：一次只在記憶體放一個分段，而且上傳留在主執行緒，時間限制的訊號才打斷得了
    return TransferConfig(use_threads=False)


def _download(event, context):
    url = check_url(event.get("url"))
    headers = _forwarded_headers(event.get("headers"))
    with _time_limit(_budget_seconds(context, DOWNLOAD_BUDGET_SECONDS)):
        with _open("GET", url, headers, None, SOCKET_TIMEOUT_SECONDS) as response:
            status = _status(response)
            if not _is_success(status):
                return {"ok": True, "status": status}
            reader = _BoundedReader(response, MAX_DOWNLOAD_BYTES)
            bucket = _bucket()
            key = DOWNLOAD_PREFIX + secrets.token_urlsafe(DOWNLOAD_KEY_BYTES)
            try:
                client = _s3()
                client.upload_fileobj(reader, bucket, key, Config=_transfer_config())
                download_url = client.generate_presigned_url(
                    "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=DOWNLOAD_URL_TTL_SECONDS
                )
            except Exception as error:
                # 讀取司法院回應時出的錯（斷線、超過上限）照原樣回報，其餘才是 S3 的問題
                if reader.failure is not None:
                    raise reader.failure from None
                raise StorageError(_storage_error_code(error)) from error
    return {"ok": True, "status": status, "downloadUrl": download_url, "bytes": reader.count}


def _storage_error_code(error):
    response = getattr(error, "response", None)
    code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
    return f"{type(error).__name__}:{code}" if isinstance(code, str) else type(error).__name__


def _upstream_error_code(error):
    reason = getattr(error, "reason", None)
    return type(reason if isinstance(reason, BaseException) else error).__name__


def _failure(kind, code):
    return {"ok": False, "error": {"kind": kind, "code": code}}


def _safe_target(url):
    """日誌只記主機與路徑。"""
    if not isinstance(url, str):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        return f"{parts.hostname}{parts.path}"[:MAX_LOGGED_TARGET_LENGTH]
    except ValueError:
        return None


def _dispatch(event, context):
    action = event.get("action") if isinstance(event, dict) else None
    if action == "request":
        return _request(event, context)
    if action == "download":
        return _download(event, context)
    raise Rejected("unknown-action")


def _log(event, result, started):
    is_event = isinstance(event, dict)
    action = event.get("action") if is_event else None
    # 呼叫端給的值只記錄固定的幾種與截短後的主機、路徑；json.dumps 預設只輸出 ASCII
    print(
        json.dumps(
            {
                "action": action if action in ACTIONS else "other",
                "target": _safe_target(event.get("url")) if is_event else None,
                "status": result.get("status"),
                "bytes": result.get("bytes"),
                "error": result.get("error"),
                "ms": int((time.monotonic() - started) * 1000),
            }
        )
    )


def lambda_handler(event, context):
    started = time.monotonic()
    try:
        result = _dispatch(event, context)
    except Rejected as error:
        result = _failure("rejected", error.code)
    except TooLarge:
        result = _failure("too-large", "response-too-large")
    except StorageError as error:
        result = _failure("storage", error.code)
    except BudgetSpent:
        result = _failure("upstream", "TimeoutError")
    except (OSError, http.client.HTTPException) as error:
        # 連線失敗、逾時、TLS 錯誤、回應中斷。其他例外是程式錯誤，讓 Lambda 記錄並回報失敗
        result = _failure("upstream", _upstream_error_code(error))
    _log(event, result, started)
    return result
