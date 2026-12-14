#!/usr/bin/env python3
"""
马到成功 —— 现代极简多账号桌面端 (PyQt6)
特性：
  - 暖白消费级桌面应用风格（双栏结构：轻导航 + 大留白主舞台）
  - 完整多账号支持：保存多个 iBox 账号、一键切换查看实时牌面与曲线、多账号同时并发挂机
  - 今日总盈利 / 今日总亏损跨账号全局统计并按天持久化
  - 核心上云防逆向（协议与算法全在服务端，客户端为纯薄壳）
  - 永久用户目录存储 (%APPDATA%\\MatDaoPro\\)，关闭或升级 exe 不丢配置
"""
import asyncio
import base64
import csv
import json
import os
import sys
import time
from datetime import datetime

from PyQt6.QtCore import QPointF, QRectF, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QStackedWidget,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import anti_debug as AD
import cloud_client as CC
import license_mgr as LM


def get_app_dir():
    """使用永久用户数据目录，避免 Nuitka onefile 临时目录退出即删导致丢失配置/卡密/今日统计"""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        d = os.path.join(base, "MatDaoPro")
    elif getattr(sys, "frozen", False) or "__compiled__" in globals():
        d = os.path.join(os.path.expanduser("~"), ".matdao_pro")
    else:
        d = os.path.dirname(os.path.abspath(__file__))
    os.makedirs(d, exist_ok=True)
    return d


APP_DIR = get_app_dir()
CONFIG_PATH = os.path.join(APP_DIR, "gui_config.json")
DAILY_PATH = os.path.join(APP_DIR, "daily_stats.json")
LOG_PATH = os.path.join(APP_DIR, "play_live.log")

SYM = {"S": "♠", "H": "♥", "D": "♦", "C": "♣"}
RANK = {11: "J", 12: "Q", 13: "K", 14: "A"}
HAND_CN = {
    "FIVE": "五马奔腾",
    "ROYAL_FLUSH": "皇家同花顺",
    "STRAIGHT_FLUSH": "同花顺",
    "FOUR_OF_A_KIND": "四条",
    "FULL_HOUSE": "满堂红",
    "FLUSH": "同花",
    "STRAIGHT": "顺子",
    "THREE_OF_A_KIND": "三条",
    "TWO_PAIR": "两对",
    "JACKS_OR_BETTER": "J以上对子",
    "HIGH_CARD": "高牌",
}
HAND_MULT = {
    "FIVE": "500x",
    "ROYAL_FLUSH": "250x",
    "STRAIGHT_FLUSH": "150x",
    "FOUR_OF_A_KIND": "65x",
    "FULL_HOUSE": "15x",
    "FLUSH": "7x",
    "STRAIGHT": "5x",
    "THREE_OF_A_KIND": "3x",
    "TWO_PAIR": "2x",
    "JACKS_OR_BETTER": "1x",
    "HIGH_CARD": "0x",
}
HAND_ORDER = list(HAND_CN.keys())


def fmt_card(f, s):
    if s == "JK" or f in (15, 16):
        return "JK"
    return f"{RANK.get(f, str(f))}{SYM.get(s, s)}"


def fmt_hand(cards):
    return " ".join(fmt_card(f, s) for f, s in cards)


def clean_jwt(raw: str) -> str:
    tok = (raw or "").strip().strip('"').strip("'")
    if tok.lower().startswith("bearer "):
        tok = tok[7:].strip()
    return "".join(tok.split())


def parse_jwt_meta(tok: str) -> tuple[bool, str, int, str]:
    """返回 (valid_format, phone, exp_ts, status_label)"""
    tok = clean_jwt(tok)
    parts = tok.split(".")
    if len(parts) != 3:
        return False, "", 0, "格式不完整"
    try:
        pad = "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad).decode("utf-8"))
        phone = str(payload.get("preferred_username", "")).strip()
        exp = int(payload.get("exp", 0))
        if exp and time.time() > exp:
            return True, phone, exp, f"已过期 ({time.strftime('%m-%d %H:%M', time.localtime(exp))})"
        exp_str = time.strftime("%m-%d %H:%M", time.localtime(exp)) if exp else "未知"
        return True, phone, exp, f"有效至 {exp_str}"
    except Exception:
        return False, "", 0, "解析失败"


def add_soft_shadow(widget, blur=18, y=3, alpha=14):
    eff = QGraphicsDropShadowEffect(widget)
    eff.setBlurRadius(blur)
    eff.setOffset(0, y)
    eff.setColor(QColor(15, 23, 42, alpha))
    widget.setGraphicsEffect(eff)


# ============================================================================
# 单账号独立运行态数据结构
# ============================================================================
class AccountState:
    def __init__(self, username: str, jwt: str, note: str = ""):
        self.acc_id = username.strip()
        self.username = username.strip()
        self.jwt = clean_jwt(jwt)
        self.note = note.strip()

        self.worker = None
        self.status_text = "已就绪"
        self.status_state = "idle"
        self.plan_hands = 100
        self.bet = 100
        self.start_balance = None
        self.balance = None
        self.spent = 0.0
        self.total_ret = 0.0
        self.total_jack = 0.0
        self.total_ms_sum = 0.0
        self.records = []
        self.hand_counts = {k: 0 for k in HAND_ORDER}
        self.equity_points = []
        self.logs = []
        self.last_hand = None

    def reset_run_data(self):
        self.start_balance = None
        self.spent = 0.0
        self.total_ret = 0.0
        self.total_jack = 0.0
        self.total_ms_sum = 0.0
        self.records.clear()
        self.hand_counts = {k: 0 for k in HAND_ORDER}
        self.equity_points.clear()
        self.last_hand = None

    def display_name(self) -> str:
        u = self.username
        masked = f"{u[:3]}****{u[-4:]}" if len(u) >= 7 else u
        return f"{masked} ({self.note})" if self.note else masked


# ============================================================================
# 后台工作线程（支持多账号独立并发）
# ============================================================================
class JackpotProbeWorker(QThread):
    """空闲时每分钟自动拉取一次奖池水位（不下注、零消耗）"""
    done_sig = pyqtSignal(dict)

    def __init__(self, cloud: CC.CloudSession, jwt: str, username: str):
        super().__init__()
        self.cloud = cloud
        self.jwt = clean_jwt(jwt)
        self.username = username.strip()

    def run(self):
        try:
            jp = asyncio.run(self._probe())
            if jp:
                self.done_sig.emit(jp)
        except Exception:
            pass

    async def _probe(self):
        if not self.cloud or not self.cloud.pool or not self.jwt or not self.username:
            return None
        c = CC.GameProtoClient(self.cloud, self.jwt, 1, self.username)
        ws = await c.connect()
        try:
            L = c.M("common.LoginMessage")()
            L.jwt = self.jwt
            L.game_id = 1
            L.username = self.username
            _, cr = await c.call(ws, c.cmds["login"], L.SerializeToString())
            if not cr.ok:
                return None
            _, cr_gc = await c.call(ws, c.cmds["config"], c.M("common.GameConfigRequest")().SerializeToString())
            if cr_gc.ok and cr_gc.data:
                GC = c.M("common.GameConfigResponse")()
                GC.ParseFromString(cr_gc.data)
                jp = {j.type: float(j.amount or 0) for j in GC.jackpots}
                await asyncio.to_thread(self.cloud.report_jackpots, jp)
                return jp
        finally:
            try:
                await ws.close()
            except Exception:
                pass
        return None


