"""HTTP 連線: 每個執行緒重用自己的連線，並可從主執行緒立即中止。"""
import base64
import gzip
import http.client
import re
import socket
import ssl
import threading
import urllib.parse
import urllib.request
import zlib

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
GONE = {403, 404, 410}                 # 伺服器明確表示拿不到，應換下一個候選
RANGE_REJECTED = {400, 405, 416, 501}  # 可能是不支援 Range，改用一般 GET 再試
CHUNK = 256 * 1024
MAX_REDIRECTS = 5


class NetworkError(Exception):
    """連線層級的失敗 (逾時、斷線、內容不完整)，可以重試。"""


class HttpStatusError(Exception):
    def __init__(self, status):
        self.status = status
        hint = "，網址可能已過期、影片已刪除或需要權限" if status in GONE else ""
        super().__init__(f"伺服器回傳 HTTP {status}{hint}")


def decompress(body, encoding):
    encoding = (encoding or "").lower()
    if "gzip" in encoding:
        return gzip.decompress(body)
    if "deflate" in encoding:
        try:
            return zlib.decompress(body)                    # 帶 zlib 標頭 (多數伺服器)
        except zlib.error:
            return zlib.decompress(body, -zlib.MAX_WBITS)   # 純 deflate
    return body


class Client:
    def __init__(self, timeout=20):
        self.timeout = timeout
        self._local = threading.local()
        self._lock = threading.Lock()
        self._sockets = set()
        self._ssl = ssl.create_default_context()
        self._proxies = urllib.request.getproxies()

    # ---- 連線管理 ----
    def _connect(self, scheme, host):
        proxy = self._proxies.get(scheme)
        if proxy and urllib.request.proxy_bypass(host.rsplit(":", 1)[0]):
            proxy = None
        target = host
        if proxy:
            parsed = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
            target = parsed.netloc.rsplit("@", 1)[-1]
        if scheme == "https":
            conn = http.client.HTTPSConnection(target, timeout=self.timeout, context=self._ssl)
        else:
            conn = http.client.HTTPConnection(target, timeout=self.timeout)
        if proxy:
            headers = {}
            if parsed.username:
                login = f"{urllib.parse.unquote(parsed.username)}:{urllib.parse.unquote(parsed.password or '')}"
                headers["Proxy-Authorization"] = "Basic " + base64.b64encode(login.encode()).decode()
            conn.set_tunnel(host, headers=headers)
        conn.connect()
        with self._lock:
            self._sockets.add(conn.sock)
        conn.tracked_socket = conn.sock
        return conn

    def _drop(self, key):
        conn = self._local.pool.pop(key, None)
        if conn:
            with self._lock:
                self._sockets.discard(conn.tracked_socket)
            conn.close()

    def abort(self):
        """切斷所有進行中的連線，讓卡在讀取的執行緒立刻醒來。之後仍可繼續使用。"""
        with self._lock:
            sockets = list(self._sockets)
        for sock in sockets:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)   # 略過 TLS 收尾，直接斷線
            except OSError:
                pass

    def close(self):
        """關閉全部連線。之後若再使用會自動重新連線。"""
        with self._lock:
            sockets, self._sockets = self._sockets, set()
        for sock in sockets:
            sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _request(self, url, headers, body=None):
        """送出請求並跟隨轉址。回傳 (response, 最終網址, 連線 key)。"""
        if not hasattr(self._local, "pool"):
            self._local.pool = {}
        for _ in range(MAX_REDIRECTS + 1):
            parts = urllib.parse.urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.netloc:
                raise NetworkError(f"不支援的網址: {url[:80]}")
            key = (parts.scheme, parts.netloc)
            path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
            for fresh in (False, True):
                reused = key in self._local.pool
                try:
                    if not reused:
                        self._local.pool[key] = self._connect(*key)
                    conn = self._local.pool[key]
                    conn.request("POST" if body is not None else "GET", path, body=body,
                                 headers={"User-Agent": USER_AGENT, **headers})
                    response = conn.getresponse()
                    break
                except (OSError, http.client.HTTPException, ValueError, AttributeError) as error:
                    self._drop(key)
                    # 重用的連線可能早已被伺服器關閉，換新連線再試一次；新連線也失敗才算真的失敗
                    if fresh or not reused:
                        raise NetworkError(f"連線失敗: {error}") from error
            location = response.getheader("Location")
            if response.status in (301, 302, 303, 307, 308) and location:
                self._finish(response, key)
                url = urllib.parse.urljoin(url, location)
                continue
            return response, url, key
        raise NetworkError("轉址次數過多")

    def _finish(self, response, key):
        """讀完小量剩餘內容以重用連線；內容太大就直接斷線。"""
        try:
            if response.length is not None and response.length <= CHUNK:
                response.read()
            if not response.isclosed():
                self._drop(key)
        except (OSError, http.client.HTTPException, ValueError, AttributeError):
            self._drop(key)

    # ---- 對外功能 ----
    def get(self, url, headers=None, body=None):
        """抓取小檔案。回傳 (內容, 最終網址)；非 2xx 丟出 HttpStatusError。"""
        headers = dict(headers or {})
        if not any(name.lower() == "accept-encoding" for name in headers):
            headers["Accept-Encoding"] = "identity"
        response, final_url, key = self._request(url, headers, body)
        try:
            data = response.read()
        except (OSError, http.client.HTTPException, ValueError, AttributeError) as error:
            self._drop(key)
            raise NetworkError(f"讀取中斷: {error}") from error
        if not 200 <= response.status < 300:
            raise HttpStatusError(response.status)
        return decompress(data, response.getheader("Content-Encoding")), final_url

    def probe(self, url):
        """只取 1 byte，確認檔案是否存在。回傳 (狀態碼, 檔案大小或 0)。"""
        for headers in ({"Range": "bytes=0-0"}, {}):
            response, _, key = self._request(url, {"Accept-Encoding": "identity", **headers})
            status = response.status
            size = 0
            if status == 206:
                match = re.search(r"/(\d+)$", response.getheader("Content-Range") or "")
                size = int(match[1]) if match else 0
            elif status == 200:
                size = response.length or 0
            self._finish(response, key)
            if status not in RANGE_REJECTED:
                break
        return status, size

    def download(self, url, write, stopped):
        """串流下載，每收到一塊就呼叫 write(bytes)。回傳狀態碼 (只有 200 會寫入)。"""
        response, _, key = self._request(url, {"Accept-Encoding": "identity"})
        if response.status != 200:
            self._finish(response, key)
            return response.status
        expected, received = response.length, 0
        done = False
        try:
            while True:
                if stopped():
                    raise NetworkError("已中止")
                try:
                    block = response.read1(CHUNK)
                except (OSError, http.client.HTTPException, ValueError, AttributeError) as error:
                    raise NetworkError(f"下載中斷: {error}") from error
                if not block:
                    break
                received += len(block)
                write(block)
            if received == 0 or (expected is not None and received != expected):
                raise NetworkError(f"內容不完整 ({received}/{expected})")
            done = True
        finally:
            if not done:
                self._drop(key)
        return 200
