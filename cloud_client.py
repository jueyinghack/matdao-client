#!/usr/bin/env python3
"""
薄客户端云端对接模块（指向 124.220.209.24:8788）
核心防逆向设计：
  - 客户端不包含 vec_hold 决策代码，也不包含 proto/ 协议文件
  - 每次启动通过 /api/activate 校验卡密，在内存中动态接收 Protobuf 描述符与命令号
  - 实盘每手通过 /api/decide 向服务器请求留牌结果（TCP Keep-Alive 长连接复用）
"""
import asyncio
import base64
import hashlib
import http.client
import inspect
import json
import os
import ssl
import sys
import threading
import urllib.parse
import urllib.request
import uuid

import websockets
try:
    import websockets.asyncio.client  # noqa: F401 (确保 Nuitka 打包懒加载子模块)
except Exception:
    pass
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

try:
    import certifi
except Exception:
    certifi = None

import license_mgr as LM

SERVER_URL = os.environ.get("MATDAO_SERVER", "http://124.220.209.24:8788").rstrip("/")


def _app_dir() -> str:
    """使用永久用户数据目录，避免 Nuitka onefile 临时目录退出即删导致丢失配置"""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        d = os.path.join(base, "MatDaoPro")
    elif getattr(sys, "frozen", False) or "__compiled__" in globals():
        d = os.path.join(os.path.expanduser("~"), ".matdao_pro")
    else:
        d = os.path.dirname(os.path.abspath(__file__))
    os.makedirs(d, exist_ok=True)
    return d


KEY_CACHE_FILE = os.path.join(_app_dir(), "cloud_key.dat")


def _xor_cache(data: bytes, hwid: str) -> bytes:
    seed = hashlib.sha256(f"md-cloud-k::{hwid}".encode("utf-8")).digest()
    return bytes(b ^ seed[i % len(seed)] ^ ((i * 19 + 5) & 0xFF) for i, b in enumerate(data))


def save_card_key(key_str: str) -> None:
    hwid = LM.get_hwid()
    enc = _xor_cache(key_str.strip().upper().encode("utf-8"), hwid)
    with open(KEY_CACHE_FILE, "wb") as f:
        f.write(base64.b64encode(enc))


def load_saved_card_key() -> str:
    if not os.path.exists(KEY_CACHE_FILE):
        return ""
    try:
        raw = base64.b64decode(open(KEY_CACHE_FILE, "rb").read())
        return _xor_cache(raw, LM.get_hwid()).decode("utf-8").strip()
    except Exception:
        return ""


def clear_card_key() -> None:
    if os.path.exists(KEY_CACHE_FILE):
        try:
            os.remove(KEY_CACHE_FILE)
        except Exception:
            pass


class CloudSession:
    """云端授权会话 + Keep-Alive 决策请求客户端"""

    def __init__(self, server_url: str = SERVER_URL):
        self.server_url = server_url.rstrip("/")
        parsed = urllib.parse.urlparse(self.server_url)
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._local = threading.local()

        self.hwid = LM.get_hwid()
        self.card_key = ""
        self.session_token = ""
        self.info = {}
        self.proto_cfg = {}
        self.pool = None

    def _post_json(self, path: str, payload: dict, timeout: float = 5.0, retries: int = 3) -> dict:
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }
        last_err = ""
        for attempt in range(retries):
            try:
                conn = getattr(self._local, "conn", None)
                if conn is None:
                    if self._scheme == "https":
                        conn = http.client.HTTPSConnection(self._host, self._port, timeout=timeout)
                    else:
                        conn = http.client.HTTPConnection(self._host, self._port, timeout=timeout)
                    self._local.conn = conn
                conn.request("POST", path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="ignore")
                if resp.status >= 400:
                    try:
                        err = json.loads(raw)
                        return {"ok": False, "code": "HTTP_ERR", "msg": err.get("detail") or err.get("msg") or f"HTTP {resp.status}"}
                    except Exception:
                        return {"ok": False, "code": "HTTP_ERR", "msg": f"服务器返回 HTTP {resp.status}"}
                return json.loads(raw)
            except Exception as e:
                last_err = str(e)
                self._reset_conn()
        return {"ok": False, "code": "NET_ERR", "msg": f"网络超时/连接失败 ({self._host}:{self._port}): {last_err}"}

    def _reset_conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    def activate(self, card_key: str) -> tuple[bool, str]:
        key = (card_key or "").strip().upper()
        res = self._post_json("/api/activate", {"key": key, "hwid": self.hwid}, timeout=12.0)
        if not res.get("ok"):
            return False, res.get("msg", "激活失败")

        self.card_key = key
        self.session_token = res["session_token"]
        self.info = res.get("info", {})
        self.proto_cfg = res.get("proto", {})

        # 仅在内存中动态构建 Protobuf DescriptorPool（不落盘）
        pool = descriptor_pool.DescriptorPool()
        for b64_blob in self.proto_cfg.get("descriptors", []):
            fd = descriptor_pb2.FileDescriptorProto()
            fd.ParseFromString(base64.b64decode(b64_blob))
            pool.Add(fd)
        self.pool = pool

        save_card_key(key)
        return True, res.get("msg", "激活成功")

    def decide(self, hand: list[tuple[int, str]]) -> tuple[tuple[int, ...], float]:
        """向云端请求最优留牌（网络抖动自动重试，仅授权失效抛 PermissionError）"""
        res = self._post_json(
            "/api/decide",
            {
                "session_token": self.session_token,
                "hwid": self.hwid,
                "hand": [[int(f), str(s)] for f, s in hand],
            },
            timeout=5.0,
            retries=3,
        )
        if not res.get("ok"):
            code = res.get("code", "")
            if code in ("SESSION_EXPIRED", "REVOKED", "HWID_MISMATCH", "EXPIRED"):
                raise PermissionError(res.get("msg", "云端决策鉴权失败"))
            raise ConnectionError(res.get("msg", "云端决策请求超时"))
        return tuple(int(i) for i in res["keep"]), float(res.get("ev", 0.0))

    def report_jackpots(self, jp: dict) -> None:
        """上报最新奖池水位至云端监控"""
        try:
            self._post_json(
                "/api/jackpot_report",
                {
                    "session_token": self.session_token,
                    "hwid": self.hwid,
                    "grand": float(jp.get("Grand", 0.0)),
                    "major": float(jp.get("Major", 0.0)),
                    "minor": float(jp.get("Minor", 0.0)),
                    "mini": float(jp.get("Mini", 0.0)),
                },
                timeout=3.0,
                retries=1,
            )
        except Exception:
            pass


