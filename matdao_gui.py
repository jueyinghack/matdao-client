#!/usr/bin/env python3
"""
马到成功 —— 现代极简桌面端 (PyQt6)
设计理念：
  - 暖白消费级桌面应用风格（告别暗黑山寨荧光色与传统运维工具感）
  - 左侧轻导航 + 右侧大留白主舞台（控制台 / 历史记录 / 账号与风控 三页分流）
  - 跨平台字体与 PyInstaller 打包兼容（Windows exe / macOS 均清晰美观）
  - 独立后台线程 + 安全生命周期回收（杜绝积分不足等场景闪退）
"""
import asyncio
import base64
import csv
import json
import os
import sys
import time
from datetime import datetime

from PyQt6.QtCore import QPointF, QRectF, Qt, QThread, pyqtSignal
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
    QCheckBox,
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


def add_soft_shadow(widget, blur=18, y=3, alpha=14):
    eff = QGraphicsDropShadowEffect(widget)
    eff.setBlurRadius(blur)
    eff.setOffset(0, y)
    eff.setColor(QColor(15, 23, 42, alpha))
    widget.setGraphicsEffect(eff)


class SmsLoginWorker(QThread):
    done_sig = pyqtSignal(bool, str, str, str)  # ok, msg, phone, token

    def __init__(self, phone: str, code: str):
        super().__init__()
        self.phone = phone
        self.code = code

    def run(self):
        ok, msg, tok = CC.ibox_sms_login(self.phone, self.code)
        self.done_sig.emit(ok, msg, self.phone, tok)


