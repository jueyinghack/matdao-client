#!/usr/bin/env python3
"""
卡密授权管理模块（Ed25519 非对称验签 + 机器码绑定 + 防回拨时间 + 本地加密缓存）
安全特性：
  1. 客户端仅内置混淆后的 Ed25519 公钥，绝不含私钥，无法从客户端逆向出注册机
  2. 支持通用卡密 (hwid="*") 与一机一码绑定卡密 (hwid="XXXX-XXXX-XXXX-XXXX")
  3. 支持限时卡（按天/小时）与永久卡 (exp=0)
  4. 本地授权缓存使用 HWID 派生密钥加密，并记录最后运行时间戳防止回拨系统时间
  5. 预留 ONLINE_VERIFY_URL，填入服务端地址即可无缝开启在线校验/吊销
"""
import base64
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
import urllib.request
import uuid

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


# 混淆后的 Ed25519 公钥（与 private_keys/issuer_ed25519.pem 配对，客户端只能验签不能发卡）
_OBF_PUB = [
    186, 199, 79, 113, 53, 166, 203, 151,
    106, 184, 125, 142, 172, 115, 228, 77,
    90, 173, 210, 133, 195, 139, 92, 232,
    194, 11, 211, 102, 185, 156, 19, 85,
]
_OBF_MASK = 0xA7

# 可选：填写你的在线验证接口 URL（POST JSON: {"key": ..., "hwid": ...} -> {"ok": true, "msg": "..."}）
ONLINE_VERIFY_URL = ""


def _get_app_dir() -> str:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        d = os.path.join(base, "MatDaoPro")
    elif getattr(sys, "frozen", False) or "__compiled__" in globals():
        d = os.path.join(os.path.expanduser("~"), ".matdao_pro")
    else:
        d = os.path.dirname(os.path.abspath(__file__))
    os.makedirs(d, exist_ok=True)
    return d


LICENSE_FILE = os.path.join(_get_app_dir(), "license.dat")


def _load_public_key() -> Ed25519PublicKey:
    raw = bytes(b ^ ((_OBF_MASK + i * 13) & 0xFF) for i, b in enumerate(_OBF_PUB))
    return Ed25519PublicKey.from_public_bytes(raw)


def _b64u_decode(s: str) -> bytes:
    s = s.strip()
    pad = "=" * (-len(s) % 4)
    raw = base64.urlsafe_b64decode(s + pad)
    if base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != s:
        raise ValueError("non-canonical base64url")
    return raw


def _get_machine_uuid() -> str:
    sys_name = platform.system()
    try:
        if sys_name == "Windows":
            import winreg
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography")
            val, _ = winreg.QueryValueEx(key, "MachineGuid")
            if val:
                return str(val).strip()
        elif sys_name == "Darwin":
            out = subprocess.check_output(
                ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                stderr=subprocess.DEVNULL,
                timeout=2,
            ).decode("utf-8", errors="ignore")
            for line in out.splitlines():
                if "IOPlatformUUID" in line:
                    return line.split('"')[-2].strip()
        else:
            for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
                if os.path.exists(p):
                    return open(p, encoding="utf-8").read().strip()
    except Exception:
        pass
    return f"{platform.node()}-{uuid.getnode()}"


def get_hwid() -> str:
    """返回稳定的 16 位分组机器码，如 A1B2-C3D4-E5F6-7890"""
    raw = f"matdao-hwid-v1::{_get_machine_uuid()}".encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest().upper()[:16]
    return "-".join(digest[i:i + 4] for i in range(0, 16, 4))


def _xor_stream(data: bytes, key_material: str) -> bytes:
    seed = hashlib.sha256(f"md-cache-salt::{key_material}".encode("utf-8")).digest()
    out = bytearray(len(data))
    for i, b in enumerate(data):
        out[i] = b ^ seed[i % len(seed)] ^ ((i * 31 + 7) & 0xFF)
    return bytes(out)