class BotWorker(QThread):
    log_sig = pyqtSignal(str, str)             # acc_id, msg
    status_sig = pyqtSignal(str, str, str)     # acc_id, text, state
    login_sig = pyqtSignal(str, dict)          # acc_id, info
    hand_sig = pyqtSignal(str, dict)           # acc_id, data
    jackpot_sig = pyqtSignal(str, dict)        # acc_id, {"Grand":..., "Major":...}
    finished_sig = pyqtSignal(str, str)        # acc_id, reason

    def __init__(
        self,
        acc_id: str,
        cloud: CC.CloudSession,
        jwt,
        username,
        hands,
        bet,
        stop_loss=None,
        take_profit=None,
        snipe_enabled=False,
        snipe_grand=4300000,
        snipe_major=1000000,
    ):
        super().__init__()
        self.acc_id = acc_id
        self.cloud = cloud
        self.jwt = clean_jwt(jwt)
        self.username = username.strip()
        self.hands = hands
        self.bet = bet
        self.stop_loss = stop_loss
        self.take_profit = take_profit
        self.snipe_enabled = snipe_enabled
        self.snipe_grand = snipe_grand
        self.snipe_major = snipe_major
        self._stop_req = False
        self._paused = False

    def request_stop(self):
        self._stop_req = True
        self._paused = False

    def set_paused(self, paused: bool):
        self._paused = paused

    def run(self):
        try:
            asyncio.run(self._run_async())
        except Exception as e:
            self.log_sig.emit(self.acc_id, f"连接异常: {e}")
            self.status_sig.emit(self.acc_id, "连接异常", "error")
            self.finished_sig.emit(self.acc_id, f"异常终止: {e}")

    async def _run_async(self):
        ok_sec, sec_msg = AD.check_runtime_security(fast=True)
        if not ok_sec:
            raise RuntimeError(f"运行环境校验未通过: {sec_msg}")
        if not self.cloud or not self.cloud.session_token or self.cloud.pool is None:
            raise RuntimeError("云端授权会话无效，请重新激活卡密")

        self.status_sig.emit(self.acc_id, "正在连接", "paused")
        c = CC.GameProtoClient(self.cloud, self.jwt, 1, self.username)
        cmds = c.cmds
        log_file = open(LOG_PATH, "a", encoding="utf-8")

        def write_log_line(line):
            log_file.write(line + "\n")
            log_file.flush()

        ws = None
        hb_task = None

        async def connect_and_login():
            nonlocal ws, hb_task
            if hb_task:
                hb_task.cancel()
            if ws:
                try:
                    await ws.close()
                except Exception:
                    pass
            ws = await c.connect()
            L = c.M("common.LoginMessage")()
            L.jwt = self.jwt
            L.game_id = 1
            L.username = self.username
            _, cr = await c.call(ws, cmds["login"], L.SerializeToString())
            if not cr.ok:
                raise RuntimeError(f"登录失败 ({cr.err_code}): {cr.err_msg}")
            LS = c.M("common.LoginSuccessMessage")()
            LS.ParseFromString(cr.data)

            async def heartbeat(sock):
                while True:
                    try:
                        hb = c.Ext()
                        hb.cmd_code = 0
                        await sock.send(hb.SerializeToString())
                        await asyncio.sleep(1.5)
                    except Exception:
                        return

            hb_task = asyncio.create_task(heartbeat(ws))
            return LS

        async def fetch_jackpots():
            try:
                _, cr_gc = await c.call(ws, cmds["config"], c.M("common.GameConfigRequest")().SerializeToString())
                if cr_gc.ok and cr_gc.data:
                    GC = c.M("common.GameConfigResponse")()
                    GC.ParseFromString(cr_gc.data)
                    jp = {j.type: float(j.amount or 0) for j in GC.jackpots}
                    self.jackpot_sig.emit(self.acc_id, jp)
                    await asyncio.to_thread(self.cloud.report_jackpots, jp)
                    return jp
            except Exception:
                pass
            return None

        try:
            LS = await connect_and_login()
            self.login_sig.emit(self.acc_id, {
                "user_id": LS.user_id,
                "nickname": LS.nickname,
                "balance": LS.balance,
            })
            self.log_sig.emit(self.acc_id, f"已连接账号 {self.username} (UID {LS.user_id})，起始余额 {LS.balance}")
            cur_jp = await fetch_jackpots()
            last_jp_ts = time.time()
            if cur_jp:
                self.log_sig.emit(
                    self.acc_id,
                    f"当前奖池: Grand {cur_jp.get('Grand', 0):,.0f} · Major {cur_jp.get('Major', 0):,.0f}",
                )
            self.status_sig.emit(self.acc_id, "运行中", "running")

            write_log_line("=" * 96)
            write_log_line(
                f"  马到成功 实盘(GUI:{self.username})   注额 {self.bet}   起始余额 {LS.balance}   计划 {self.hands} 手"
            )
            write_log_line("=" * 96)

            spent = ret = jack = 0.0
            stats = {}
            stop_reason = "已完成全部计划手数"

            for i in range(1, self.hands + 1):
                if i % 20 == 0:
                    ok_sec, sec_msg = AD.check_runtime_security(fast=True)
                    if not ok_sec:
                        stop_reason = f"安全校验中断: {sec_msg}"
                        self.log_sig.emit(self.acc_id, stop_reason)
                        break
                while self._paused and not self._stop_req:
                    self.status_sig.emit(self.acc_id, "已暂停", "paused")
                    await asyncio.sleep(0.15)
                if self._stop_req:
                    stop_reason = f"已手动停止（共 {i - 1} 手）"
                    break

                # 奖池水位按 1 分钟（60秒）刷新一次；狙击休眠时同样每 60 秒轮询一次
                if time.time() - last_jp_ts >= 60:
                    cur_jp = await fetch_jackpots() or cur_jp
                    last_jp_ts = time.time()

                if self.snipe_enabled:
                    last_wait_log = 0.0
                    in_wait = False
                    while not self._stop_req:
                        g_val = (cur_jp or {}).get("Grand", 0.0)
                        m_val = (cur_jp or {}).get("Major", 0.0)
                        if g_val >= self.snipe_grand and m_val >= self.snipe_major:
                            if in_wait:
                                self.log_sig.emit(
                                    self.acc_id,
                                    f"🎯 奖池达标 (Grand {g_val:,.0f} / Major {m_val:,.0f})，自动恢复狙击下注！",
                                )
                            break
                        in_wait = True
                        self.status_sig.emit(self.acc_id, "等待奖池窗口", "paused")
                        now_t = time.time()
                        if now_t - last_wait_log >= 120:
                            self.log_sig.emit(
                                self.acc_id,
                                f"💤 等待高奖池: Grand {g_val:,.0f}/{self.snipe_grand:,} · Major {m_val:,.0f}/{self.snipe_major:,}",
                            )
                            last_wait_log = now_t
                        for _ in range(120):
                            if self._stop_req:
                                break
                            await asyncio.sleep(0.5)
                        if self._stop_req:
                            break
                        try:
                            cur_jp = await fetch_jackpots() or cur_jp
                            last_jp_ts = time.time()
                        except Exception:
                            await connect_and_login()
                            cur_jp = await fetch_jackpots() or cur_jp
                            last_jp_ts = time.time()
                    if self._stop_req:
                        stop_reason = f"已手动停止（共 {i - 1} 手）"
                        break

                run_tag = "🎯 狙击中" if self.snipe_enabled else "运行中"
                self.status_sig.emit(self.acc_id, f"{run_tag} {i}/{self.hands}", "running")

                t_hand = time.time()
                cr = None
                for attempt in range(3):
                    try:
                        BR = c.M("common.BetAndDealRequest")()
                        BR.bet_amount = str(self.bet)
                        _, cr = await c.call(ws, cmds["bet"], BR.SerializeToString())
                        break
                    except Exception:
                        self.log_sig.emit(self.acc_id, f"第 {i} 手网络波动，正在第 {attempt + 1} 次重连...")
                        await connect_and_login()
                if cr is None:
                    stop_reason = "重连失败"
                    break

                if not cr.ok and cr.err_code == 4003:
                    await c.call(
                        ws, cmds["collect"], c.M("common.ChallengeCollectRequest")().SerializeToString()
                    )
                    BR = c.M("common.BetAndDealRequest")()
                    BR.bet_amount = str(self.bet)
                    _, cr = await c.call(ws, cmds["bet"], BR.SerializeToString())

                if not cr.ok:
                    if cr.err_code == 4002:
                        stop_reason = f"积分不足（{cr.err_msg or '余额不足以继续下注'}）"
                        self.status_sig.emit(self.acc_id, "积分不足", "error")
                    else:
                        stop_reason = f"第 {i} 手下注失败 ({cr.err_code}): {cr.err_msg}"
                        self.status_sig.emit(self.acc_id, "已停止", "error")
                    self.log_sig.emit(self.acc_id, stop_reason)
                    break

                R = c.M("common.BetAndDealResponse")()
                R.ParseFromString(cr.data)
                hand = [(cd.face, cd.suit) for cd in R.cards]

                t_calc0 = time.time()
                try:
                    keep, ev = await asyncio.to_thread(self.cloud.decide, hand)
                except PermissionError as pe:
                    stop_reason = f"云端授权中断：{pe}"
                    self.status_sig.emit(self.acc_id, "授权失效", "error")
                    self.log_sig.emit(self.acc_id, stop_reason)
                    break
                except Exception as ne:
                    self.log_sig.emit(self.acc_id, f"第 {i} 手云端超时，重试一次: {ne}")
                    try:
                        keep, ev = await asyncio.to_thread(self.cloud.decide, hand)
                    except Exception as ne2:
                        stop_reason = f"云端网络异常：{ne2}"
                        self.status_sig.emit(self.acc_id, "网络异常", "error")
                        self.log_sig.emit(self.acc_id, stop_reason)
                        break
                calc_ms = (time.time() - t_calc0) * 1000

                HR = c.M("common.HoldDrawRequest")()
                for k in keep:
                    cd = HR.locked_cards.add()
                    cd.face = hand[k][0]
                    cd.suit = hand[k][1]
                cr = None
                for attempt in range(3):
                    try:
                        _, cr = await c.call(ws, cmds["holddraw"], HR.SerializeToString())
                        break
                    except Exception:
                        self.log_sig.emit(self.acc_id, f"第 {i} 手换牌断线，第 {attempt + 1} 次重连...")
                        await connect_and_login()
                if cr is None or not cr.ok:
                    stop_reason = f"第 {i} 手换牌失败" + (f" ({cr.err_code}): {cr.err_msg}" if cr else "（重连失败）")
                    self.log_sig.emit(self.acc_id, stop_reason)
                    break

                D = c.M("common.HoldDrawResponse")()
                D.ParseFromString(cr.data)
                final_cards = [(cd.face, cd.suit) for cd in D.cards]
                ht = D.hand_type or "HIGH_CARD"
                br = float(D.base_reward or 0)
                ja = float(D.jackpot_amount or 0)
                balance_str = D.balance

                if br > 0:
                    try:
                        await c.call(
                            ws, cmds["collect"], c.M("common.ChallengeCollectRequest")().SerializeToString()
                        )
                    except Exception:
                        self.log_sig.emit(self.acc_id, f"第 {i} 手收分断线，重连补收...")
                        await connect_and_login()
                        await c.call(
                            ws, cmds["collect"], c.M("common.ChallengeCollectRequest")().SerializeToString()
                        )

                total_ms = (time.time() - t_hand) * 1000
                spent += self.bet
                ret += br
                jack += ja
                stats[ht] = stats.get(ht, 0) + 1

                try:
                    real_bal = float(balance_str) + br
                except Exception:
                    real_bal = 0.0

                mark = "★" if (br + ja) > 0 else " "
                paid = f"{int(br)}" + (f"+{ja:.0f}池" if ja else "")
                write_log_line(
                    f"{mark}{i:>3}  {fmt_hand(hand):<22} {fmt_hand([hand[k] for k in keep]):<16} "
                    f"{ht:<18} {paid:>7}  {balance_str:>9}"
                )

                self.hand_sig.emit(self.acc_id, {
                    "index": i,
                    "bet": self.bet,
                    "init_cards": hand,
                    "keep_idx": list(keep),
                    "final_cards": final_cards,
                    "init": fmt_hand(hand),
                    "kept": fmt_hand([hand[k] for k in keep]),
                    "final": fmt_hand(final_cards),
                    "hand_type": ht,
                    "base_reward": br,
                    "jackpot": ja,
                    "balance": real_bal,
                    "spent": spent,
                    "total_ret": ret,
                    "total_jack": jack,
                    "calc_ms": calc_ms,
                    "total_ms": total_ms,
                    "ev": ev,
                })

                if self.stop_loss is not None and real_bal <= self.stop_loss:
                    stop_reason = f"触发止损保护：余额 {real_bal:.0f} ≤ {self.stop_loss}"
                    self.log_sig.emit(self.acc_id, stop_reason)
                    break
                if self.take_profit is not None and real_bal >= self.take_profit:
                    stop_reason = f"触发止盈保护：余额 {real_bal:.0f} ≥ {self.take_profit}"
                    self.log_sig.emit(self.acc_id, stop_reason)
                    break

            write_log_line("-" * 96)
            write_log_line(
                f"  合计 {sum(stats.values())} 手   投入 {spent:.0f}   返还 {ret:.0f}   "
                f"奖池 {jack:.0f}   净 {ret + jack - spent:+.0f}   "
                f"返还率 {(ret + jack) / spent * 100 if spent else 0:.1f}%"
            )
            write_log_line("=" * 96)
            if not stop_reason.startswith(("积分不足", "第 ", "云端")):
                self.status_sig.emit(self.acc_id, "已就绪", "idle")
            self.finished_sig.emit(self.acc_id, stop_reason)
        finally:
            if hb_task:
                hb_task.cancel()
            if ws:
                try:
                    await ws.close()
                except Exception:
                    pass
            log_file.close()


# ============================================================================
# 极简高级实体扑克牌面
# ============================================================================
class PokerCardWidget(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(84, 124)
        self.face = None
        self.suit = None
        self.held = False

    def set_card(self, face=None, suit=None, held=False):
        self.face = face
        self.suit = suit
        self.held = held
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        top_y = 18 if self.held else 24
        rect = QRectF(4, top_y, self.width() - 8, self.height() - 28)

        if self.held and self.face is not None:
            badge = QRectF(18, 0, self.width() - 36, 15)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#18181B"))
            p.drawRoundedRect(badge, 7, 7)
            p.setPen(QColor("#FFFFFF"))
            p.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
            p.drawText(badge, Qt.AlignmentFlag.AlignCenter, "已保留")

        if self.face is None:
            p.setPen(QPen(QColor("#E2E5EB"), 1.2, Qt.PenStyle.DashLine))
            p.setBrush(QColor("#FAFAFB"))
            p.drawRoundedRect(rect, 11, 11)
            p.setPen(QColor("#CBD5E1"))
            p.setFont(QFont("Segoe UI", 16))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, "♠")
            return

        shadow_rect = rect.translated(0, 3)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(15, 23, 42, 14))
        p.drawRoundedRect(shadow_rect, 11, 11)

        is_jk = (self.suit == "JK" or self.face in (15, 16))
        is_red = self.suit in ("H", "D")

        if is_jk:
            grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
            grad.setColorAt(0.0, QColor("#FFFBEB"))
            grad.setColorAt(1.0, QColor("#FEF3C7"))
            p.setBrush(QBrush(grad))
            p.setPen(QPen(QColor("#D97706"), 1.6 if self.held else 1.1))
        else:
            p.setBrush(QColor("#FFFFFF"))
            p.setPen(QPen(QColor("#18181B") if self.held else QColor("#E2E5EB"), 1.6 if self.held else 1.1))
        p.drawRoundedRect(rect, 11, 11)

        if is_jk:
            p.setPen(QColor("#B45309"))
            p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
            p.drawText(QRectF(rect.left(), rect.top() + 9, rect.width(), 16), Qt.AlignmentFlag.AlignCenter, "JOKER")
            p.setFont(QFont("Segoe UI", 24))
            p.drawText(QRectF(rect.left(), rect.top() + 22, rect.width(), rect.height() - 26), Qt.AlignmentFlag.AlignCenter, "★")
        else:
            fg = QColor("#C81E1E") if is_red else QColor("#18181B")
            rank_txt = RANK.get(self.face, str(self.face))
            suit_txt = SYM.get(self.suit, self.suit)

            p.setPen(fg)
            p.setFont(QFont("Segoe UI", 13, QFont.Weight.Bold))
            p.drawText(QRectF(rect.left() + 9, rect.top() + 6, 30, 20), Qt.AlignmentFlag.AlignLeft, rank_txt)
            p.setFont(QFont("Segoe UI", 11))
            p.drawText(QRectF(rect.left() + 9, rect.top() + 23, 24, 18), Qt.AlignmentFlag.AlignLeft, suit_txt)

            p.setFont(QFont("Segoe UI", 28))
            p.drawText(QRectF(rect.left(), rect.top() + 22, rect.width() - 4, rect.height() - 24), Qt.AlignmentFlag.AlignCenter, suit_txt)