def _find_jwt(obj) -> str:
    """递归从响应 JSON 中提取 JWT (eyJ...) 或 token 字段"""
    if isinstance(obj, str):
        if obj.startswith("eyJ") and obj.count(".") == 2:
            return obj
        return ""
    if isinstance(obj, dict):
        for k in ("token", "accessToken", "access_token", "jwt", "idToken"):
            v = obj.get(k)
            if isinstance(v, str) and len(v) > 20:
                return v
        for v in obj.values():
            found = _find_jwt(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_jwt(item)
            if found:
                return found
    return ""


def ibox_sms_login(phone: str, code: str, device_id: str = "") -> tuple[bool, str, str]:
    """
    手机号 + 短信验证码登录 iBox（不发送短信，仅校验登录换取 JWT）
    device_id 为空时回落到“本机 HWID 派生”的稳定值；非空则完全采用调用方给的字符串
    （服务端只判非空，实测任意字符串均可，用于多账号隔离/风控画像控制）
    返回: (ok, message, jwt_token)
    """
    phone = (phone or "").strip()
    code = (code or "").strip()
    if not phone or not code:
        return False, "请输入手机号和短信验证码", ""

    device_id = (device_id or "").strip() or str(
        uuid.uuid5(uuid.NAMESPACE_DNS, f"ibox-{LM.get_hwid()}"))
    payload = json.dumps({"phoneNumber": phone, "code": code}).encode("utf-8")
    req = urllib.request.Request(
        "https://sail-api.ibox.art/box-server/api/v1/login/verify",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "DEVICE-ID": device_id,
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
            ),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            data = json.loads(raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="ignore")
        try:
            err = json.loads(raw)
            return False, err.get("message") or err.get("msg") or f"HTTP {e.code}", ""
        except Exception:
            return False, f"登录请求失败 (HTTP {e.code})", ""
    except Exception as e:
        return False, f"网络请求失败: {e}", ""

    if isinstance(data, dict):
        code_val = data.get("code")
        msg = data.get("message") or data.get("msg") or ""
        if code_val not in (0, "0", 200, None):
            return False, msg or f"登录失败 (code={code_val})", ""
        token = _find_jwt(data.get("data")) or _find_jwt(data)
        if token:
            return True, "验证码登录成功，已自动获取并保存 Token", token
        return False, msg or "登录响应中未找到有效 Token", ""
    return False, "服务端返回格式异常", ""


class GameProtoClient:
    """基于云端内存下发 DescriptorPool 的 WebSocket 协议客户端"""

    def __init__(self, cloud: CloudSession, jwt: str, game_id: int, username: str):
        self.cloud = cloud
        self.p = cloud.pool
        self.jwt = jwt
        self.gid = game_id
        self.user = username
        self.ws_url = cloud.proto_cfg["ws_url"]
        self.origin = cloud.proto_cfg["origin"]
        self.cmds = cloud.proto_cfg["cmds"]
        self.Ext = message_factory.GetMessageClass(self.p.FindMessageTypeByName("iohao.ExternalMessage"))
        self.Common = message_factory.GetMessageClass(self.p.FindMessageTypeByName("common.CommonResponse"))
        self.mid = 2000

    def M(self, name: str):
        return message_factory.GetMessageClass(self.p.FindMessageTypeByName(name))

    def frame(self, cmd: int, payload: bytes = b""):
        m = self.Ext()
        m.cmd_code = 1
        m.cmd_merge = cmd
        m.data = payload
        self.mid += 1
        m.msg_id = self.mid
        return m.SerializeToString(), self.mid

    async def connect(self):
        ssl_ctx = None
        if self.ws_url.startswith("wss://"):
            cafile = certifi.where() if certifi is not None else None
            ssl_ctx = ssl.create_default_context(cafile=cafile)

        kwargs = {
            "open_timeout": 15,
            "ping_interval": None,
            "origin": self.origin,
        }
        if ssl_ctx is not None:
            kwargs["ssl"] = ssl_ctx

        sig = inspect.signature(websockets.connect)
        if "additional_headers" in sig.parameters:
            kwargs["additional_headers"] = {
                "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/131 Safari/537.36"
            }
        elif "extra_headers" in sig.parameters:
            kwargs["extra_headers"] = {
                "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/131 Safari/537.36"
            }

        return await websockets.connect(self.ws_url, **kwargs)

    async def call(self, ws, cmd: int, payload: bytes = b"", timeout: float = 8.0):
        raw, mid = self.frame(cmd, payload)
        await ws.send(raw)
        while True:
            r = await asyncio.wait_for(ws.recv(), timeout=timeout)
            ext = self.Ext()
            ext.ParseFromString(bytes(r))
            if ext.cmd_merge == cmd or ext.msg_id == mid:
                cr = self.Common()
                if ext.data:
                    cr.ParseFromString(ext.data)
                return ext, cr