def _verify_online(key_str: str, hwid: str) -> tuple[bool, str]:
    if not ONLINE_VERIFY_URL:
        return True, "offline"
    try:
        req = urllib.request.Request(
            ONLINE_VERIFY_URL,
            data=json.dumps({"key": key_str, "hwid": hwid}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            if res.get("ok"):
                return True, res.get("msg", "ok")
            return False, res.get("msg", "在线校验未通过")
    except Exception as e:
        return False, f"在线授权服务器不可达: {e}"


def verify_key(key_str: str, hwid: str | None = None, last_seen_ts: int = 0) -> tuple[bool, str, dict]:
    """
    校验卡密有效性。
    返回: (ok, message, info_dict)
    """
    key_str = (key_str or "").strip()
    if not key_str.startswith("MD-") or "." not in key_str:
        return False, "卡密格式无效（应以 MD- 开头）", {}

    body = key_str[3:]
    parts = body.split(".", 1)
    if len(parts) != 2:
        return False, "卡密结构损坏", {}

    try:
        payload_bytes = _b64u_decode(parts[0])
        sig_bytes = _b64u_decode(parts[1])
    except Exception:
        return False, "卡密编码无效", {}

    # 1. Ed25519 非对称验签
    try:
        pub = _load_public_key()
        pub.verify(sig_bytes, payload_bytes)
    except Exception:
        return False, "卡密签名校验失败（非法或被篡改的卡密）", {}

    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except Exception:
        return False, "卡密载荷解析失败", {}

    # 2. 机器码检查
    cur_hwid = hwid or get_hwid()
    bind_hwid = str(payload.get("hwid", "*")).strip().upper()
    if bind_hwid != "*" and bind_hwid != cur_hwid:
        return False, f"此卡密已绑定其他设备（当前机器码: {cur_hwid}）", {}

    # 3. 时间回拨 & 到期检查
    now = int(time.time())
    if last_seen_ts and now + 600 < last_seen_ts:
        return False, "检测到系统时间被回拨，请校准系统时间后重试", {}

    exp = int(payload.get("exp", 0))
    if exp > 0 and now > exp:
        exp_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(exp))
        return False, f"卡密已于 {exp_str} 过期，请联系续费", {}

    # 4. 可选在线验证
    ok_on, msg_on = _verify_online(key_str, cur_hwid)
    if not ok_on:
        return False, msg_on, {}

    exp_label = "永久有效" if exp == 0 else time.strftime("%Y-%m-%d %H:%M", time.localtime(exp))
    info = {
        "key": key_str,
        "id": payload.get("id", ""),
        "hwid": bind_hwid,
        "exp": exp,
        "exp_label": exp_label,
        "tier": payload.get("tier", "PRO"),
    }
    return True, f"授权有效（到期: {exp_label}）", info


def save_license(key_str: str) -> None:
    hwid = get_hwid()
    blob = json.dumps({"key": key_str.strip(), "last_seen": int(time.time())}).encode("utf-8")
    enc = _xor_stream(blob, hwid)
    with open(LICENSE_FILE, "wb") as f:
        f.write(base64.b64encode(enc))


def clear_license() -> None:
    if os.path.exists(LICENSE_FILE):
        try:
            os.remove(LICENSE_FILE)
        except Exception:
            pass


def load_saved_license() -> tuple[bool, str, dict]:
    """读取并验证本地缓存的授权文件，同时推进防回拨时间戳"""
    if not os.path.exists(LICENSE_FILE):
        return False, "尚未激活", {}
    hwid = get_hwid()
    try:
        raw = base64.b64decode(open(LICENSE_FILE, "rb").read())
        data = json.loads(_xor_stream(raw, hwid).decode("utf-8"))
        key_str = data.get("key", "")
        last_seen = int(data.get("last_seen", 0))
    except Exception:
        return False, "本地授权文件无效或属于其他设备", {}

    ok, msg, info = verify_key(key_str, hwid=hwid, last_seen_ts=last_seen)
    if ok:
        # 更新 last_seen 防时间回拨
        new_last = max(last_seen, int(time.time()))
        try:
            blob = json.dumps({"key": key_str, "last_seen": new_last}).encode("utf-8")
            with open(LICENSE_FILE, "wb") as f:
                f.write(base64.b64encode(_xor_stream(blob, hwid)))
        except Exception:
            pass
    return ok, msg, info