# ============================================================================
# 柔和浅色余额走势图
# ============================================================================
class EquityChartWidget(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(140)
        self.points = []
        self.baseline = None

    def set_series(self, points, baseline=None):
        self.points = list(points)
        self.baseline = baseline if baseline is not None else (points[0] if points else None)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        pad_l, pad_r, pad_t, pad_b = 8, 8, 20, 12
        cw = max(1, w - pad_l - pad_r)
        ch = max(1, h - pad_t - pad_b)

        p.setPen(QPen(QColor("#F1F5F9"), 1))
        for frac in (0.25, 0.5, 0.75, 1.0):
            y = pad_t + ch * frac
            p.drawLine(QPointF(pad_l, y), QPointF(w - pad_r, y))

        if len(self.points) < 2:
            p.setPen(QColor("#94A3B8"))
            p.setFont(QFont("PingFang SC", 11))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "开始运行后实时绘制资金走势")
            return

        mn, mx = min(self.points), max(self.points)
        span = max(1.0, mx - mn)
        lo, hi = mn - span * 0.14, mx + span * 0.14

        def to_xy(idx, val):
            x = pad_l + cw * (idx / (len(self.points) - 1))
            y = pad_t + ch * (1.0 - (val - lo) / (hi - lo))
            return QPointF(x, y)

        if self.baseline is not None and lo <= self.baseline <= hi:
            by = pad_t + ch * (1.0 - (self.baseline - lo) / (hi - lo))
            p.setPen(QPen(QColor("#CBD5E1"), 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(pad_l, by), QPointF(w - pad_r, by))

        is_up = self.points[-1] >= (self.baseline if self.baseline is not None else self.points[0])
        line_c = QColor("#059669") if is_up else QColor("#DC2626")

        pts = [to_xy(i, v) for i, v in enumerate(self.points)]
        path = QPainterPath()
        path.moveTo(pts[0])
        for pt in pts[1:]:
            path.lineTo(pt)

        fill = QPainterPath(path)
        fill.lineTo(QPointF(pts[-1].x(), pad_t + ch))
        fill.lineTo(QPointF(pts[0].x(), pad_t + ch))
        fill.closeSubpath()

        grad = QLinearGradient(0, pad_t, 0, pad_t + ch)
        c1 = QColor(line_c); c1.setAlpha(36)
        c2 = QColor(line_c); c2.setAlpha(0)
        grad.setColorAt(0.0, c1)
        grad.setColorAt(1.0, c2)
        p.fillPath(fill, QBrush(grad))

        p.setPen(QPen(line_c, 2.2))
        p.drawPath(path)

        p.setBrush(QColor("#FFFFFF"))
        p.setPen(QPen(line_c, 2.2))
        p.drawEllipse(pts[-1], 4, 4)

        p.setPen(QColor("#94A3B8"))
        p.setFont(QFont("Segoe UI", 9))
        p.drawText(QRectF(pad_l, 0, cw, 16), Qt.AlignmentFlag.AlignRight, f"最高 {mx:.0f}   最低 {mn:.0f}")


# ============================================================================
# 表格花色着色委托
# ============================================================================
class CardTextDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        text = index.data(Qt.ItemDataRole.DisplayRole) or ""
        painter.save()
        painter.setClipRect(option.rect)
        bg = index.data(Qt.ItemDataRole.BackgroundRole)
        if option.state & option.state.State_Selected:
            painter.fillRect(option.rect, QColor("#F1F5F9"))
        elif bg is not None:
            painter.fillRect(option.rect, bg)

        font = QFont("SF Mono", 11)
        font.setWeight(QFont.Weight.Medium)
        painter.setFont(font)
        fm = painter.fontMetrics()

        x = option.rect.left() + 10
        y = option.rect.top() + (option.rect.height() + fm.ascent() - fm.descent()) // 2

        for tok in text.split():
            if "JK" in tok:
                painter.setPen(QColor("#B45309"))
            elif "♥" in tok or "♦" in tok:
                painter.setPen(QColor("#C81E1E"))
            elif "♠" in tok or "♣" in tok:
                painter.setPen(QColor("#18181B"))
            else:
                painter.setPen(QColor("#94A3B8"))
            painter.drawText(x, y, tok)
            x += fm.horizontalAdvance(tok) + 5
        painter.restore()


# ============================================================================
# 极简 KPI 白卡
# ============================================================================
class MetricCard(QFrame):
    def __init__(self, title, value="—", sub=""):
        super().__init__()
        self.setObjectName("WhiteCard")
        add_soft_shadow(self, blur=16, y=2, alpha=10)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(5)

        self.lbl_t = QLabel(title)
        self.lbl_t.setObjectName("MetricTitle")
        self.lbl_v = QLabel(value)
        self.lbl_v.setObjectName("MetricValue")
        self.lbl_s = QLabel(sub)
        self.lbl_s.setObjectName("MetricSub")

        lay.addWidget(self.lbl_t)
        lay.addWidget(self.lbl_v)
        lay.addWidget(self.lbl_s)

    def set_data(self, value, sub=None, color=None):
        self.lbl_v.setText(value)
        if sub is not None:
            self.lbl_s.setText(sub)
        c = color or "#18181B"
        self.lbl_v.setStyleSheet(
            f"color: {c}; font-size: 22px; font-weight: 700; background: transparent;"
        )


# ============================================================================
# 暖白极简风格：卡密激活弹窗
# ============================================================================
class ActivationDialog(QDialog):
    def __init__(self, cloud: CC.CloudSession, parent=None, initial_msg=""):
        super().__init__(parent)
        self.cloud = cloud
        self.setWindowTitle("马到成功 · 云端授权激活")
        self.setFixedWidth(460)
        self.license_info = {}
        self.hwid = cloud.hwid

        self.setStyleSheet("""
            QDialog {
                background-color: #F5F5F7;
                color: #18181B;
                font-family: "PingFang SC", "Microsoft YaHei UI", "Segoe UI", sans-serif;
                font-size: 13px;
            }
            QLabel { background: transparent; color: #18181B; }
            QFrame#Card {
                background-color: #FFFFFF;
                border: 1px solid #ECEEF2;
                border-radius: 14px;
            }
            QLineEdit {
                background-color: #FAFAFB;
                border: 1px solid #E4E4E7;
                border-radius: 8px;
                padding: 8px 12px;
                color: #18181B;
                font-size: 12px;
            }
            QLineEdit:focus { border-color: #18181B; background-color: #FFFFFF; }
            QPushButton#BtnDark {
                background-color: #18181B;
                color: #FFFFFF;
                border: none;
                border-radius: 9px;
                font-weight: 600;
                font-size: 13px;
            }
            QPushButton#BtnDark:hover { background-color: #27272A; }
            QPushButton#BtnCopy {
                background-color: #FFFFFF;
                color: #3F3F46;
                border: 1px solid #E4E4E7;
                border-radius: 8px;
                font-weight: 500;
                font-size: 12px;
            }
            QPushButton#BtnCopy:hover { background-color: #F4F4F5; }
        """)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 20, 20, 20)

        card = QFrame()
        card.setObjectName("Card")
        add_soft_shadow(card, blur=18, y=3, alpha=14)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(24, 24, 24, 22)
        lay.setSpacing(14)

        title = QLabel("激活软件授权")
        title.setStyleSheet("font-size: 18px; font-weight: 700; color: #18181B;")
        sub = QLabel("请输入有效卡密以解锁全部功能，绑定设备请将下方机器码发送给管理员。")
        sub.setWordWrap(True)
        sub.setStyleSheet("font-size: 12px; color: #71717A;")
        lay.addWidget(title)
        lay.addWidget(sub)

        lbl_hw = QLabel("本机机器码 (HWID)")
        lbl_hw.setStyleSheet("font-size: 12px; font-weight: 600; color: #52525B;")
        lay.addWidget(lbl_hw)

        hw_row = QHBoxLayout()
        self.ed_hwid = QLineEdit(self.hwid)
        self.ed_hwid.setReadOnly(True)
        self.ed_hwid.setFixedHeight(36)
        btn_copy = QPushButton("复制")
        btn_copy.setObjectName("BtnCopy")
        btn_copy.setFixedSize(64, 36)
        btn_copy.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_copy.clicked.connect(self._copy_hwid)
        hw_row.addWidget(self.ed_hwid)
        hw_row.addWidget(btn_copy)
        lay.addLayout(hw_row)

        lbl_k = QLabel("授权卡密")
        lbl_k.setStyleSheet("font-size: 12px; font-weight: 600; color: #52525B;")
        lay.addWidget(lbl_k)

        self.ed_key = QLineEdit()
        self.ed_key.setPlaceholderText("粘贴卡密 (MD-...)")
        self.ed_key.setFixedHeight(38)
        self.ed_key.returnPressed.connect(self._on_activate)
        lay.addWidget(self.ed_key)

        self.lbl_msg = QLabel(initial_msg)
        self.lbl_msg.setWordWrap(True)
        self.lbl_msg.setStyleSheet("font-size: 12px; color: #DC2626;")
        lay.addWidget(self.lbl_msg)

        btn_act = QPushButton("立即激活")
        btn_act.setObjectName("BtnDark")
        btn_act.setFixedHeight(40)
        btn_act.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_act.clicked.connect(self._on_activate)
        lay.addWidget(btn_act)

        outer.addWidget(card)

    def _copy_hwid(self):
        QApplication.clipboard().setText(self.hwid)
        self.lbl_msg.setStyleSheet("font-size: 12px; color: #059669;")
        self.lbl_msg.setText("已复制本机机器码到剪贴板")

    def _on_activate(self):
        key = self.ed_key.text().strip()
        if not key:
            self.lbl_msg.setStyleSheet("font-size: 12px; color: #DC2626;")
            self.lbl_msg.setText("请输入卡密")
            return
        self.lbl_msg.setStyleSheet("font-size: 12px; color: #52525B;")
        self.lbl_msg.setText("正在连接云端验证...")
        QApplication.processEvents()

        ok, msg = self.cloud.activate(key)
        if not ok:
            self.lbl_msg.setStyleSheet("font-size: 12px; color: #DC2626;")
            self.lbl_msg.setText(msg)
            return
        self.license_info = self.cloud.info
        self.accept()