# ============================================================================
# 后台工作线程（安全生命周期管理）
# ============================================================================
class BotWorker(QThread):
    log_sig = pyqtSignal(str)
    status_sig = pyqtSignal(str, str)
    login_sig = pyqtSignal(dict)
    hand_sig = pyqtSignal(dict)
    finished_sig = pyqtSignal(str)

    def __init__(self, cloud: CC.CloudSession, jwt, username, hands, bet, stop_loss=None, take_profit=None):
        super().__init__()
        self.cloud = cloud
        self.jwt = jwt.strip()
        self.username = username.strip()
        self.hands = hands
        self.bet = bet
        self.stop_loss = stop_loss
        self.take_profit = take_profit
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
            self.log_sig.emit(f"连接异常: {e}")
            self.status_sig.emit("连接异常", "error")
            self.finished_sig.emit(f"异常终止: {e}")

    async def _run_async(self):
        ok_sec, sec_msg = AD.check_runtime_security()
        if not ok_sec:
            raise RuntimeError(f"运行环境校验未通过: {sec_msg}")
        if not self.cloud or not self.cloud.session_token or self.cloud.pool is None:
            raise RuntimeError("云端授权会话无效，请重新激活卡密")

        self.status_sig.emit("正在连接", "paused")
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

        try:
            LS = await connect_and_login()
            self.login_sig.emit({
                "user_id": LS.user_id,
                "nickname": LS.nickname,
                "balance": LS.balance,
            })
            self.log_sig.emit(f"已连接账号 {LS.user_id}，起始余额 {LS.balance}")
            self.status_sig.emit("运行中", "running")

            write_log_line("=" * 96)
            write_log_line(
                f"  马到成功 实盘(GUI)   注额 {self.bet}   起始余额 {LS.balance}   计划 {self.hands} 手"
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
                        self.log_sig.emit(stop_reason)
                        break
                while self._paused and not self._stop_req:
                    self.status_sig.emit("已暂停", "paused")
                    await asyncio.sleep(0.15)
                if self._stop_req:
                    stop_reason = f"已手动停止（共 {i - 1} 手）"
                    break
                self.status_sig.emit(f"运行中 {i}/{self.hands}", "running")

                t_hand = time.time()
                cr = None
                for attempt in range(3):
                    try:
                        BR = c.M("common.BetAndDealRequest")()
                        BR.bet_amount = str(self.bet)
                        _, cr = await c.call(ws, cmds["bet"], BR.SerializeToString())
                        break
                    except Exception as e:
                        self.log_sig.emit(f"第 {i} 手网络波动，正在第 {attempt + 1} 次重连...")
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
                        self.status_sig.emit("积分不足", "error")
                    else:
                        stop_reason = f"第 {i} 手下注失败 ({cr.err_code}): {cr.err_msg}"
                        self.status_sig.emit("已停止", "error")
                    self.log_sig.emit(stop_reason)
                    break

                R = c.M("common.BetAndDealResponse")()
                R.ParseFromString(cr.data)
                hand = [(cd.face, cd.suit) for cd in R.cards]

                # 核心决策完全在云端服务器执行（网络抖动自动重试，不轻易中断）
                t_calc0 = time.time()
                try:
                    keep, ev = await asyncio.to_thread(self.cloud.decide, hand)
                except PermissionError as pe:
                    stop_reason = f"云端授权中断：{pe}"
                    self.status_sig.emit("授权失效", "error")
                    self.log_sig.emit(stop_reason)
                    break
                except Exception as ne:
                    self.log_sig.emit(f"第 {i} 手云端超时，正在重试一次: {ne}")
                    try:
                        keep, ev = await asyncio.to_thread(self.cloud.decide, hand)
                    except Exception as ne2:
                        stop_reason = f"云端网络异常：{ne2}"
                        self.status_sig.emit("网络异常", "error")
                        self.log_sig.emit(stop_reason)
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
                        self.log_sig.emit(f"第 {i} 手换牌断线，正在第 {attempt + 1} 次重连...")
                        await connect_and_login()
                if cr is None or not cr.ok:
                    stop_reason = f"第 {i} 手换牌失败" + (f" ({cr.err_code}): {cr.err_msg}" if cr else "（重连失败）")
                    self.log_sig.emit(stop_reason)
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
                        self.log_sig.emit(f"第 {i} 手收分断线，重连补收...")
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

                self.hand_sig.emit({
                    "index": i,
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
                    self.log_sig.emit(stop_reason)
                    break
                if self.take_profit is not None and real_bal >= self.take_profit:
                    stop_reason = f"触发止盈保护：余额 {real_bal:.0f} ≥ {self.take_profit}"
                    self.log_sig.emit(stop_reason)
                    break

            write_log_line("-" * 96)
            write_log_line(
                f"  合计 {sum(stats.values())} 手   投入 {spent:.0f}   返还 {ret:.0f}   "
                f"奖池 {jack:.0f}   净 {ret + jack - spent:+.0f}   "
                f"返还率 {(ret + jack) / spent * 100 if spent else 0:.1f}%"
            )
            write_log_line("=" * 96)
            if not stop_reason.startswith("积分不足") and not stop_reason.startswith("第 "):
                self.status_sig.emit("已就绪", "idle")
            self.finished_sig.emit(stop_reason)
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
# 极简高级实体扑克牌面（暖白轻奢风格）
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

        # 顶部的克制 HOLD 小胶囊
        if self.held and self.face is not None:
            badge = QRectF(18, 0, self.width() - 36, 15)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#18181B"))
            p.drawRoundedRect(badge, 7, 7)
            p.setPen(QColor("#FFFFFF"))
            p.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
            p.drawText(badge, Qt.AlignmentFlag.AlignCenter, "已保留")

        # 空槽位
        if self.face is None:
            p.setPen(QPen(QColor("#E2E5EB"), 1.2, Qt.PenStyle.DashLine))
            p.setBrush(QColor("#FAFAFB"))
            p.drawRoundedRect(rect, 11, 11)
            p.setPen(QColor("#CBD5E1"))
            p.setFont(QFont("Segoe UI", 16))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, "♠")
            return

        # 柔和投影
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

            # 右下角大花色水印感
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

    def reset(self, start_bal=None):
        self.points = [start_bal] if start_bal is not None else []
        self.baseline = start_bal
        self.update()

    def add_point(self, val):
        if self.baseline is None:
            self.baseline = val
        self.points.append(val)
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
# 表格花色着色委托（浅色高对比、克制舒适）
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
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(6)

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
            f"color: {c}; font-size: 24px; font-weight: 700; background: transparent;"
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
# 主窗口（现代消费级双栏桌面端）
# ============================================================================
class MainWindow(QMainWindow):
    def __init__(self, cloud: CC.CloudSession):
        super().__init__()
        self.setWindowTitle("马到成功 · 智能策略桌面端")
        self.resize(1180, 760)
        self.setMinimumSize(1020, 680)

        self.cloud = cloud
        self.license_info = cloud.info or {}

        self.worker = None
        self.sms_worker = None
        self.records = []
        self.hand_counts = {k: 0 for k in HAND_ORDER}
        self.total_ms_sum = 0.0
        self.start_balance = None
        self.daily = self._load_daily_stats()
        self.cfg = {
            "jwt": "",
            "username": "",
            "hands": 100,
            "bet": 100,
            "use_sl": False,
            "stop_loss": 5000,
            "use_tp": False,
            "take_profit": 50000,
        }

        self._load_config()
        self._build_ui()
        self._apply_style()
        self._sync_settings_ui()

    def _build_ui(self):
        root = QWidget()
        root.setObjectName("Root")
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ================= 左侧现代导航 + 控制栏 =================
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(248)
        sb = QVBoxLayout(sidebar)
        sb.setContentsMargins(20, 24, 20, 20)
        sb.setSpacing(16)

        # 品牌头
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
        b_sub = QLabel("智能策略助手")
        b_sub.setObjectName("BrandSub")
        brand_txt.addWidget(b_name)
        brand_txt.addWidget(b_sub)
        brand_row.addWidget(logo)
        brand_row.addLayout(brand_txt)
        brand_row.addStretch()
        sb.addLayout(brand_row)

        # 状态胶囊
        self.lbl_status = QLabel("● 已就绪")
        self.lbl_status.setObjectName("PillIdle")
        self.lbl_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sb.addWidget(self.lbl_status)

        # 导航菜单
        nav_box = QVBoxLayout()
        nav_box.setSpacing(4)
        self.nav_btns = []
        for idx, label in enumerate(("  实盘概览", "  历史记录", "  账号与风控")):
            btn = QPushButton(label)
            btn.setObjectName("NavBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda checked, i=idx: self._switch_page(i))
            nav_box.addWidget(btn)
            self.nav_btns.append(btn)
        sb.addLayout(nav_box)

        sb.addStretch()

        # 底部运行控制卡片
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

        self.btn_start = QPushButton("开始运行")
        self.btn_start.setObjectName("BtnPrimary")
        self.btn_start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_start.setFixedHeight(38)
        self.btn_start.clicked.connect(self._on_start)
        cl.addWidget(self.btn_start)

        sub_btns = QHBoxLayout()
        sub_btns.setSpacing(8)
        self.btn_pause = QPushButton("暂停")
        self.btn_pause.setObjectName("BtnSoft")
        self.btn_pause.setEnabled(False)
        self.btn_pause.setFixedHeight(34)
        self.btn_pause.clicked.connect(self._on_pause)

        self.btn_stop = QPushButton("停止")
        self.btn_stop.setObjectName("BtnSoftDanger")
        self.btn_stop.setEnabled(False)
        self.btn_stop.setFixedHeight(34)
        self.btn_stop.clicked.connect(self._on_stop)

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
        self._build_settings_page()
        self._switch_page(0)

    # ---------- 页面 1：实盘概览 ----------
    def _build_overview_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(28, 24, 28, 24)
        lay.setSpacing(18)

        # 顶部标题行
        hdr = QHBoxLayout()
        t_col = QVBoxLayout()
        t_col.setSpacing(2)
        lbl_h = QLabel("实盘概览")
        lbl_h.setObjectName("PageTitle")
        self.lbl_acct_sub = QLabel("请先在「账号与风控」中配置登录信息")
        self.lbl_acct_sub.setObjectName("PageSub")
        t_col.addWidget(lbl_h)
        t_col.addWidget(self.lbl_acct_sub)
        hdr.addLayout(t_col)
        hdr.addStretch()

        self.btn_clear = QPushButton("清空本次数据")
        self.btn_clear.setObjectName("BtnOutline")
        self.btn_clear.clicked.connect(self._on_clear)
        hdr.addWidget(self.btn_clear)
        lay.addLayout(hdr)

        # 5 张核心白卡（含今日总盈利 / 今日总亏损）
        kpi = QHBoxLayout()
        kpi.setSpacing(12)
        self.card_bal = MetricCard("当前余额", "—", "起始余额 —")
        self.card_pnl = MetricCard("本次净盈亏", "0", "投入 0 · RTP 0.0%")
        self.card_day_win = MetricCard("今日总盈利", "+0", "今日共 0 手")
        self.card_day_loss = MetricCard("今日总亏损", "-0", "今日净盈亏 0")
        self.card_prog = MetricCard("执行进度", "0 / 0", "等待启动")
        for c in (self.card_bal, self.card_pnl, self.card_day_win, self.card_day_loss, self.card_prog):
            kpi.addWidget(c)
        lay.addLayout(kpi)

        self.progress = QProgressBar()
        self.progress.setFixedHeight(5)
        self.progress.setTextVisible(False)
        lay.addWidget(self.progress)

        # 中间视觉双卡：实体牌面 + 资金曲线
        mid = QHBoxLayout()
        mid.setSpacing(16)

        # 牌面卡片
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
        dh.addWidget(lbl_d)
        dh.addStretch()
        dh.addWidget(self.lbl_hand_badge)
        dl.addLayout(dh)

        c_row = QHBoxLayout()
        c_row.setSpacing(10)
        c_row.addStretch()
        self.poker_cards = [PokerCardWidget() for _ in range(5)]
        for pc in self.poker_cards:
            c_row.addWidget(pc)
        c_row.addStretch()
        dl.addLayout(c_row)

        # 资金曲线卡片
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
        ch.addWidget(lbl_c)
        ch.addStretch()
        ch.addWidget(self.lbl_speed)
        cl.addLayout(ch)
        self.equity_chart = EquityChartWidget()
        cl.addWidget(self.equity_chart)

        mid.addWidget(card_deck, 11)
        mid.addWidget(card_chart, 10)
        lay.addLayout(mid)

        # 底部双卡：最近动态 + 牌型统计摘要
        bot = QHBoxLayout()
        bot.setSpacing(16)

        # 最近动态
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
        rh.addWidget(lbl_r)
        rh.addStretch()
        rh.addWidget(btn_more)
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

        # 运行日志 + 牌型摘要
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

    # ---------- 页面 2：完整历史记录与牌型分布 ----------
    def _build_history_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(28, 24, 28, 24)
        lay.setSpacing(16)

        hdr = QHBoxLayout()
        t_col = QVBoxLayout()
        t_col.setSpacing(2)
        lbl_h = QLabel("历史记录与分布")
        lbl_h.setObjectName("PageTitle")
        self.lbl_hist_sub = QLabel("累计 0 手记录")
        self.lbl_hist_sub.setObjectName("PageSub")
        t_col.addWidget(lbl_h)
        t_col.addWidget(self.lbl_hist_sub)
        hdr.addLayout(t_col)
        hdr.addStretch()

        self.btn_export = QPushButton("导出 CSV")
        self.btn_export.setObjectName("BtnOutline")
        self.btn_export.clicked.connect(self._on_export)
        hdr.addWidget(self.btn_export)
        lay.addLayout(hdr)

        body = QHBoxLayout()
        body.setSpacing(16)

        # 完整明细表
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

        # 右侧牌型统计表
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

    # ---------- 页面 3：账号与风控设置 ----------
    def _build_settings_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(28, 24, 28, 24)
        lay.setSpacing(18)

        lbl_h = QLabel("账号与风控")
        lbl_h.setObjectName("PageTitle")
        lbl_s = QLabel("配置仅保存在本地 gui_config.json，不会上传至任何第三方服务器")
        lbl_s.setObjectName("PageSub")
        lay.addWidget(lbl_h)
        lay.addWidget(lbl_s)

        # 授权信息卡片
        lic_card = QFrame()
        lic_card.setObjectName("WhiteCard")
        lic_card.setMaximumWidth(640)
        add_soft_shadow(lic_card, blur=16, y=2, alpha=10)
        lic_lay = QHBoxLayout(lic_card)
        lic_lay.setContentsMargins(24, 16, 24, 16)
        lic_txt = QVBoxLayout()
        lic_txt.setSpacing(3)
        self.lbl_lic_title = QLabel("软件授权：已激活")
        self.lbl_lic_title.setObjectName("CardHeader")
        self.lbl_lic_sub = QLabel(f"机器码 {LM.get_hwid()}")
        self.lbl_lic_sub.setObjectName("MutedSmall")
        lic_txt.addWidget(self.lbl_lic_title)
        lic_txt.addWidget(self.lbl_lic_sub)
        btn_rekey = QPushButton("更换卡密")
        btn_rekey.setObjectName("BtnOutline")
        btn_rekey.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_rekey.clicked.connect(self._on_change_license)
        lic_lay.addLayout(lic_txt)
        lic_lay.addStretch()
        lic_lay.addWidget(btn_rekey)
        lay.addWidget(lic_card)

        card = QFrame()
        card.setObjectName("WhiteCard")
        card.setMaximumWidth(640)
        add_soft_shadow(card, blur=16, y=2, alpha=10)
        fl = QVBoxLayout(card)
        fl.setContentsMargins(24, 22, 24, 22)
        fl.setSpacing(14)

        fl.addWidget(self._field_label("手机号验证码登录"))
        sms_tip = QLabel("在手机 iBox App 获取短信验证码后，在此输入手机号与验证码直接登录（自动填充 Token）")
        sms_tip.setObjectName("MutedSmall")
        sms_tip.setWordWrap(True)
        fl.addWidget(sms_tip)

        sms_row = QHBoxLayout()
        sms_row.setSpacing(8)
        self.ed_user = QLineEdit()
        self.ed_user.setPlaceholderText("手机号")
        self.ed_user.setFixedHeight(38)

        self.ed_sms_code = QLineEdit()
        self.ed_sms_code.setPlaceholderText("6位短信验证码")
        self.ed_sms_code.setFixedSize(140, 38)
        self.ed_sms_code.returnPressed.connect(self._on_sms_login)

        self.btn_sms_login = QPushButton("验证码登录")
        self.btn_sms_login.setObjectName("BtnPrimary")
        self.btn_sms_login.setFixedSize(104, 38)
        self.btn_sms_login.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sms_login.clicked.connect(self._on_sms_login)

        sms_row.addWidget(self.ed_user, 1)
        sms_row.addWidget(self.ed_sms_code)
        sms_row.addWidget(self.btn_sms_login)
        fl.addLayout(sms_row)

        self.lbl_sms_msg = QLabel("")
        self.lbl_sms_msg.setObjectName("MutedSmall")
        fl.addWidget(self.lbl_sms_msg)

        sep_top = QFrame()
        sep_top.setFrameShape(QFrame.Shape.HLine)
        sep_top.setStyleSheet("background-color: #F1F5F9; max-height: 1px; border: none;")
        fl.addWidget(sep_top)

        fl.addWidget(self._field_label("JWT Token（验证码登录成功后自动填入，也可手动粘贴）"))
        jwt_row = QHBoxLayout()
        self.ed_jwt = QLineEdit()
        self.ed_jwt.setPlaceholderText("粘贴 iBox 登录 JWT Token (eyJ...)，将自动识别手机号")
        self.ed_jwt.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_jwt.setFixedHeight(38)
        self.ed_jwt.textChanged.connect(self._on_jwt_changed)
        self.btn_eye = QPushButton("显示")
        self.btn_eye.setObjectName("BtnOutline")
        self.btn_eye.setCheckable(True)
        self.btn_eye.setFixedSize(64, 38)
        self.btn_eye.toggled.connect(
            lambda c: (
                self.ed_jwt.setEchoMode(QLineEdit.EchoMode.Normal if c else QLineEdit.EchoMode.Password),
                self.btn_eye.setText("隐藏" if c else "显示"),
            )
        )
        jwt_row.addWidget(self.ed_jwt)
        jwt_row.addWidget(self.btn_eye)
        fl.addLayout(jwt_row)

        self.lbl_jwt_info = QLabel("")
        self.lbl_jwt_info.setObjectName("MutedSmall")
        fl.addWidget(self.lbl_jwt_info)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("background-color: #F1F5F9; max-height: 1px; border: none;")
        fl.addWidget(sep)

        fl.addWidget(self._field_label("自动风控保护"))
        sl_row = QHBoxLayout()
        self.chk_sl = QCheckBox("启用止损保护：当余额低于或等于")
        self.sp_sl = QSpinBox()
        self.sp_sl.setRange(0, 10000000)
        self.sp_sl.setSingleStep(1000)
        self.sp_sl.setFixedSize(120, 34)
        self.chk_sl.toggled.connect(self.sp_sl.setEnabled)
        sl_row.addWidget(self.chk_sl)
        sl_row.addStretch()
        sl_row.addWidget(self.sp_sl)
        fl.addLayout(sl_row)

        tp_row = QHBoxLayout()
        self.chk_tp = QCheckBox("启用止盈保护：当余额高于或等于")
        self.sp_tp = QSpinBox()
        self.sp_tp.setRange(0, 10000000)
        self.sp_tp.setSingleStep(1000)
        self.sp_tp.setFixedSize(120, 34)
        self.chk_tp.toggled.connect(self.sp_tp.setEnabled)
        tp_row.addWidget(self.chk_tp)
        tp_row.addStretch()
        tp_row.addWidget(self.sp_tp)
        fl.addLayout(tp_row)

        save_row = QHBoxLayout()
        save_row.addStretch()
        self.btn_save = QPushButton("保存配置")
        self.btn_save.setObjectName("BtnPrimary")
        self.btn_save.setFixedSize(116, 38)
        self.btn_save.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_save.clicked.connect(self._on_save_settings)
        save_row.addWidget(self.btn_save)
        fl.addSpacing(6)
        fl.addLayout(save_row)

        lay.addWidget(card)
        lay.addStretch()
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
            QLabel, QCheckBox {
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
            QLabel#BrandName {
                color: #18181B;
                font-size: 16px;
                font-weight: 700;
            }
            QLabel#BrandSub {
                color: #71717A;
                font-size: 11px;
            }
            QLabel#PageTitle {
                color: #18181B;
                font-size: 20px;
                font-weight: 700;
            }
            QLabel#PageSub, QLabel#MutedSmall {
                color: #71717A;
                font-size: 12px;
            }
            QLabel#CardHeader, QLabel#FieldLabel {
                color: #18181B;
                font-size: 14px;
                font-weight: 600;
            }
            QLabel#SideLabel {
                color: #52525B;
                font-size: 12px;
                font-weight: 500;
            }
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
            QLabel#MetricTitle {
                color: #71717A;
                font-size: 12px;
                font-weight: 500;
            }
            QLabel#MetricValue {
                color: #18181B;
                font-size: 24px;
                font-weight: 700;
            }
            QLabel#MetricSub {
                color: #A1A1AA;
                font-size: 11px;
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
            QPushButton#NavBtn:hover {
                background-color: #F4F4F5;
                color: #18181B;
            }
            QPushButton#NavBtn:checked {
                background-color: #18181B;
                color: #FFFFFF;
                font-weight: 600;
            }
            QLabel#PillIdle {
                background-color: #F4F4F5;
                color: #52525B;
                border-radius: 12px;
                padding: 5px 10px;
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#PillRunning {
                background-color: #ECFDF5;
                color: #059669;
                border: 1px solid #A7F3D0;
                border-radius: 12px;
                padding: 5px 10px;
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#PillPaused {
                background-color: #FFFBEB;
                color: #B45309;
                border: 1px solid #FDE68A;
                border-radius: 12px;
                padding: 5px 10px;
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#PillError {
                background-color: #FEF2F2;
                color: #DC2626;
                border: 1px solid #FECACA;
                border-radius: 12px;
                padding: 5px 10px;
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#TagNeutral {
                background-color: #F4F4F5;
                color: #52525B;
                border-radius: 8px;
                padding: 3px 10px;
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#TagWin {
                background-color: #ECFDF5;
                color: #059669;
                border-radius: 8px;
                padding: 3px 10px;
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#TagBig {
                background-color: #FFFBEB;
                color: #B45309;
                border: 1px solid #FDE68A;
                border-radius: 8px;
                padding: 3px 10px;
                font-size: 12px;
                font-weight: 700;
            }
            QPushButton#BtnPrimary {
                background-color: #18181B;
                color: #FFFFFF;
                border: none;
                border-radius: 9px;
                font-weight: 600;
                font-size: 13px;
            }
            QPushButton#BtnPrimary:hover { background-color: #27272A; }
            QPushButton#BtnSoft {
                background-color: #FFFFFF;
                color: #18181B;
                border: 1px solid #E4E4E7;
                border-radius: 8px;
                font-weight: 600;
                font-size: 12px;
            }
            QPushButton#BtnSoft:hover { background-color: #F4F4F5; }
            QPushButton#BtnSoftDanger {
                background-color: #FEF2F2;
                color: #DC2626;
                border: 1px solid #FECACA;
                border-radius: 8px;
                font-weight: 600;
                font-size: 12px;
            }
            QPushButton#BtnSoftDanger:hover { background-color: #FEE2E2; }
            QPushButton#BtnOutline {
                background-color: #FFFFFF;
                color: #3F3F46;
                border: 1px solid #E4E4E7;
                border-radius: 8px;
                padding: 6px 14px;
                font-weight: 500;
                font-size: 12px;
            }
            QPushButton#BtnOutline:hover { background-color: #F4F4F5; }
            QPushButton#BtnLink {
                background: transparent;
                border: none;
                color: #71717A;
                font-size: 12px;
                font-weight: 500;
            }
            QPushButton#BtnLink:hover { color: #18181B; }
            QPushButton:disabled,
            QPushButton#BtnPrimary:disabled,
            QPushButton#BtnSoft:disabled,
            QPushButton#BtnSoftDanger:disabled {
                background-color: #F4F4F5;
                color: #A1A1AA;
                border: 1px solid #E4E4E7;
            }
            QLineEdit, QSpinBox {
                background-color: #FFFFFF;
                border: 1px solid #E4E4E7;
                border-radius: 8px;
                padding: 5px 10px;
                color: #18181B;
                selection-background-color: #18181B;
                selection-color: #FFFFFF;
            }
            QLineEdit:focus, QSpinBox:focus {
                border-color: #18181B;
            }
            QSpinBox::up-button, QSpinBox::down-button {
                width: 16px;
                border: none;
                background: transparent;
            }
            QTableWidget {
                background-color: #FFFFFF;
                border: none;
                color: #27272A;
                font-size: 12px;
                outline: none;
            }
            QTableWidget::item {
                padding: 6px 6px;
                border-bottom: 1px solid #F4F4F5;
            }
            QHeaderView::section {
                background-color: #FAFAFB;
                color: #71717A;
                border: none;
                border-bottom: 1px solid #ECEEF2;
                padding: 8px 6px;
                font-weight: 600;
                font-size: 11px;
            }
            QTextEdit {
                background-color: #FAFAFB;
                border: 1px solid #F1F5F9;
                border-radius: 10px;
                color: #52525B;
                padding: 10px;
                font-size: 12px;
            }
            QProgressBar {
                background-color: #E4E4E7;
                border: none;
                border-radius: 2px;
            }
            QProgressBar::chunk {
                background-color: #18181B;
                border-radius: 2px;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 6px;
            }
            QScrollBar::handle:vertical {
                background: #D4D4D8;
                border-radius: 3px;
                min-height: 24px;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
        """)

    def _switch_page(self, idx):
        self.stack.setCurrentIndex(idx)
        for i, b in enumerate(self.nav_btns):
            b.setChecked(i == idx)

    def _set_status(self, text, state="idle"):
        self.lbl_status.setText(f"● {text}")
        m = {"idle": "PillIdle", "running": "PillRunning", "paused": "PillPaused", "error": "PillError"}
        self.lbl_status.setObjectName(m.get(state, "PillIdle"))
        self.lbl_status.style().unpolish(self.lbl_status)
        self.lbl_status.style().polish(self.lbl_status)

    def _load_daily_stats(self):
        today = datetime.now().strftime("%Y-%m-%d")
        default = {"date": today, "hands": 0, "profit": 0.0, "loss": 0.0}
        if os.path.exists(DAILY_PATH):
            try:
                d = json.load(open(DAILY_PATH, encoding="utf-8"))
                if d.get("date") == today:
                    return {
                        "date": today,
                        "hands": int(d.get("hands", 0)),
                        "profit": float(d.get("profit", 0.0)),
                        "loss": float(d.get("loss", 0.0)),
                    }
            except Exception:
                pass
        return default

    def _save_daily_stats(self):
        try:
            with open(DAILY_PATH, "w", encoding="utf-8") as f:
                json.dump(self.daily, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _refresh_daily_cards(self):
        today = datetime.now().strftime("%Y-%m-%d")
        if self.daily.get("date") != today:
            self.daily = {"date": today, "hands": 0, "profit": 0.0, "loss": 0.0}
        p = self.daily["profit"]
        l = self.daily["loss"]
        net = p - l
        self.card_day_win.set_data(f"+{p:.0f}", f"今日共 {self.daily['hands']} 手", color="#059669")
        self.card_day_loss.set_data(f"-{l:.0f}", f"今日净 {net:+.0f}", color="#DC2626")

    def _load_config(self):
        if os.path.exists(CONFIG_PATH):
            try:
                self.cfg.update(json.load(open(CONFIG_PATH, encoding="utf-8")))
            except Exception:
                pass

    def _sync_settings_ui(self):
        self.ed_jwt.setText(self.cfg.get("jwt", ""))
        self.ed_user.setText(self.cfg.get("username", ""))
        self.chk_sl.setChecked(bool(self.cfg.get("use_sl", False)))
        self.sp_sl.setValue(int(self.cfg.get("stop_loss", 5000)))
        self.sp_sl.setEnabled(self.chk_sl.isChecked())
        self.chk_tp.setChecked(bool(self.cfg.get("use_tp", False)))
        self.sp_tp.setValue(int(self.cfg.get("take_profit", 50000)))
        self.sp_tp.setEnabled(self.chk_tp.isChecked())
        self._refresh_license_ui()
        self._refresh_account_sub()
        self._refresh_daily_cards()

    def _refresh_license_ui(self):
        exp_lbl = self.license_info.get("exp_label", "未激活")
        kid = self.license_info.get("id", "—")
        self.lbl_lic_title.setText(f"软件授权：{exp_lbl}")
        self.lbl_lic_sub.setText(f"卡密编号 {kid}  ·  本机机器码 {LM.get_hwid()}")

    def _on_change_license(self):
        dlg = ActivationDialog(self.cloud, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.license_info = self.cloud.info
            self._refresh_license_ui()
            self._append_log(f"已更新云端授权：{self.license_info.get('exp_label', '')}")

    def _refresh_account_sub(self):
        u = self.cfg.get("username", "")
        has_jwt = bool(self.cfg.get("jwt", ""))
        if not u or not has_jwt:
            self.lbl_acct_sub.setText("尚未完成账号配置，请点击左侧「账号与风控」填写")
            return
        masked = f"{u[:3]}****{u[-4:]}" if len(u) >= 7 else u
        parts = [f"当前账号 {masked}"]
        if self.cfg.get("use_sl"):
            parts.append(f"止损 ≤ {self.cfg['stop_loss']}")
        if self.cfg.get("use_tp"):
            parts.append(f"止盈 ≥ {self.cfg['take_profit']}")
        self.lbl_acct_sub.setText("  ·  ".join(parts))

    def _save_config(self):
        self.cfg["hands"] = self.sp_hands.value()
        self.cfg["bet"] = self.sp_bet.value()
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self.cfg, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _on_sms_login(self):
        phone = self.ed_user.text().strip()
        code = self.ed_sms_code.text().strip()
        if not phone or not code:
            self.lbl_sms_msg.setStyleSheet("color: #DC2626; font-size: 12px;")
            self.lbl_sms_msg.setText("请填写手机号和短信验证码")
            return
        self.btn_sms_login.setEnabled(False)
        self.btn_sms_login.setText("登录中...")
        self.lbl_sms_msg.setStyleSheet("color: #52525B; font-size: 12px;")
        self.lbl_sms_msg.setText("正在校验验证码...")

        w = SmsLoginWorker(phone, code)
        w.done_sig.connect(self._on_sms_login_done)
        w.finished.connect(self._on_sms_worker_cleanup)
        self.sms_worker = w
        w.start()

    def _on_sms_login_done(self, ok: bool, msg: str, phone: str, token: str):
        self.btn_sms_login.setEnabled(True)
        self.btn_sms_login.setText("验证码登录")
        if not ok:
            self.lbl_sms_msg.setStyleSheet("color: #DC2626; font-size: 12px;")
            self.lbl_sms_msg.setText(msg)
            return
        self.ed_user.setText(phone)
        self.ed_jwt.setText(token)
        self.ed_sms_code.clear()
        self.cfg["username"] = phone
        self.cfg["jwt"] = token
        self._save_config()
        self._refresh_account_sub()
        self.lbl_sms_msg.setStyleSheet("color: #059669; font-size: 12px; font-weight: 600;")
        self.lbl_sms_msg.setText(msg)
        self._append_log(f"账号 {phone} 验证码登录成功，Token 已自动保存")

    def _on_sms_worker_cleanup(self):
        sender = self.sender()
        if sender is not None:
            sender.deleteLater()
        if sender is self.sms_worker:
            self.sms_worker = None

    def _clean_jwt(self, raw: str) -> str:
        tok = (raw or "").strip().strip('"').strip("'")
        if tok.lower().startswith("bearer "):
            tok = tok[7:].strip()
        return "".join(tok.split())

    def _on_jwt_changed(self, text):
        tok = self._clean_jwt(text)
        if not tok:
            self.lbl_jwt_info.setText("")
            return
        parts = tok.split(".")
        if len(parts) != 3:
            self.lbl_jwt_info.setStyleSheet("color: #DC2626; font-size: 12px;")
            self.lbl_jwt_info.setText("Token 格式不完整（应为 3 段 eyJ...）")
            return
        try:
            pad = "=" * (-len(parts[1]) % 4)
            payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad).decode("utf-8"))
            phone = str(payload.get("preferred_username", "")).strip()
            if phone and phone.isdigit():
                self.ed_user.setText(phone)
            exp = int(payload.get("exp", 0))
            exp_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(exp)) if exp else "未知"
            if exp and time.time() > exp:
                self.lbl_jwt_info.setStyleSheet("color: #DC2626; font-size: 12px; font-weight: 600;")
                self.lbl_jwt_info.setText(f"该 Token 已于 {exp_str} 过期，请重新获取")
            else:
                self.lbl_jwt_info.setStyleSheet("color: #059669; font-size: 12px; font-weight: 600;")
                self.lbl_jwt_info.setText(f"✓ Token 格式有效 · 账号 {phone or '—'} · 有效期至 {exp_str}")
        except Exception:
            self.lbl_jwt_info.setStyleSheet("color: #DC2626; font-size: 12px;")
            self.lbl_jwt_info.setText("Token 解析失败，请检查是否复制完整")

    def _on_save_settings(self):
        self.cfg.update({
            "jwt": self._clean_jwt(self.ed_jwt.text()),
            "username": self.ed_user.text().strip(),
            "use_sl": self.chk_sl.isChecked(),
            "stop_loss": self.sp_sl.value(),
            "use_tp": self.chk_tp.isChecked(),
            "take_profit": self.sp_tp.value(),
        })
        self.ed_jwt.setText(self.cfg["jwt"])
        self._save_config()
        self._refresh_account_sub()
        self._append_log("已保存账号与风控配置")
        self._switch_page(0)

    def _append_log(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        self.txt_log.append(f"<span style='color:#A1A1AA'>{ts}</span>  {msg}")

    def _on_start(self):
        # 始终优先同步输入框最新值，防止粘贴后忘记点“保存配置”
        cur_jwt = self._clean_jwt(self.ed_jwt.text())
        cur_user = self.ed_user.text().strip()
        if cur_jwt:
            self.cfg["jwt"] = cur_jwt
            self.ed_jwt.setText(cur_jwt)
        if cur_user:
            self.cfg["username"] = cur_user
        self.cfg["use_sl"] = self.chk_sl.isChecked()
        self.cfg["stop_loss"] = self.sp_sl.value()
        self.cfg["use_tp"] = self.chk_tp.isChecked()
        self.cfg["take_profit"] = self.sp_tp.value()
        self._refresh_account_sub()

        jwt = self.cfg.get("jwt", "").strip()
        user = self.cfg.get("username", "").strip()
        if not jwt or not user:
            self._switch_page(2)
            QMessageBox.information(self, "提示", "请先填写 JWT Token 和手机号并保存。")
            return
        self._save_config()

        hands = self.sp_hands.value()
        bet = self.sp_bet.value()
        sl = self.cfg["stop_loss"] if self.cfg.get("use_sl") else None
        tp = self.cfg["take_profit"] if self.cfg.get("use_tp") else None

        self._on_clear()
        self._switch_page(0)
        self.progress.setMaximum(hands)
        self.progress.setValue(0)
        self.card_prog.set_data(f"0 / {hands}", "正在连接...")

        self.worker = BotWorker(self.cloud, jwt, user, hands, bet, stop_loss=sl, take_profit=tp)
        self.worker.log_sig.connect(self._append_log)
        self.worker.status_sig.connect(self._set_status)
        self.worker.login_sig.connect(self._on_login)
        self.worker.hand_sig.connect(self._on_hand)
        self.worker.finished_sig.connect(self._on_finished)
        self.worker.finished.connect(self._on_thread_cleanup)
        self.worker.start()

        self._set_running_ui(True)

    def _on_pause(self):
        if not self.worker:
            return
        if self.btn_pause.text() == "暂停":
            self.worker.set_paused(True)
            self.btn_pause.setText("继续")
            self._append_log("已请求暂停（完成当前手后生效）")
        else:
            self.worker.set_paused(False)
            self.btn_pause.setText("暂停")
            self._append_log("恢复运行")

    def _on_stop(self):
        if self.worker:
            self.worker.request_stop()
            self.btn_stop.setEnabled(False)
            self._append_log("正在安全停止...")

    def _on_clear(self):
        self.records.clear()
        self.hand_counts = {k: 0 for k in HAND_ORDER}
        self.total_ms_sum = 0.0
        self.start_balance = None
        self.tbl_hands.setRowCount(0)
        self.tbl_recent.setRowCount(0)
        self.lbl_hist_sub.setText("累计 0 手记录")
        for row in range(len(HAND_ORDER)):
            self.tbl_stats.item(row, 1).setText("0")
            self.tbl_stats.item(row, 2).setText("0.0%")
        for pc in self.poker_cards:
            pc.set_card(None)
        self.lbl_hand_badge.setText("等待发牌")
        self.lbl_hand_badge.setObjectName("TagNeutral")
        self.lbl_hand_badge.style().unpolish(self.lbl_hand_badge)
        self.lbl_hand_badge.style().polish(self.lbl_hand_badge)
        self.equity_chart.reset(None)
        self.card_bal.set_data("—", "起始余额 —")
        self.card_pnl.set_data("0", "投入 0 · RTP 0.0%")
        self.card_prog.set_data("0 / 0", "等待启动")
        self._refresh_daily_cards()
        self.lbl_speed.setText("—")
        self.progress.setValue(0)

    def _on_export(self):
        if not self.records:
            QMessageBox.information(self, "提示", "当前没有可导出的记录。")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出实盘记录", os.path.join(APP_DIR, "matdao_export.csv"), "CSV Files (*.csv)"
        )
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["手数", "初始手牌", "算法留牌", "终局手牌", "牌型", "基础赔付", "奖池", "余额", "耗时ms"])
            for r in self.records:
                w.writerow([
                    r["index"], r["init"], r["kept"], r["final"], r["hand_type"],
                    int(r["base_reward"]), int(r["jackpot"]), f"{r['balance']:.2f}", f"{r['total_ms']:.0f}",
                ])
        self._append_log(f"已导出 {len(self.records)} 条记录至 {os.path.basename(path)}")

    def _set_running_ui(self, running: bool):
        self.btn_start.setEnabled(not running)
        self.btn_pause.setEnabled(running)
        self.btn_pause.setText("暂停")
        self.btn_stop.setEnabled(running)
        self.btn_clear.setEnabled(not running)
        self.sp_hands.setEnabled(not running)
        self.sp_bet.setEnabled(not running)

    def _on_login(self, info):
        self.start_balance = float(info["balance"])
        self.card_bal.set_data(f"{self.start_balance:.0f}", f"起始余额 {self.start_balance:.0f}")
        self.equity_chart.reset(self.start_balance)

    def _on_hand(self, d):
        self.records.append(d)
        n = len(self.records)
        self.total_ms_sum += d["total_ms"]
        ht = d["hand_type"]
        self.hand_counts[ht] = self.hand_counts.get(ht, 0) + 1

        spent = d["spent"]
        ret = d["total_ret"]
        jack = d["total_jack"]
        net = ret + jack - spent
        rtp = (ret + jack) / spent * 100 if spent else 0.0

        # 累加今日总盈利 / 今日总亏损（按单手净盈亏统计，跨重启与隔天自动处理）
        today = datetime.now().strftime("%Y-%m-%d")
        if self.daily.get("date") != today:
            self.daily = {"date": today, "hands": 0, "profit": 0.0, "loss": 0.0}
        hand_bet = float(self.sp_bet.value())
        hand_delta = (d["base_reward"] + d["jackpot"]) - hand_bet
        self.daily["hands"] += 1
        if hand_delta > 0:
            self.daily["profit"] += hand_delta
        elif hand_delta < 0:
            self.daily["loss"] += abs(hand_delta)
        self._save_daily_stats()

        self.card_bal.set_data(f"{d['balance']:.0f}", f"起始余额 {self.start_balance:.0f}" if self.start_balance is not None else "")
        self.card_pnl.set_data(
            f"{net:+.0f}",
            f"投入 {spent:.0f} · RTP {rtp:.1f}%",
            color="#059669" if net >= 0 else "#DC2626",
        )
        self._refresh_daily_cards()
        self.card_prog.set_data(f"{d['index']} / {self.sp_hands.value()}", f"完成 {d['index'] / self.sp_hands.value() * 100:.0f}%")
        self.lbl_speed.setText(f"均值 {self.total_ms_sum / n:.0f} ms/手 · 决策 {d['calc_ms']:.0f} ms")
        self.progress.setValue(d["index"])
        self.lbl_hist_sub.setText(f"累计 {n} 手记录")

        # 更新 5 张扑克牌面
        init_cards = d.get("init_cards", [])
        final_cards = d.get("final_cards", [])
        keep_set = {init_cards[k] for k in d.get("keep_idx", []) if k < len(init_cards)}
        for idx, pc in enumerate(self.poker_cards):
            if idx < len(final_cards):
                f, s = final_cards[idx]
                pc.set_card(f, s, held=(f, s) in keep_set)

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

        self.equity_chart.add_point(d["balance"])

        # 更新主页最近动态（保留最新 6 条，倒序置顶）
        self.tbl_recent.insertRow(0)
        self.tbl_recent.setRowHeight(0, 34)
        paid_str = f"+{int(d['base_reward'])}" + (f" +{d['jackpot']:.0f}池" if d["jackpot"] else "") if is_win else "—"
        r_vals = [str(d["index"]), d["kept"] or "(全换)", d["final"], HAND_CN.get(ht, ht), paid_str]
        bg = QColor("#FFFBEB") if is_big else (QColor("#F0FDF4") if is_win else None)
        for col, text in enumerate(r_vals):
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
            self.tbl_recent.setItem(0, col, it)
        while self.tbl_recent.rowCount() > 6:
            self.tbl_recent.removeRow(6)

        # 更新完整历史记录表
        row = self.tbl_hands.rowCount()
        self.tbl_hands.insertRow(row)
        self.tbl_hands.setRowHeight(row, 34)
        h_vals = [
            str(d["index"]), d["init"], d["kept"] or "(全换)", d["final"],
            HAND_CN.get(ht, ht),
            f"+{int(d['base_reward'])}" if d["base_reward"] else "—",
            f"+{d['jackpot']:.0f}" if d["jackpot"] else "—",
            f"{d['balance']:.0f}",
        ]
        for col, text in enumerate(h_vals):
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
        self.tbl_hands.scrollToBottom()

        # 更新牌型统计
        for srow, k in enumerate(HAND_ORDER):
            cnt = self.hand_counts.get(k, 0)
            self.tbl_stats.item(srow, 1).setText(str(cnt))
            self.tbl_stats.item(srow, 2).setText(f"{cnt / n * 100:.1f}%")
            fg = QColor("#18181B") if cnt > 0 else QColor("#A1A1AA")
            self.tbl_stats.item(srow, 0).setForeground(fg)
            self.tbl_stats.item(srow, 1).setForeground(QColor("#18181B") if cnt > 0 else QColor("#A1A1AA"))
            self.tbl_stats.item(srow, 2).setForeground(fg)

    def _on_finished(self, reason):
        self._set_running_ui(False)
        self.card_prog.lbl_s.setText(reason)
        self._append_log(f"运行结束：{reason}")
        if "积分不足" in reason:
            QMessageBox.warning(self, "积分不足", f"{reason}\n\n已安全停止运行。")

    def _on_thread_cleanup(self):
        sender = self.sender()
        if sender is not None:
            sender.deleteLater()
        if sender is self.worker:
            self.worker = None
        self.sms_worker = None

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            self.worker.request_stop()
            self.worker.wait(3000)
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