# ============================================================================
# 主窗口（现代消费级双栏多账号桌面端）
# ============================================================================
class MainWindow(QMainWindow):
    def __init__(self, cloud: CC.CloudSession):
        super().__init__()
        self.setWindowTitle("马到成功 · 智能策略桌面端")
        self.resize(1220, 780)
        self.setMinimumSize(1040, 680)

        self.cloud = cloud
        self.license_info = cloud.info or {}
        self.daily = self._load_daily_stats()
        self.latest_jackpots = {}
        self._jp_probe_worker = None

        self.accounts: dict[str, AccountState] = {}
        self.current_acc_id: str | None = None
        self.cfg = {
            "hands": 100,
            "bet": 100,
            "use_sl": False,
            "stop_loss": 5000,
            "use_tp": False,
            "take_profit": 50000,
            "snipe_enabled": False,
            "snipe_grand": 2200000,
            "snipe_major": 450000,
            "accounts": [],
            "current_acc": "",
        }

        self._load_config()
        self._build_ui()
        self._apply_style()
        self._refresh_all_ui()

        # 空闲状态下每 1 分钟自动刷新一次奖池水位
        self._jp_timer = QTimer(self)
        self._jp_timer.setInterval(60_000)
        self._jp_timer.timeout.connect(self._poll_idle_jackpots)
        self._jp_timer.start()
        QTimer.singleShot(1200, self._poll_idle_jackpots)

    # ---------- UI 构建 ----------
    def _build_ui(self):
        root = QWidget()
        root.setObjectName("Root")
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ================= 左侧现代导航 + 账号切换 + 控制栏 =================
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(252)
        sb = QVBoxLayout(sidebar)
        sb.setContentsMargins(20, 22, 20, 20)
        sb.setSpacing(14)

        brand_row = QHBoxLayout()
        brand_row.setSpacing(10)
        logo = QLabel("♠")
        logo.setObjectName("LogoIcon")
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo.setFixedSize(36, 36)
        brand_txt = QVBoxLayout()
        brand_txt.setSpacing(1)
        b_name = QLabel("马到成功")
        b_name.setObjectName("BrandName")
        b_sub = QLabel("多账号策略终端")
        b_sub.setObjectName("BrandSub")
        brand_txt.addWidget(b_name)
        brand_txt.addWidget(b_sub)
        brand_row.addWidget(logo)
        brand_row.addLayout(brand_txt)
        brand_row.addStretch()
        sb.addLayout(brand_row)

        # 当前视角账号快速切换器
        acc_lbl = QLabel("当前查看账号")
        acc_lbl.setObjectName("SideLabel")
        self.cmb_account = QComboBox()
        self.cmb_account.setFixedHeight(36)
        self.cmb_account.currentIndexChanged.connect(self._on_account_combo_changed)
        sb.addWidget(acc_lbl)
        sb.addWidget(self.cmb_account)

        # 状态胶囊
        self.lbl_status = QLabel("● 已就绪")
        self.lbl_status.setObjectName("PillIdle")
        self.lbl_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sb.addWidget(self.lbl_status)

        # 导航菜单
        nav_box = QVBoxLayout()
        nav_box.setSpacing(4)
        self.nav_btns = []
        for idx, label in enumerate(("  实盘概览", "  历史记录", "  多账号与风控")):
            btn = QPushButton(label)
            btn.setObjectName("NavBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda checked, i=idx: self._switch_page(i))
            nav_box.addWidget(btn)
            self.nav_btns.append(btn)
        sb.addLayout(nav_box)

        sb.addStretch()

        # 底部运行控制卡片（控制当前选中账号）
        ctrl = QFrame()
        ctrl.setObjectName("SideCtrl")
        cl = QVBoxLayout(ctrl)
        cl.setContentsMargins(14, 14, 14, 14)
        cl.setSpacing(10)

        row_h = QHBoxLayout()
        lh = QLabel("计划手数"); lh.setObjectName("SideLabel")
        self.sp_hands = QSpinBox()
        self.sp_hands.setRange(1, 100000)
        self.sp_hands.setSingleStep(50)
        self.sp_hands.setValue(int(self.cfg.get("hands", 100)))
        self.sp_hands.setFixedWidth(96)
        row_h.addWidget(lh); row_h.addStretch(); row_h.addWidget(self.sp_hands)
        cl.addLayout(row_h)

        row_b = QHBoxLayout()
        lb = QLabel("单手注额"); lb.setObjectName("SideLabel")
        self.sp_bet = QSpinBox()
        self.sp_bet.setRange(100, 10000)
        self.sp_bet.setSingleStep(100)
        self.sp_bet.setValue(int(self.cfg.get("bet", 100)))
        self.sp_bet.setFixedWidth(96)
        row_b.addWidget(lb); row_b.addStretch(); row_b.addWidget(self.sp_bet)
        cl.addLayout(row_b)

        self.btn_start = QPushButton("开始运行当前账号")
        self.btn_start.setObjectName("BtnPrimary")
        self.btn_start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_start.setFixedHeight(38)
        self.btn_start.clicked.connect(self._on_start_current)
        cl.addWidget(self.btn_start)

        sub_btns = QHBoxLayout()
        sub_btns.setSpacing(8)
        self.btn_pause = QPushButton("暂停")
        self.btn_pause.setObjectName("BtnSoft")
        self.btn_pause.setEnabled(False)
        self.btn_pause.setFixedHeight(34)
        self.btn_pause.clicked.connect(self._on_pause_current)

        self.btn_stop = QPushButton("停止")
        self.btn_stop.setObjectName("BtnSoftDanger")
        self.btn_stop.setEnabled(False)
        self.btn_stop.setFixedHeight(34)
        self.btn_stop.clicked.connect(self._on_stop_current)

        sub_btns.addWidget(self.btn_pause)
        sub_btns.addWidget(self.btn_stop)
        cl.addLayout(sub_btns)

        sb.addWidget(ctrl)
        outer.addWidget(sidebar)

        # ================= 右侧主内容栈 =================
        self.stack = QStackedWidget()
        self.stack.setObjectName("MainStage")
        outer.addWidget(self.stack, 1)

        self._build_overview_page()
        self._build_history_page()
        self._build_accounts_page()
        self._switch_page(0)

    # ---------- 页面 1：实盘概览 ----------
    def _build_overview_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(26, 22, 26, 22)
        lay.setSpacing(16)

        hdr = QHBoxLayout()
        t_col = QVBoxLayout()
        t_col.setSpacing(2)
        lbl_h = QLabel("实盘概览")
        lbl_h.setObjectName("PageTitle")
        self.lbl_acct_sub = QLabel("请先在「多账号与风控」中添加账号")
        self.lbl_acct_sub.setObjectName("PageSub")
        t_col.addWidget(lbl_h)
        t_col.addWidget(self.lbl_acct_sub)
        hdr.addLayout(t_col)
        hdr.addStretch()

        self.btn_snipe_toggle = QPushButton("🎯 高奖池狙击: 关")
        self.btn_snipe_toggle.setObjectName("BtnOutline")
        self.btn_snipe_toggle.setCheckable(True)
        self.btn_snipe_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_snipe_toggle.toggled.connect(self._on_snipe_quick_toggled)

        self.btn_clear = QPushButton("清空当前账号数据")
        self.btn_clear.setObjectName("BtnOutline")
        self.btn_clear.clicked.connect(self._on_clear_current)
        hdr.addWidget(self.btn_snipe_toggle)
        hdr.addWidget(self.btn_clear)
        lay.addLayout(hdr)

        # 5 张核心白卡
        kpi = QHBoxLayout()
        kpi.setSpacing(12)
        self.card_bal = MetricCard("当前余额", "—", "起始余额 —")
        self.card_pnl = MetricCard("本次净盈亏", "0", "投入 0 · RTP 0.0%")
        self.card_day_win = MetricCard("今日总盈利", "+0", "今日共 0 手")
        self.card_day_loss = MetricCard("今日总亏损", "-0", "今日净 0")
        self.card_prog = MetricCard("执行进度", "0 / 0", "等待启动")
        for c in (self.card_bal, self.card_pnl, self.card_day_win, self.card_day_loss, self.card_prog):
            kpi.addWidget(c)
        lay.addLayout(kpi)

        self.progress = QProgressBar()
        self.progress.setFixedHeight(5)
        self.progress.setTextVisible(False)
        lay.addWidget(self.progress)

        # 中间视觉双卡
        mid = QHBoxLayout()
        mid.setSpacing(16)

        card_deck = QFrame()
        card_deck.setObjectName("WhiteCard")
        add_soft_shadow(card_deck, blur=16, y=2, alpha=10)
        dl = QVBoxLayout(card_deck)
        dl.setContentsMargins(20, 16, 20, 18)
        dl.setSpacing(12)

        dh = QHBoxLayout()
        lbl_d = QLabel("最新一手牌面")
        lbl_d.setObjectName("CardHeader")
        self.lbl_hand_badge = QLabel("等待发牌")
        self.lbl_hand_badge.setObjectName("TagNeutral")
        dh.addWidget(lbl_d); dh.addStretch(); dh.addWidget(self.lbl_hand_badge)
        dl.addLayout(dh)

        c_row = QHBoxLayout()
        c_row.setSpacing(10)
        c_row.addStretch()
        self.poker_cards = [PokerCardWidget() for _ in range(5)]
        for pc in self.poker_cards:
            c_row.addWidget(pc)
        c_row.addStretch()
        dl.addLayout(c_row)

        card_chart = QFrame()
        card_chart.setObjectName("WhiteCard")
        add_soft_shadow(card_chart, blur=16, y=2, alpha=10)
        cl = QVBoxLayout(card_chart)
        cl.setContentsMargins(20, 16, 20, 16)
        cl.setSpacing(8)
        ch = QHBoxLayout()
        lbl_c = QLabel("余额走势")
        lbl_c.setObjectName("CardHeader")
        self.lbl_speed = QLabel("—")
        self.lbl_speed.setObjectName("MutedSmall")
        ch.addWidget(lbl_c); ch.addStretch(); ch.addWidget(self.lbl_speed)
        cl.addLayout(ch)
        self.equity_chart = EquityChartWidget()
        cl.addWidget(self.equity_chart)

        mid.addWidget(card_deck, 11)
        mid.addWidget(card_chart, 10)
        lay.addLayout(mid)

        # 底部双卡
        bot = QHBoxLayout()
        bot.setSpacing(16)

        card_recent = QFrame()
        card_recent.setObjectName("WhiteCard")
        add_soft_shadow(card_recent, blur=16, y=2, alpha=10)
        rl = QVBoxLayout(card_recent)
        rl.setContentsMargins(20, 16, 20, 16)
        rl.setSpacing(10)
        rh = QHBoxLayout()
        lbl_r = QLabel("最近手牌动态")
        lbl_r.setObjectName("CardHeader")
        btn_more = QPushButton("查看全部 →")
        btn_more.setObjectName("BtnLink")
        btn_more.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_more.clicked.connect(lambda: self._switch_page(1))
        rh.addWidget(lbl_r); rh.addStretch(); rh.addWidget(btn_more)
        rl.addLayout(rh)

        self.tbl_recent = QTableWidget(0, 5)
        self.tbl_recent.setHorizontalHeaderLabels(["#", "算法留牌", "终局手牌", "结果", "盈亏/赔付"])
        self.tbl_recent.verticalHeader().setVisible(False)
        self.tbl_recent.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl_recent.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.tbl_recent.setShowGrid(False)
        self.tbl_recent.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        deg = CardTextDelegate(self.tbl_recent)
        self.tbl_recent.setItemDelegateForColumn(1, deg)
        self.tbl_recent.setItemDelegateForColumn(2, deg)
        rhdr = self.tbl_recent.horizontalHeader()
        rhdr.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        rhdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.tbl_recent.setColumnWidth(0, 36)
        self.tbl_recent.setColumnWidth(2, 168)
        self.tbl_recent.setColumnWidth(3, 76)
        self.tbl_recent.setColumnWidth(4, 102)
        rl.addWidget(self.tbl_recent)

        card_log = QFrame()
        card_log.setObjectName("WhiteCard")
        add_soft_shadow(card_log, blur=16, y=2, alpha=10)
        ll = QVBoxLayout(card_log)
        ll.setContentsMargins(20, 16, 20, 16)
        ll.setSpacing(10)
        lbl_l = QLabel("运行动态")
        lbl_l.setObjectName("CardHeader")
        ll.addWidget(lbl_l)
        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        ll.addWidget(self.txt_log)

        bot.addWidget(card_recent, 15)
        bot.addWidget(card_log, 7)
        lay.addLayout(bot, 1)

        self.stack.addWidget(page)

    # ---------- 页面 2：历史记录 ----------
    def _build_history_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(26, 22, 26, 22)
        lay.setSpacing(16)

        hdr = QHBoxLayout()
        t_col = QVBoxLayout()
        t_col.setSpacing(2)
        lbl_h = QLabel("历史记录与分布")
        lbl_h.setObjectName("PageTitle")
        self.lbl_hist_sub = QLabel("累计 0 手记录")
        self.lbl_hist_sub.setObjectName("PageSub")
        t_col.addWidget(lbl_h); t_col.addWidget(self.lbl_hist_sub)
        hdr.addLayout(t_col); hdr.addStretch()

        self.btn_export = QPushButton("导出当前账号 CSV")
        self.btn_export.setObjectName("BtnOutline")
        self.btn_export.clicked.connect(self._on_export)
        hdr.addWidget(self.btn_export)
        lay.addLayout(hdr)

        body = QHBoxLayout()
        body.setSpacing(16)

        card_tbl = QFrame()
        card_tbl.setObjectName("WhiteCard")
        add_soft_shadow(card_tbl, blur=16, y=2, alpha=10)
        tl = QVBoxLayout(card_tbl)
        tl.setContentsMargins(16, 16, 16, 16)

        self.tbl_hands = QTableWidget(0, 8)
        self.tbl_hands.setHorizontalHeaderLabels(
            ["#", "初始手牌", "算法留牌", "终局手牌", "牌型", "赔付", "奖池", "余额"]
        )
        self.tbl_hands.verticalHeader().setVisible(False)
        self.tbl_hands.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl_hands.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tbl_hands.setShowGrid(False)
        self.tbl_hands.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        deg = CardTextDelegate(self.tbl_hands)
        for col in (1, 2, 3):
            self.tbl_hands.setItemDelegateForColumn(col, deg)
        hh = self.tbl_hands.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        for col in (1, 2, 3):
            hh.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        for col, w in ((0, 42), (4, 86), (5, 64), (6, 58), (7, 74)):
            self.tbl_hands.setColumnWidth(col, w)
        tl.addWidget(self.tbl_hands)

        card_st = QFrame()
        card_st.setObjectName("WhiteCard")
        card_st.setFixedWidth(260)
        add_soft_shadow(card_st, blur=16, y=2, alpha=10)
        sl = QVBoxLayout(card_st)
        sl.setContentsMargins(16, 16, 16, 16)
        sl.setSpacing(10)
        lbl_s = QLabel("牌型统计")
        lbl_s.setObjectName("CardHeader")
        sl.addWidget(lbl_s)

        self.tbl_stats = QTableWidget(len(HAND_ORDER), 3)
        self.tbl_stats.setHorizontalHeaderLabels(["牌型", "次数", "占比"])
        self.tbl_stats.verticalHeader().setVisible(False)
        self.tbl_stats.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl_stats.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.tbl_stats.setShowGrid(False)
        self.tbl_stats.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sh = self.tbl_stats.horizontalHeader()
        sh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        sh.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        sh.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.tbl_stats.setColumnWidth(1, 44)
        self.tbl_stats.setColumnWidth(2, 54)
        for row, k in enumerate(HAND_ORDER):
            it0 = QTableWidgetItem(f"{HAND_CN[k]} ({HAND_MULT[k]})")
            it1 = QTableWidgetItem("0")
            it1.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            it2 = QTableWidgetItem("0.0%")
            it2.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.tbl_stats.setItem(row, 0, it0)
            self.tbl_stats.setItem(row, 1, it1)
            self.tbl_stats.setItem(row, 2, it2)
            self.tbl_stats.setRowHeight(row, 34)
        sl.addWidget(self.tbl_stats)

        body.addWidget(card_tbl, 1)
        body.addWidget(card_st)
        lay.addLayout(body, 1)

        self.stack.addWidget(page)

    # ---------- 页面 3：多账号管理与风控 ----------
    def _build_accounts_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(26, 22, 26, 22)
        lay.setSpacing(14)

        hdr = QHBoxLayout()
        t_col = QVBoxLayout()
        t_col.setSpacing(2)
        lbl_h = QLabel("多账号与风控管理")
        lbl_h.setObjectName("PageTitle")
        lbl_s = QLabel("支持添加多个 iBox 账号并发挂机，所有配置自动加密/持久化保存在本地")
        lbl_s.setObjectName("PageSub")
        t_col.addWidget(lbl_h); t_col.addWidget(lbl_s)
        hdr.addLayout(t_col); hdr.addStretch()

        self.btn_start_all = QPushButton("▶ 全部启动")
        self.btn_start_all.setObjectName("BtnPrimary")
        self.btn_start_all.setFixedSize(108, 36)
        self.btn_start_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_start_all.clicked.connect(self._on_start_all)

        self.btn_stop_all = QPushButton("■ 全部停止")
        self.btn_stop_all.setObjectName("BtnSoftDanger")
        self.btn_stop_all.setFixedSize(100, 36)
        self.btn_stop_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stop_all.clicked.connect(self._on_stop_all)

        hdr.addWidget(self.btn_start_all)
        hdr.addWidget(self.btn_stop_all)
        lay.addLayout(hdr)

        # 1) 授权卡片
        lic_card = QFrame()
        lic_card.setObjectName("WhiteCard")
        add_soft_shadow(lic_card, blur=16, y=2, alpha=10)
        lic_lay = QHBoxLayout(lic_card)
        lic_lay.setContentsMargins(20, 14, 20, 14)
        lic_txt = QVBoxLayout()
        lic_txt.setSpacing(2)
        self.lbl_lic_title = QLabel("软件授权：已激活")
        self.lbl_lic_title.setObjectName("CardHeader")
        self.lbl_lic_sub = QLabel(f"本机机器码 {LM.get_hwid()}")
        self.lbl_lic_sub.setObjectName("MutedSmall")
        lic_txt.addWidget(self.lbl_lic_title); lic_txt.addWidget(self.lbl_lic_sub)
        btn_rekey = QPushButton("更换卡密")
        btn_rekey.setObjectName("BtnOutline")
        btn_rekey.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_rekey.clicked.connect(self._on_change_license)
        lic_lay.addLayout(lic_txt); lic_lay.addStretch(); lic_lay.addWidget(btn_rekey)
        lay.addWidget(lic_card)

        # 2) 已保存账号列表
        list_card = QFrame()
        list_card.setObjectName("WhiteCard")
        add_soft_shadow(list_card, blur=16, y=2, alpha=10)
        ll = QVBoxLayout(list_card)
        ll.setContentsMargins(20, 14, 20, 14)
        ll.setSpacing(8)
        lh = QHBoxLayout()
        lbl_al = QLabel("已添加账号列表（可同时多开运行）")
        lbl_al.setObjectName("CardHeader")
        self.lbl_acc_count = QLabel("共 0 个账号")
        self.lbl_acc_count.setObjectName("MutedSmall")
        lh.addWidget(lbl_al); lh.addStretch(); lh.addWidget(self.lbl_acc_count)
        ll.addLayout(lh)

        self.tbl_accounts = QTableWidget(0, 7)
        self.tbl_accounts.setHorizontalHeaderLabels(
            ["账号/备注", "Token 有效期", "运行状态", "当前余额", "本次盈亏", "快捷操作", "删除"]
        )
        self.tbl_accounts.verticalHeader().setVisible(False)
        self.tbl_accounts.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl_accounts.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.tbl_accounts.setShowGrid(False)
        ah = self.tbl_accounts.horizontalHeader()
        ah.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        ah.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col, w in ((1, 128), (2, 108), (3, 86), (4, 82), (5, 142), (6, 56)):
            self.tbl_accounts.setColumnWidth(col, w)
        self.tbl_accounts.setMinimumHeight(180)
        ll.addWidget(self.tbl_accounts)
        lay.addWidget(list_card, 1)

        # 3) 底部左右双卡：添加/更新账号 + 全局风控
        bot = QHBoxLayout()
        bot.setSpacing(14)

        add_card = QFrame()
        add_card.setObjectName("WhiteCard")
        add_soft_shadow(add_card, blur=16, y=2, alpha=10)
        al = QVBoxLayout(add_card)
        al.setContentsMargins(20, 16, 20, 16)
        al.setSpacing(10)
        al.addWidget(self._field_label("添加或更新账号"))

        jwt_row = QHBoxLayout()
        self.ed_jwt = QLineEdit()
        self.ed_jwt.setPlaceholderText("粘贴 iBox JWT Token (eyJ...)，将自动识别手机号")
        self.ed_jwt.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_jwt.setFixedHeight(36)
        self.ed_jwt.textChanged.connect(self._on_jwt_changed)
        self.btn_eye = QPushButton("显示")
        self.btn_eye.setObjectName("BtnOutline")
        self.btn_eye.setCheckable(True)
        self.btn_eye.setFixedSize(58, 36)
        self.btn_eye.toggled.connect(
            lambda c: (
                self.ed_jwt.setEchoMode(QLineEdit.EchoMode.Normal if c else QLineEdit.EchoMode.Password),
                self.btn_eye.setText("隐藏" if c else "显示"),
            )
        )
        jwt_row.addWidget(self.ed_jwt); jwt_row.addWidget(self.btn_eye)
        al.addLayout(jwt_row)

        self.lbl_jwt_info = QLabel("")
        self.lbl_jwt_info.setObjectName("MutedSmall")
        al.addWidget(self.lbl_jwt_info)

        u_row = QHBoxLayout()
        self.ed_user = QLineEdit()
        self.ed_user.setPlaceholderText("手机号（自动识别）")
        self.ed_user.setFixedHeight(36)
        self.ed_note = QLineEdit()
        self.ed_note.setPlaceholderText("备注（可选，如大号/小号）")
        self.ed_note.setFixedHeight(36)
        self.btn_add_acc = QPushButton("保存账号")
        self.btn_add_acc.setObjectName("BtnPrimary")
        self.btn_add_acc.setFixedSize(96, 36)
        self.btn_add_acc.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_add_acc.clicked.connect(self._on_add_or_update_account)
        u_row.addWidget(self.ed_user, 1)
        u_row.addWidget(self.ed_note, 1)
        u_row.addWidget(self.btn_add_acc)
        al.addLayout(u_row)

        # 全局风控卡片
        risk_card = QFrame()
        risk_card.setObjectName("WhiteCard")
        risk_card.setFixedWidth(310)
        add_soft_shadow(risk_card, blur=16, y=2, alpha=10)
        rkl = QVBoxLayout(risk_card)
        rkl.setContentsMargins(20, 16, 20, 16)
        rkl.setSpacing(10)
        rkl.addWidget(self._field_label("自动风控（对全部账号生效）"))

        sl_row = QHBoxLayout()
        self.chk_sl = QCheckBox("止损余额 ≤")
        self.sp_sl = QSpinBox()
        self.sp_sl.setRange(0, 10000000)
        self.sp_sl.setSingleStep(1000)
        self.sp_sl.setFixedSize(110, 32)
        self.chk_sl.toggled.connect(self.sp_sl.setEnabled)
        sl_row.addWidget(self.chk_sl); sl_row.addStretch(); sl_row.addWidget(self.sp_sl)
        rkl.addLayout(sl_row)

        tp_row = QHBoxLayout()
        self.chk_tp = QCheckBox("止盈余额 ≥")
        self.sp_tp = QSpinBox()
        self.sp_tp.setRange(0, 10000000)
        self.sp_tp.setSingleStep(1000)
        self.sp_tp.setFixedSize(110, 32)
        self.chk_tp.toggled.connect(self.sp_tp.setEnabled)
        tp_row.addWidget(self.chk_tp); tp_row.addStretch(); tp_row.addWidget(self.sp_tp)
        rkl.addLayout(tp_row)

        sep_rk = QFrame()
        sep_rk.setFrameShape(QFrame.Shape.HLine)
        sep_rk.setStyleSheet("background-color: #F1F5F9; max-height: 1px; border: none;")
        rkl.addWidget(sep_rk)

        self.chk_snipe = QCheckBox("仅高奖池狙击（低水位休眠）")
        rkl.addWidget(self.chk_snipe)

        # 三档预设单选
        self.snipe_presets = [
            ("平衡", 2200000, 450000),
            ("稳健", 2600000, 550000),
            ("巅峰", 3000000, 700000),
        ]
        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)
        self.snipe_preset_group = QButtonGroup(self)
        self.snipe_preset_btns = []
        for idx, (pname, pg, pm) in enumerate(self.snipe_presets):
            rb = QRadioButton(pname)
            rb.setToolTip(f"Grand ≥ {pg//10000}万, Major ≥ {pm//10000}万")
            rb.clicked.connect(lambda _, g=pg, m=pm: self._apply_snipe_preset(g, m))
            self.snipe_preset_group.addButton(rb, idx)
            self.snipe_preset_btns.append(rb)
            preset_row.addWidget(rb)
        preset_row.addStretch()
        self.chk_snipe.toggled.connect(lambda c: [b.setEnabled(c) for b in self.snipe_preset_btns])
        rkl.addLayout(preset_row)

        sg_row = QHBoxLayout()
        sg_lbl = QLabel("Grand ≥"); sg_lbl.setObjectName("MutedSmall")
        self.sp_snipe_grand = QSpinBox()
        self.sp_snipe_grand.setRange(0, 100000000)
        self.sp_snipe_grand.setSingleStep(100000)
        self.sp_snipe_grand.setFixedSize(110, 30)
        self.sp_snipe_grand.valueChanged.connect(self._sync_snipe_preset_selection)
        self.chk_snipe.toggled.connect(self.sp_snipe_grand.setEnabled)
        sg_row.addWidget(sg_lbl); sg_row.addStretch(); sg_row.addWidget(self.sp_snipe_grand)
        rkl.addLayout(sg_row)

        sm_row = QHBoxLayout()
        sm_lbl = QLabel("Major ≥"); sm_lbl.setObjectName("MutedSmall")
        self.sp_snipe_major = QSpinBox()
        self.sp_snipe_major.setRange(0, 100000000)
        self.sp_snipe_major.setSingleStep(50000)
        self.sp_snipe_major.setFixedSize(110, 30)
        self.sp_snipe_major.valueChanged.connect(self._sync_snipe_preset_selection)
        self.chk_snipe.toggled.connect(self.sp_snipe_major.setEnabled)
        sm_row.addWidget(sm_lbl); sm_row.addStretch(); sm_row.addWidget(self.sp_snipe_major)
        rkl.addLayout(sm_row)

        btn_save_risk = QPushButton("保存风控与狙击设置")
        btn_save_risk.setObjectName("BtnOutline")
        btn_save_risk.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_save_risk.clicked.connect(self._on_save_risk)
        rkl.addWidget(btn_save_risk)

        bot.addWidget(add_card, 1)
        bot.addWidget(risk_card)
        lay.addLayout(bot)

        self.stack.addWidget(page)

    def _field_label(self, text):
        l = QLabel(text)
        l.setObjectName("FieldLabel")
        return l

    def _apply_style(self):
        self.setStyleSheet("""
            QMainWindow, QWidget#Root, QStackedWidget#MainStage {
                background-color: #F5F5F7;
                color: #18181B;
                font-family: "PingFang SC", "Microsoft YaHei UI", "Segoe UI", -apple-system, sans-serif;
                font-size: 13px;
            }
            QLabel, QCheckBox, QRadioButton {
                background-color: transparent;
                color: #18181B;
            }
            QFrame#Sidebar {
                background-color: #FFFFFF;
                border-right: 1px solid #EAECEF;
            }
            QLabel#LogoIcon {
                background-color: #18181B;
                color: #FFFFFF;
                border-radius: 10px;
                font-size: 18px;
                font-weight: 700;
            }
            QLabel#BrandName { color: #18181B; font-size: 16px; font-weight: 700; }
            QLabel#BrandSub { color: #71717A; font-size: 11px; }
            QLabel#PageTitle { color: #18181B; font-size: 20px; font-weight: 700; }
            QLabel#PageSub, QLabel#MutedSmall { color: #71717A; font-size: 12px; }
            QLabel#CardHeader, QLabel#FieldLabel { color: #18181B; font-size: 14px; font-weight: 600; }
            QLabel#SideLabel { color: #52525B; font-size: 12px; font-weight: 500; }
            QFrame#WhiteCard {
                background-color: #FFFFFF;
                border: 1px solid #ECEEF2;
                border-radius: 14px;
            }
            QFrame#SideCtrl {
                background-color: #FAFAFB;
                border: 1px solid #ECEEF2;
                border-radius: 12px;
            }
            QLabel#MetricTitle { color: #71717A; font-size: 12px; font-weight: 500; }
            QLabel#MetricValue { color: #18181B; font-size: 22px; font-weight: 700; }
            QLabel#MetricSub { color: #A1A1AA; font-size: 11px; }
            QComboBox {
                background-color: #FAFAFB;
                border: 1px solid #E4E4E7;
                border-radius: 8px;
                padding: 5px 10px;
                color: #18181B;
                font-weight: 600;
                font-size: 12px;
            }
            QComboBox:hover { border-color: #A1A1AA; }
            QComboBox::drop-down { border: none; width: 22px; }
            QComboBox QAbstractItemView {
                background-color: #FFFFFF;
                border: 1px solid #E4E4E7;
                selection-background-color: #F4F4F5;
                selection-color: #18181B;
            }
            QPushButton#NavBtn {
                background-color: transparent;
                color: #52525B;
                border: none;
                border-radius: 9px;
                padding: 10px 12px;
                text-align: left;
                font-size: 13px;
                font-weight: 500;
            }
            QPushButton#NavBtn:hover { background-color: #F4F4F5; color: #18181B; }
            QPushButton#NavBtn:checked { background-color: #18181B; color: #FFFFFF; font-weight: 600; }
            QLabel#PillIdle {
                background-color: #F4F4F5; color: #52525B;
                border-radius: 12px; padding: 5px 10px; font-size: 12px; font-weight: 600;
            }
            QLabel#PillRunning {
                background-color: #ECFDF5; color: #059669; border: 1px solid #A7F3D0;
                border-radius: 12px; padding: 5px 10px; font-size: 12px; font-weight: 600;
            }
            QLabel#PillPaused {
                background-color: #FFFBEB; color: #B45309; border: 1px solid #FDE68A;
                border-radius: 12px; padding: 5px 10px; font-size: 12px; font-weight: 600;
            }
            QLabel#PillError {
                background-color: #FEF2F2; color: #DC2626; border: 1px solid #FECACA;
                border-radius: 12px; padding: 5px 10px; font-size: 12px; font-weight: 600;
            }
            QLabel#TagNeutral {
                background-color: #F4F4F5; color: #52525B;
                border-radius: 8px; padding: 3px 10px; font-size: 12px; font-weight: 600;
            }
            QLabel#TagWin {
                background-color: #ECFDF5; color: #059669;
                border-radius: 8px; padding: 3px 10px; font-size: 12px; font-weight: 600;
            }
            QLabel#TagBig {
                background-color: #FFFBEB; color: #B45309; border: 1px solid #FDE68A;
                border-radius: 8px; padding: 3px 10px; font-size: 12px; font-weight: 700;
            }
            QPushButton#BtnPrimary {
                background-color: #18181B; color: #FFFFFF; border: none;
                border-radius: 9px; font-weight: 600; font-size: 12px;
            }
            QPushButton#BtnPrimary:hover { background-color: #27272A; }
            QPushButton#BtnSoft {
                background-color: #FFFFFF; color: #18181B; border: 1px solid #E4E4E7;
                border-radius: 8px; font-weight: 600; font-size: 12px;
            }
            QPushButton#BtnSoft:hover { background-color: #F4F4F5; }
            QPushButton#BtnSoftDanger {
                background-color: #FEF2F2; color: #DC2626; border: 1px solid #FECACA;
                border-radius: 8px; font-weight: 600; font-size: 12px;
            }
            QPushButton#BtnSoftDanger:hover { background-color: #FEE2E2; }
            QPushButton#BtnOutline {
                background-color: #FFFFFF; color: #3F3F46; border: 1px solid #E4E4E7;
                border-radius: 8px; padding: 5px 12px; font-weight: 500; font-size: 12px;
            }
            QPushButton#BtnOutline:hover { background-color: #F4F4F5; }
            QPushButton#BtnLink {
                background: transparent; border: none; color: #71717A; font-size: 12px; font-weight: 500;
            }
            QPushButton#BtnLink:hover { color: #18181B; }
            QPushButton:disabled,
            QPushButton#BtnPrimary:disabled,
            QPushButton#BtnSoft:disabled,
            QPushButton#BtnSoftDanger:disabled {
                background-color: #F4F4F5; color: #A1A1AA; border: 1px solid #E4E4E7;
            }
            QLineEdit, QSpinBox {
                background-color: #FFFFFF; border: 1px solid #E4E4E7; border-radius: 8px;
                padding: 5px 10px; color: #18181B;
                selection-background-color: #18181B; selection-color: #FFFFFF;
            }
            QLineEdit:focus, QSpinBox:focus { border-color: #18181B; }
            QSpinBox::up-button, QSpinBox::down-button { width: 16px; border: none; background: transparent; }
            QTableWidget {
                background-color: #FFFFFF; border: none; color: #27272A; font-size: 12px; outline: none;
            }
            QTableWidget::item { padding: 5px 6px; border-bottom: 1px solid #F4F4F5; }
            QHeaderView::section {
                background-color: #FAFAFB; color: #71717A; border: none;
                border-bottom: 1px solid #ECEEF2; padding: 8px 6px; font-weight: 600; font-size: 11px;
            }
            QTextEdit {
                background-color: #FAFAFB; border: 1px solid #F1F5F9; border-radius: 10px;
                color: #52525B; padding: 10px; font-size: 12px;
            }
            QProgressBar { background-color: #E4E4E7; border: none; border-radius: 2px; }
            QProgressBar::chunk { background-color: #18181B; border-radius: 2px; }
            QScrollBar:vertical { background: transparent; width: 6px; }
            QScrollBar::handle:vertical { background: #D4D4D8; border-radius: 3px; min-height: 24px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
        """)

    # ---------- 配置 & 今日统计持久化（按账号独立统计） ----------
    def _load_daily_stats(self):
        today = datetime.now().strftime("%Y-%m-%d")
        default = {"date": today, "by_acc": {}}
        if os.path.exists(DAILY_PATH):
            try:
                d = json.load(open(DAILY_PATH, encoding="utf-8"))
                if d.get("date") == today and isinstance(d.get("by_acc"), dict):
                    return {"date": today, "by_acc": d["by_acc"]}
            except Exception:
                pass
        return default

    def _get_acc_daily(self, aid: str) -> dict:
        today = datetime.now().strftime("%Y-%m-%d")
        if self.daily.get("date") != today:
            self.daily = {"date": today, "by_acc": {}}
        by_acc = self.daily.setdefault("by_acc", {})
        if aid not in by_acc:
            by_acc[aid] = {"hands": 0, "profit": 0.0, "loss": 0.0}
        return by_acc[aid]

    def _save_daily_stats(self):
        try:
            with open(DAILY_PATH, "w", encoding="utf-8") as f:
                json.dump(self.daily, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _load_config(self):
        if os.path.exists(CONFIG_PATH):
            try:
                saved = json.load(open(CONFIG_PATH, encoding="utf-8"))
                self.cfg.update(saved)
            except Exception:
                pass
        # 兼容老版本单账号配置，自动迁移到 accounts 列表
        raw_accs = list(self.cfg.get("accounts") or [])
        if not raw_accs and self.cfg.get("username") and self.cfg.get("jwt"):
            raw_accs.append({
                "username": self.cfg["username"],
                "jwt": self.cfg["jwt"],
                "note": "默认账号",
            })
        for item in raw_accs:
            u = str(item.get("username", "")).strip()
            j = clean_jwt(item.get("jwt", ""))
            if u and j:
                self.accounts[u] = AccountState(u, j, item.get("note", ""))

        cur = self.cfg.get("current_acc", "")
        if cur in self.accounts:
            self.current_acc_id = cur
        elif self.accounts:
            self.current_acc_id = next(iter(self.accounts))

    def _save_config(self):
        self.cfg["hands"] = self.sp_hands.value()
        self.cfg["bet"] = self.sp_bet.value()
        self.cfg["use_sl"] = self.chk_sl.isChecked()
        self.cfg["stop_loss"] = self.sp_sl.value()
        self.cfg["use_tp"] = self.chk_tp.isChecked()
        self.cfg["take_profit"] = self.sp_tp.value()
        self.cfg["snipe_enabled"] = self.chk_snipe.isChecked()
        self.cfg["snipe_grand"] = self.sp_snipe_grand.value()
        self.cfg["snipe_major"] = self.sp_snipe_major.value()
        self.cfg["current_acc"] = self.current_acc_id or ""
        self.cfg["accounts"] = [
            {"username": a.username, "jwt": a.jwt, "note": a.note}
            for a in self.accounts.values()
        ]
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self.cfg, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    # ---------- 界面刷新 ----------
    def _switch_page(self, idx):
        self.stack.setCurrentIndex(idx)
        for i, b in enumerate(self.nav_btns):
            b.setChecked(i == idx)

    def _refresh_all_ui(self):
        self.chk_sl.setChecked(bool(self.cfg.get("use_sl", False)))
        self.sp_sl.setValue(int(self.cfg.get("stop_loss", 5000)))
        self.sp_sl.setEnabled(self.chk_sl.isChecked())
        self.chk_tp.setChecked(bool(self.cfg.get("use_tp", False)))
        self.sp_tp.setValue(int(self.cfg.get("take_profit", 50000)))
        self.sp_tp.setEnabled(self.chk_tp.isChecked())
        self.chk_snipe.setChecked(bool(self.cfg.get("snipe_enabled", False)))
        self.sp_snipe_grand.setValue(int(self.cfg.get("snipe_grand", 2200000)))
        self.sp_snipe_major.setValue(int(self.cfg.get("snipe_major", 450000)))
        self.sp_snipe_grand.setEnabled(self.chk_snipe.isChecked())
        self.sp_snipe_major.setEnabled(self.chk_snipe.isChecked())
        for rb in self.snipe_preset_btns:
            rb.setEnabled(self.chk_snipe.isChecked())
        self._sync_snipe_preset_selection()
        self._sync_snipe_toggle_btn(self.chk_snipe.isChecked())

        self._refresh_license_ui()
        self._refresh_account_combo()
        self._refresh_accounts_table()
        self._refresh_daily_cards()
        self._render_current_account_view()

    def _refresh_license_ui(self):
        exp_lbl = self.license_info.get("exp_label", "已激活")
        kid = self.license_info.get("id", "—")
        self.lbl_lic_title.setText(f"软件授权：{exp_lbl}")
        self.lbl_lic_sub.setText(f"卡密编号 {kid}  ·  本机机器码 {LM.get_hwid()}")

    def _refresh_daily_cards(self):
        today = datetime.now().strftime("%Y-%m-%d")
        if self.daily.get("date") != today:
            self.daily = {"date": today, "by_acc": {}}
        if not self.current_acc_id:
            self.card_day_win.set_data("+0", "今日共 0 手", color="#059669")
            self.card_day_loss.set_data("-0", "今日净 0", color="#DC2626")
            return
        st = self._get_acc_daily(self.current_acc_id)
        p, l, h = float(st["profit"]), float(st["loss"]), int(st["hands"])
        net = p - l
        self.card_day_win.set_data(f"+{p:.0f}", f"该号今日 {h} 手", color="#059669")
        self.card_day_loss.set_data(f"-{l:.0f}", f"该号今日净 {net:+.0f}", color="#DC2626")

    def _refresh_account_combo(self):
        self.cmb_account.blockSignals(True)
        self.cmb_account.clear()
        if not self.accounts:
            self.cmb_account.addItem("（尚未添加账号）", "")
        else:
            sel_idx = 0
            for idx, (aid, acc) in enumerate(self.accounts.items()):
                tag = "● " if (acc.worker and acc.worker.isRunning()) else ""
                self.cmb_account.addItem(f"{tag}{acc.display_name()}", aid)
                if aid == self.current_acc_id:
                    sel_idx = idx
            self.cmb_account.setCurrentIndex(sel_idx)
        self.cmb_account.blockSignals(False)

    def _on_account_combo_changed(self, idx):
        aid = self.cmb_account.itemData(idx)
        if aid and aid in self.accounts:
            self.current_acc_id = aid
            self._save_config()
            self._render_current_account_view()

    def _refresh_accounts_table(self):
        self.lbl_acc_count.setText(f"共 {len(self.accounts)} 个账号")
        self.tbl_accounts.setRowCount(0)
        self.tbl_accounts.setRowCount(len(self.accounts))
        for row, (aid, acc) in enumerate(self.accounts.items()):
            self.tbl_accounts.setRowHeight(row, 42)
            valid, _, exp, exp_lbl = parse_jwt_meta(acc.jwt)
            is_running = bool(acc.worker and acc.worker.isRunning())

            it0 = QTableWidgetItem(acc.display_name())
            it1 = QTableWidgetItem(exp_lbl)
            it1.setForeground(QColor("#DC2626") if ("过期" in exp_lbl or not valid) else QColor("#059669"))

            it2 = QTableWidgetItem(acc.status_text)
            if acc.status_state == "running":
                it2.setForeground(QColor("#059669"))
            elif acc.status_state == "error":
                it2.setForeground(QColor("#DC2626"))
            else:
                it2.setForeground(QColor("#71717A"))

            bal_txt = f"{acc.balance:.0f}" if acc.balance is not None else "—"
            it3 = QTableWidgetItem(bal_txt)
            it3.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            net = acc.total_ret + acc.total_jack - acc.spent
            pnl_txt = f"{net:+.0f}" if acc.spent > 0 else "—"
            it4 = QTableWidgetItem(pnl_txt)
            it4.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if acc.spent > 0:
                it4.setForeground(QColor("#059669") if net >= 0 else QColor("#DC2626"))

            self.tbl_accounts.setItem(row, 0, it0)
            self.tbl_accounts.setItem(row, 1, it1)
            self.tbl_accounts.setItem(row, 2, it2)
            self.tbl_accounts.setItem(row, 3, it3)
            self.tbl_accounts.setItem(row, 4, it4)

            # 快捷操作：查看 + 启动/停止
            op_box = QWidget()
            op_box.setStyleSheet("background: transparent;")
            ol = QHBoxLayout(op_box)
            ol.setContentsMargins(4, 4, 4, 4)
            ol.setSpacing(6)
            btn_view = QPushButton("查看")
            btn_view.setObjectName("BtnOutline")
            btn_view.setFixedSize(56, 28)
            btn_view.clicked.connect(lambda _, k=aid: self._focus_account(k))

            btn_run = QPushButton("停止" if is_running else "启动")
            btn_run.setObjectName("BtnSoftDanger" if is_running else "BtnPrimary")
            btn_run.setFixedSize(56, 28)
            btn_run.clicked.connect(
                lambda _, k=aid, r=is_running: self._stop_account(k) if r else self._start_account(k)
            )
            ol.addWidget(btn_view); ol.addWidget(btn_run)
            self.tbl_accounts.setCellWidget(row, 5, op_box)

            # 删除按钮
            del_box = QWidget()
            del_box.setStyleSheet("background: transparent;")
            dl = QHBoxLayout(del_box)
            dl.setContentsMargins(4, 4, 4, 4)
            btn_del = QPushButton("删")
            btn_del.setObjectName("BtnOutline")
            btn_del.setFixedSize(36, 28)
            btn_del.setEnabled(not is_running)
            btn_del.clicked.connect(lambda _, k=aid: self._delete_account(k))
            dl.addWidget(btn_del)
            self.tbl_accounts.setCellWidget(row, 6, del_box)

    def _focus_account(self, aid: str):
        if aid in self.accounts:
            self.current_acc_id = aid
            self._refresh_account_combo()
            self._render_current_account_view()
            self._switch_page(0)

    def _set_status_pill(self, text: str, state: str):
        self.lbl_status.setText(f"● {text}")
        m = {"idle": "PillIdle", "running": "PillRunning", "paused": "PillPaused", "error": "PillError"}
        self.lbl_status.setObjectName(m.get(state, "PillIdle"))
        self.lbl_status.style().unpolish(self.lbl_status)
        self.lbl_status.style().polish(self.lbl_status)

    def _refresh_overview_subtitle(self, acc: AccountState):
        running_cnt = sum(1 for a in self.accounts.values() if a.worker and a.worker.isRunning())
        sub_parts = [f"当前视角: {acc.display_name()}"]
        if running_cnt > 0:
            sub_parts.append(f"共 {running_cnt} 个账号正在运行")
        if self.cfg.get("use_sl"):
            sub_parts.append(f"止损≤{self.cfg['stop_loss']}")
        if self.cfg.get("use_tp"):
            sub_parts.append(f"止盈≥{self.cfg['take_profit']}")
        if self.cfg.get("snipe_enabled"):
            sub_parts.append(f"🎯 狙击(G≥{self.cfg['snipe_grand']//10000}万/M≥{self.cfg['snipe_major']//10000}万)")
        if self.latest_jackpots:
            g = self.latest_jackpots.get("Grand", 0)
            m = self.latest_jackpots.get("Major", 0)
            sub_parts.append(f"奖池 G:{g/10000:.1f}万 M:{m/10000:.1f}万")
        self.lbl_acct_sub.setText("  ·  ".join(sub_parts))

    def _poll_idle_jackpots(self):
        if any(a.worker and a.worker.isRunning() for a in self.accounts.values()):
            return
        if self._jp_probe_worker is not None and self._jp_probe_worker.isRunning():
            return
        cand = None
        if self.current_acc_id and self.current_acc_id in self.accounts:
            a = self.accounts[self.current_acc_id]
            ok, _, _, lbl = parse_jwt_meta(a.jwt)
            if ok and "过期" not in lbl:
                cand = a
        if cand is None:
            for a in self.accounts.values():
                ok, _, _, lbl = parse_jwt_meta(a.jwt)
                if ok and "过期" not in lbl:
                    cand = a
                    break
        if cand is None:
            return
        pw = JackpotProbeWorker(self.cloud, cand.jwt, cand.username)
        pw.done_sig.connect(self._on_idle_jackpot)
        pw.finished.connect(self._on_jp_probe_cleanup)
        self._jp_probe_worker = pw
        pw.start()

    def _on_idle_jackpot(self, jp: dict):
        self.latest_jackpots = jp
        acc = self.accounts.get(self.current_acc_id) if self.current_acc_id else None
        if acc:
            self._refresh_overview_subtitle(acc)

    def _on_jp_probe_cleanup(self):
        s = self.sender()
        if s is not None:
            s.deleteLater()
        if s is self._jp_probe_worker:
            self._jp_probe_worker = None

    def _render_current_account_view(self):
        self._refresh_daily_cards()
        acc = self.accounts.get(self.current_acc_id) if self.current_acc_id else None
        if acc is None:
            self._set_status_pill("未配置账号", "idle")
            self.lbl_acct_sub.setText("请先在「多账号与风控」中添加至少一个账号")
            self.card_bal.set_data("—", "起始余额 —")
            self.card_pnl.set_data("0", "投入 0 · RTP 0.0%")
            self.card_prog.set_data("0 / 0", "等待启动")
            self.progress.setValue(0)
            self.lbl_speed.setText("—")
            for pc in self.poker_cards:
                pc.set_card(None)
            self.lbl_hand_badge.setText("等待发牌")
            self.equity_chart.set_series([], None)
            self.tbl_recent.setRowCount(0)
            self.tbl_hands.setRowCount(0)
            self.txt_log.clear()
            self._set_side_buttons(False, False)
            return

        running = bool(acc.worker and acc.worker.isRunning())
        paused = bool(running and acc.worker._paused)
        self._set_side_buttons(running, paused)
        self._set_status_pill(acc.status_text, acc.status_state)

        self._refresh_overview_subtitle(acc)

        bal_s = f"{acc.balance:.0f}" if acc.balance is not None else "—"
        start_s = f"起始余额 {acc.start_balance:.0f}" if acc.start_balance is not None else "起始余额 —"
        self.card_bal.set_data(bal_s, start_s)

        net = acc.total_ret + acc.total_jack - acc.spent
        rtp = (acc.total_ret + acc.total_jack) / acc.spent * 100 if acc.spent else 0.0
        self.card_pnl.set_data(
            f"{net:+.0f}" if acc.spent else "0",
            f"投入 {acc.spent:.0f} · RTP {rtp:.1f}%",
            color=("#059669" if net >= 0 else "#DC2626") if acc.spent else "#18181B",
        )

        n = len(acc.records)
        self.progress.setMaximum(max(1, acc.plan_hands))
        self.progress.setValue(min(n, acc.plan_hands))
        pct = f"完成 {n / acc.plan_hands * 100:.0f}%" if acc.plan_hands else "等待启动"
        self.card_prog.set_data(f"{n} / {acc.plan_hands}", pct if n else acc.status_text)
        self.lbl_hist_sub.setText(f"{acc.display_name()} · 累计 {n} 手记录")

        if n > 0:
            last = acc.last_hand
            self.lbl_speed.setText(f"均值 {acc.total_ms_sum / n:.0f} ms/手 · 决策 {last['calc_ms']:.0f} ms")
            self._render_poker_cards(last)
        else:
            self.lbl_speed.setText("—")
            for pc in self.poker_cards:
                pc.set_card(None)
            self.lbl_hand_badge.setText("等待发牌")
            self.lbl_hand_badge.setObjectName("TagNeutral")
            self.lbl_hand_badge.style().unpolish(self.lbl_hand_badge)
            self.lbl_hand_badge.style().polish(self.lbl_hand_badge)

        self.equity_chart.set_series(acc.equity_points, acc.start_balance)

        # 重绘最近 6 条动态
        self.tbl_recent.setRowCount(0)
        for d in reversed(acc.records[-6:]):
            self._append_recent_row(d, insert_top=False)

        # 重绘完整历史（最多展示末尾 500 条防止切换卡顿，导出 CSV 含全部记录）
        self.tbl_hands.setRowCount(0)
        for d in acc.records[-500:]:
            self._append_history_row(d)
        self.tbl_hands.scrollToBottom()

        # 牌型统计
        for srow, k in enumerate(HAND_ORDER):
            cnt = acc.hand_counts.get(k, 0)
            self.tbl_stats.item(srow, 1).setText(str(cnt))
            self.tbl_stats.item(srow, 2).setText(f"{cnt / n * 100:.1f}%" if n else "0.0%")
            fg = QColor("#18181B") if cnt > 0 else QColor("#A1A1AA")
            self.tbl_stats.item(srow, 0).setForeground(fg)
            self.tbl_stats.item(srow, 1).setForeground(fg)
            self.tbl_stats.item(srow, 2).setForeground(fg)

        # 日志
        self.txt_log.setHtml("<br>".join(acc.logs[-100:]))
        sb = self.txt_log.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _render_poker_cards(self, d: dict):
        init_cards = d.get("init_cards", [])
        final_cards = d.get("final_cards", [])
        keep_set = {init_cards[k] for k in d.get("keep_idx", []) if k < len(init_cards)}
        for idx, pc in enumerate(self.poker_cards):
            if idx < len(final_cards):
                f, s = final_cards[idx]
                pc.set_card(f, s, held=(f, s) in keep_set)
        ht = d["hand_type"]
        is_big = d["base_reward"] >= 1500 or d["jackpot"] > 0
        is_win = (d["base_reward"] + d["jackpot"]) > 0
        badge_txt = f"#{d['index']}  {HAND_CN.get(ht, ht)}"
        if is_win:
            badge_txt += f"  +{int(d['base_reward'])}"
            if d["jackpot"] > 0:
                badge_txt += f" (+{d['jackpot']:.0f}池)"
        self.lbl_hand_badge.setText(badge_txt)
        self.lbl_hand_badge.setObjectName("TagBig" if is_big else ("TagWin" if is_win else "TagNeutral"))
        self.lbl_hand_badge.style().unpolish(self.lbl_hand_badge)
        self.lbl_hand_badge.style().polish(self.lbl_hand_badge)

    def _append_recent_row(self, d: dict, insert_top: bool = True):
        row = 0 if insert_top else self.tbl_recent.rowCount()
        self.tbl_recent.insertRow(row)
        self.tbl_recent.setRowHeight(row, 34)
        ht = d["hand_type"]
        is_big = d["base_reward"] >= 1500 or d["jackpot"] > 0
        is_win = (d["base_reward"] + d["jackpot"]) > 0
        paid_str = f"+{int(d['base_reward'])}" + (f" +{d['jackpot']:.0f}池" if d["jackpot"] else "") if is_win else "—"
        vals = [str(d["index"]), d["kept"] or "(全换)", d["final"], HAND_CN.get(ht, ht), paid_str]
        bg = QColor("#FFFBEB") if is_big else (QColor("#F0FDF4") if is_win else None)
        for col, text in enumerate(vals):
            it = QTableWidgetItem(text)
            if col in (0, 4):
                it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if bg:
                it.setBackground(bg)
            if is_big and col in (3, 4):
                it.setForeground(QColor("#B45309"))
            elif is_win and col in (3, 4):
                it.setForeground(QColor("#059669"))
            elif col == 0:
                it.setForeground(QColor("#A1A1AA"))
            self.tbl_recent.setItem(row, col, it)
        while self.tbl_recent.rowCount() > 6:
            self.tbl_recent.removeRow(6)

    def _append_history_row(self, d: dict):
        row = self.tbl_hands.rowCount()
        self.tbl_hands.insertRow(row)
        self.tbl_hands.setRowHeight(row, 34)
        ht = d["hand_type"]
        is_big = d["base_reward"] >= 1500 or d["jackpot"] > 0
        is_win = (d["base_reward"] + d["jackpot"]) > 0
        bg = QColor("#FFFBEB") if is_big else (QColor("#F0FDF4") if is_win else None)
        vals = [
            str(d["index"]), d["init"], d["kept"] or "(全换)", d["final"],
            HAND_CN.get(ht, ht),
            f"+{int(d['base_reward'])}" if d["base_reward"] else "—",
            f"+{d['jackpot']:.0f}" if d["jackpot"] else "—",
            f"{d['balance']:.0f}",
        ]
        for col, text in enumerate(vals):
            it = QTableWidgetItem(text)
            if col in (0, 5, 6, 7):
                it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if bg:
                it.setBackground(bg)
            if is_big and col in (4, 5, 6):
                it.setForeground(QColor("#B45309"))
            elif is_win and col in (4, 5):
                it.setForeground(QColor("#059669"))
            elif col == 0:
                it.setForeground(QColor("#A1A1AA"))
            self.tbl_hands.setItem(row, col, it)

    def _set_side_buttons(self, running: bool, paused: bool):
        self.btn_start.setEnabled(not running and self.current_acc_id in self.accounts)
        self.btn_pause.setEnabled(running)
        self.btn_pause.setText("继续" if paused else "暂停")
        self.btn_stop.setEnabled(running)
        self.btn_clear.setEnabled(not running and self.current_acc_id in self.accounts)

    # ---------- 账号增删改与风控 ----------
    def _on_jwt_changed(self, text):
        tok = clean_jwt(text)
        if not tok:
            self.lbl_jwt_info.setText("")
            return
        valid, phone, exp, lbl = parse_jwt_meta(tok)
        if phone and phone.isdigit():
            self.ed_user.setText(phone)
        if not valid or "过期" in lbl:
            self.lbl_jwt_info.setStyleSheet("color: #DC2626; font-size: 12px; font-weight: 600;")
            self.lbl_jwt_info.setText(f"Token 状态异常：{lbl}")
        else:
            self.lbl_jwt_info.setStyleSheet("color: #059669; font-size: 12px; font-weight: 600;")
            self.lbl_jwt_info.setText(f"✓ Token 有效 · 账号 {phone or '—'} · {lbl}")

    def _on_add_or_update_account(self):
        jwt = clean_jwt(self.ed_jwt.text())
        user = self.ed_user.text().strip()
        note = self.ed_note.text().strip()
        if not jwt or not user:
            QMessageBox.warning(self, "提示", "请粘贴有效的 JWT Token（将自动识别手机号）。")
            return
        if user in self.accounts:
            acc = self.accounts[user]
            acc.jwt = jwt
            if note:
                acc.note = note
        else:
            self.accounts[user] = AccountState(user, jwt, note)
        self.current_acc_id = user
        self.ed_jwt.clear()
        self.ed_user.clear()
        self.ed_note.clear()
        self._save_config()
        self._refresh_account_combo()
        self._refresh_accounts_table()
        self._render_current_account_view()

    def _delete_account(self, aid: str):
        acc = self.accounts.get(aid)
        if not acc or (acc.worker and acc.worker.isRunning()):
            return
        del self.accounts[aid]
        if self.current_acc_id == aid:
            self.current_acc_id = next(iter(self.accounts), None)
        self._save_config()
        self._refresh_account_combo()
        self._refresh_accounts_table()
        self._render_current_account_view()

    def _apply_snipe_preset(self, grand: int, major: int):
        self.sp_snipe_grand.blockSignals(True)
        self.sp_snipe_major.blockSignals(True)
        self.sp_snipe_grand.setValue(grand)
        self.sp_snipe_major.setValue(major)
        self.sp_snipe_grand.blockSignals(False)
        self.sp_snipe_major.blockSignals(False)
        self._save_config()
        for acc in self.accounts.values():
            if acc.worker and acc.worker.isRunning():
                acc.worker.snipe_grand = grand
                acc.worker.snipe_major = major
        self._render_current_account_view()

    def _sync_snipe_preset_selection(self):
        g = self.sp_snipe_grand.value()
        m = self.sp_snipe_major.value()
        self.snipe_preset_group.setExclusive(False)
        for idx, (_, pg, pm) in enumerate(self.snipe_presets):
            self.snipe_preset_btns[idx].setChecked(g == pg and m == pm)
        self.snipe_preset_group.setExclusive(True)

    def _sync_snipe_toggle_btn(self, checked: bool):
        self.btn_snipe_toggle.blockSignals(True)
        self.btn_snipe_toggle.setChecked(checked)
        self.btn_snipe_toggle.setText("🎯 高奖池狙击: 开" if checked else "🎯 高奖池狙击: 关")
        self.btn_snipe_toggle.setObjectName("BtnPrimary" if checked else "BtnOutline")
        self.btn_snipe_toggle.style().unpolish(self.btn_snipe_toggle)
        self.btn_snipe_toggle.style().polish(self.btn_snipe_toggle)
        self.btn_snipe_toggle.blockSignals(False)

    def _on_snipe_quick_toggled(self, checked: bool):
        self.chk_snipe.setChecked(checked)
        self._sync_snipe_toggle_btn(checked)
        self._save_config()
        for acc in self.accounts.values():
            if acc.worker and acc.worker.isRunning():
                acc.worker.snipe_enabled = checked
                acc.worker.snipe_grand = self.sp_snipe_grand.value()
                acc.worker.snipe_major = self.sp_snipe_major.value()
        self._render_current_account_view()

    def _on_save_risk(self):
        self._sync_snipe_toggle_btn(self.chk_snipe.isChecked())
        self._save_config()
        for acc in self.accounts.values():
            if acc.worker and acc.worker.isRunning():
                acc.worker.snipe_enabled = self.chk_snipe.isChecked()
                acc.worker.snipe_grand = self.sp_snipe_grand.value()
                acc.worker.snipe_major = self.sp_snipe_major.value()
        self._render_current_account_view()
        QMessageBox.information(self, "已保存", "全局止损/止盈与狙击设置已保存。")

    def _on_change_license(self):
        dlg = ActivationDialog(self.cloud, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.license_info = self.cloud.info
            self._refresh_license_ui()

    # ---------- 运行控制（单账号 & 全部并发） ----------
    def _start_account(self, aid: str):
        acc = self.accounts.get(aid)
        if not acc or (acc.worker and acc.worker.isRunning()):
            return
        self._save_config()
        hands = self.sp_hands.value()
        bet = self.sp_bet.value()
        sl = self.sp_sl.value() if self.chk_sl.isChecked() else None
        tp = self.sp_tp.value() if self.chk_tp.isChecked() else None
        snipe_on = self.chk_snipe.isChecked()
        snipe_g = self.sp_snipe_grand.value()
        snipe_m = self.sp_snipe_major.value()

        acc.reset_run_data()
        acc.plan_hands = hands
        acc.bet = bet
        acc.status_text = "正在连接"
        acc.status_state = "paused"

        w = BotWorker(
            aid, self.cloud, acc.jwt, acc.username, hands, bet,
            stop_loss=sl, take_profit=tp,
            snipe_enabled=snipe_on, snipe_grand=snipe_g, snipe_major=snipe_m,
        )
        w.log_sig.connect(self._on_acc_log)
        w.status_sig.connect(self._on_acc_status)
        w.login_sig.connect(self._on_acc_login)
        w.hand_sig.connect(self._on_acc_hand)
        w.jackpot_sig.connect(self._on_acc_jackpot)
        w.finished_sig.connect(self._on_acc_finished)
        w.finished.connect(self._on_worker_cleanup)
        acc.worker = w
        w.start()

        self._refresh_account_combo()
        self._refresh_accounts_table()
        if aid == self.current_acc_id:
            self._render_current_account_view()

    def _stop_account(self, aid: str):
        acc = self.accounts.get(aid)
        if acc and acc.worker and acc.worker.isRunning():
            acc.worker.request_stop()
            self._on_acc_log(aid, "正在安全停止...")

    def _on_start_current(self):
        if not self.current_acc_id or self.current_acc_id not in self.accounts:
            self._switch_page(2)
            QMessageBox.information(self, "提示", "请先添加至少一个账号。")
            return
        self._start_account(self.current_acc_id)

    def _on_pause_current(self):
        acc = self.accounts.get(self.current_acc_id) if self.current_acc_id else None
        if not acc or not acc.worker or not acc.worker.isRunning():
            return
        if not acc.worker._paused:
            acc.worker.set_paused(True)
            self.btn_pause.setText("继续")
            self._on_acc_log(acc.acc_id, "已请求暂停（完成当前手后生效）")
        else:
            acc.worker.set_paused(False)
            self.btn_pause.setText("暂停")
            self._on_acc_log(acc.acc_id, "恢复运行")

    def _on_stop_current(self):
        if self.current_acc_id:
            self._stop_account(self.current_acc_id)
            self.btn_stop.setEnabled(False)

    def _on_start_all(self):
        if not self.accounts:
            QMessageBox.information(self, "提示", "请先添加至少一个账号。")
            return
        started = 0
        for aid, acc in self.accounts.items():
            if not (acc.worker and acc.worker.isRunning()):
                self._start_account(aid)
                started += 1
        if started:
            self._switch_page(0)

    def _on_stop_all(self):
        for aid in list(self.accounts.keys()):
            self._stop_account(aid)

    def _on_clear_current(self):
        acc = self.accounts.get(self.current_acc_id) if self.current_acc_id else None
        if acc and not (acc.worker and acc.worker.isRunning()):
            acc.reset_run_data()
            acc.logs.clear()
            self._render_current_account_view()
            self._refresh_accounts_table()

    def _on_export(self):
        acc = self.accounts.get(self.current_acc_id) if self.current_acc_id else None
        if not acc or not acc.records:
            QMessageBox.information(self, "提示", "当前账号暂无可导出的记录。")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出实盘记录", os.path.join(APP_DIR, f"matdao_{acc.username}.csv"), "CSV Files (*.csv)"
        )
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["手数", "初始手牌", "算法留牌", "终局手牌", "牌型", "基础赔付", "奖池", "余额", "耗时ms"])
            for r in acc.records:
                w.writerow([
                    r["index"], r["init"], r["kept"], r["final"], r["hand_type"],
                    int(r["base_reward"]), int(r["jackpot"]), f"{r['balance']:.2f}", f"{r['total_ms']:.0f}",
                ])
        self._on_acc_log(acc.acc_id, f"已导出 {len(acc.records)} 条记录至 {os.path.basename(path)}")

    # ---------- Worker 信号槽 ----------
    def _on_acc_log(self, aid: str, msg: str):
        acc = self.accounts.get(aid)
        if not acc:
            return
        ts = datetime.now().strftime("%H:%M:%S")
        html = f"<span style='color:#A1A1AA'>{ts}</span>  {msg}"
        acc.logs.append(html)
        if aid == self.current_acc_id:
            self.txt_log.append(html)

    def _on_acc_status(self, aid: str, text: str, state: str):
        acc = self.accounts.get(aid)
        if not acc:
            return
        acc.status_text = text
        acc.status_state = state
        if aid == self.current_acc_id:
            self._set_status_pill(text, state)
        self._refresh_accounts_table()

    def _on_acc_login(self, aid: str, info: dict):
        acc = self.accounts.get(aid)
        if not acc:
            return
        bal = float(info["balance"])
        acc.start_balance = bal
        acc.balance = bal
        acc.equity_points = [bal]
        if aid == self.current_acc_id:
            self.card_bal.set_data(f"{bal:.0f}", f"起始余额 {bal:.0f}")
            self.equity_chart.set_series(acc.equity_points, bal)
        self._refresh_accounts_table()

    def _on_acc_jackpot(self, aid: str, jp: dict):
        self.latest_jackpots = jp
        acc = self.accounts.get(self.current_acc_id) if self.current_acc_id else None
        if acc:
            self._refresh_overview_subtitle(acc)

    def _on_acc_hand(self, aid: str, d: dict):
        acc = self.accounts.get(aid)
        if not acc:
            return
        acc.records.append(d)
        acc.last_hand = d
        acc.balance = d["balance"]
        acc.spent = d["spent"]
        acc.total_ret = d["total_ret"]
        acc.total_jack = d["total_jack"]
        acc.total_ms_sum += d["total_ms"]
        ht = d["hand_type"]
        acc.hand_counts[ht] = acc.hand_counts.get(ht, 0) + 1
        acc.equity_points.append(d["balance"])

        # 按账号独立累加今日总盈利 / 今日总亏损
        st = self._get_acc_daily(aid)
        hand_delta = (d["base_reward"] + d["jackpot"]) - float(d.get("bet", acc.bet))
        st["hands"] = int(st.get("hands", 0)) + 1
        if hand_delta > 0:
            st["profit"] = float(st.get("profit", 0.0)) + hand_delta
        elif hand_delta < 0:
            st["loss"] = float(st.get("loss", 0.0)) + abs(hand_delta)
        self._save_daily_stats()
        if aid == self.current_acc_id:
            self._refresh_daily_cards()

        # 仅当在多账号页时每 5 手刷新一次账号表减少重绘开销
        if self.stack.currentIndex() == 2 and (len(acc.records) % 5 == 0 or len(acc.records) == 1):
            self._refresh_accounts_table()

        if aid != self.current_acc_id:
            return

        n = len(acc.records)
        net = acc.total_ret + acc.total_jack - acc.spent
        rtp = (acc.total_ret + acc.total_jack) / acc.spent * 100 if acc.spent else 0.0
        self.card_bal.set_data(f"{acc.balance:.0f}", f"起始余额 {acc.start_balance:.0f}" if acc.start_balance is not None else "")
        self.card_pnl.set_data(f"{net:+.0f}", f"投入 {acc.spent:.0f} · RTP {rtp:.1f}%", color="#059669" if net >= 0 else "#DC2626")
        self.card_prog.set_data(f"{n} / {acc.plan_hands}", f"完成 {n / acc.plan_hands * 100:.0f}%")
        self.lbl_speed.setText(f"均值 {acc.total_ms_sum / n:.0f} ms/手 · 决策 {d['calc_ms']:.0f} ms")
        self.progress.setValue(min(n, acc.plan_hands))
        self.lbl_hist_sub.setText(f"{acc.display_name()} · 累计 {n} 手记录")

        self._render_poker_cards(d)
        self.equity_chart.set_series(acc.equity_points, acc.start_balance)
        self._append_recent_row(d, insert_top=True)
        self._append_history_row(d)
        self.tbl_hands.scrollToBottom()

        for srow, k in enumerate(HAND_ORDER):
            cnt = acc.hand_counts.get(k, 0)
            self.tbl_stats.item(srow, 1).setText(str(cnt))
            self.tbl_stats.item(srow, 2).setText(f"{cnt / n * 100:.1f}%")
            fg = QColor("#18181B") if cnt > 0 else QColor("#A1A1AA")
            self.tbl_stats.item(srow, 0).setForeground(fg)
            self.tbl_stats.item(srow, 1).setForeground(fg)
            self.tbl_stats.item(srow, 2).setForeground(fg)

    def _on_acc_finished(self, aid: str, reason: str):
        self._on_acc_log(aid, f"运行结束：{reason}")
        if aid == self.current_acc_id:
            self.card_prog.lbl_s.setText(reason)
            self._set_side_buttons(False, False)
        self._refresh_account_combo()
        self._refresh_accounts_table()
        if "积分不足" in reason:
            QMessageBox.warning(self, "积分不足", f"账号 {aid}：{reason}\n\n已安全停止运行。")

    def _on_worker_cleanup(self):
        sender = self.sender()
        if sender is not None:
            for acc in self.accounts.values():
                if acc.worker is sender:
                    acc.worker = None
            sender.deleteLater()
        self._refresh_account_combo()
        self._refresh_accounts_table()
        if self.current_acc_id:
            acc = self.accounts.get(self.current_acc_id)
            if acc:
                running = bool(acc.worker and acc.worker.isRunning())
                self._set_side_buttons(running, bool(running and acc.worker._paused))

    def closeEvent(self, event):
        for acc in self.accounts.values():
            if acc.worker and acc.worker.isRunning():
                acc.worker.request_stop()
        try:
            self.cloud._reset_conn()
        except Exception:
            pass
        for acc in self.accounts.values():
            if acc.worker and acc.worker.isRunning():
                if not acc.worker.wait(4000):
                    acc.worker.terminate()
                    acc.worker.wait(1000)
        if self._jp_probe_worker and self._jp_probe_worker.isRunning():
            self._jp_probe_worker.wait(2000)
        self._save_config()
        event.accept()


def main():
    AD.enforce_or_exit()
    app = QApplication(sys.argv)

    cloud = CC.CloudSession()
    saved_key = CC.load_saved_card_key()
    ok, msg = (False, "")
    if saved_key:
        ok, msg = cloud.activate(saved_key)
    if not ok:
        dlg = ActivationDialog(cloud, initial_msg=msg)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            sys.exit(0)

    win = MainWindow(cloud)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
