"""Telegram group accounting bot. Configure a token via TELEGRAM_BOT_TOKEN."""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import re
import sqlite3
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.filters import CommandStart
from aiogram.types import BufferedInputFile, ChatPermissions, Message

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
DB_PATH = os.getenv("DATABASE_PATH", "accounting.sqlite3")
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Shanghai"))
router = Router()


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db() -> None:
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS groups (
          chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 0,
          everyone INTEGER NOT NULL DEFAULT 0, fee_percent TEXT NOT NULL DEFAULT '0',
          exchange_rate TEXT NOT NULL DEFAULT '1', cutoff_hour INTEGER NOT NULL DEFAULT 0,
          compact_limit INTEGER NOT NULL DEFAULT 0, show_transactions INTEGER NOT NULL DEFAULT 1,
          notifications INTEGER NOT NULL DEFAULT 1, limit_amount TEXT NOT NULL DEFAULT '0'
        );
        CREATE TABLE IF NOT EXISTS members (
          chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL,
          PRIMARY KEY(chat_id,user_id), FOREIGN KEY(chat_id) REFERENCES groups(chat_id)
        );
        CREATE TABLE IF NOT EXISTS entries (
          id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          user_name TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('in','out')),
          target TEXT NOT NULL DEFAULT '', amount TEXT NOT NULL, currency TEXT NOT NULL,
          exchange_rate TEXT NOT NULL, multiplier TEXT NOT NULL, equivalent TEXT NOT NULL,
          category TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
          voided INTEGER NOT NULL DEFAULT 0, FOREIGN KEY(chat_id) REFERENCES groups(chat_id)
        );
        CREATE INDEX IF NOT EXISTS entries_group_date ON entries(chat_id,created_at,voided);
        """)


def ensure_group(chat_id: int, title: str = "") -> None:
    with db() as con:
        con.execute("INSERT OR IGNORE INTO groups(chat_id,title) VALUES(?,?)", (chat_id, title))
        if title:
            con.execute("UPDATE groups SET title=? WHERE chat_id=?", (title, chat_id))


def group_row(chat_id: int):
    with db() as con:
        return con.execute("SELECT * FROM groups WHERE chat_id=?", (chat_id,)).fetchone()


def member_role(chat_id: int, user_id: int) -> str | None:
    with db() as con:
        row = con.execute("SELECT role FROM members WHERE chat_id=? AND user_id=?", (chat_id, user_id)).fetchone()
        return row["role"] if row else None


def display_name(user) -> str:
    return (user.full_name or user.username or str(user.id)).strip()


def today_start(chat_id: int) -> datetime:
    cfg = group_row(chat_id)
    now = datetime.now(TZ)
    start = datetime.combine(now.date(), time(hour=int(cfg["cutoff_hour"])), TZ)
    if now < start:
        start -= timedelta(days=1)
    return start


def money(value: str | Decimal) -> str:
    n = Decimal(value).quantize(Decimal("0.01"))
    return format(n, "f").rstrip("0").rstrip(".") if "." in format(n, "f") else format(n, "f")


async def is_admin(message: Message) -> bool:
    if not message.from_user:
        return False
    try:
        member = await message.bot.get_chat_member(message.chat.id, message.from_user.id)
        return member.status in {"creator", "administrator"}
    except Exception:
        return False


async def allowed_to_record(message: Message) -> bool:
    cfg = group_row(message.chat.id)
    if not cfg or not cfg["enabled"]:
        return False
    return bool(cfg["everyone"] or member_role(message.chat.id, message.from_user.id) in {"owner", "operator"} or await is_admin(message))


def command_target(message: Message) -> tuple[int, str] | None:
    """Resolve reply or Telegram text_mention entities; usernames alone aren't resolvable via Bot API."""
    if message.reply_to_message and message.reply_to_message.from_user:
        u = message.reply_to_message.from_user
        return u.id, display_name(u)
    for entity in message.entities or []:
        if entity.type == "text_mention" and entity.user:
            return entity.user.id, display_name(entity.user)
    return None


def get_entity_users(message: Message) -> list[tuple[int, str]]:
    found = []
    for entity in message.entities or []:
        if entity.type == "text_mention" and entity.user:
            found.append((entity.user.id, display_name(entity.user)))
    return found


def parse_decimal(raw: str) -> Decimal:
    value = Decimal(raw)
    if not value.is_finite() or value <= 0:
        raise InvalidOperation
    return value


def insert_entry(message: Message, kind: str, amount_text: str, currency: str,
                 target: str = "", rate_text: str | None = None, mult_text: str | None = None,
                 category: str = "") -> int:
    cfg = group_row(message.chat.id)
    amount = parse_decimal(amount_text)
    fee_percent = Decimal(cfg["fee_percent"])
    rate = parse_decimal(rate_text) if rate_text else (parse_decimal(cfg["exchange_rate"]) if currency == "U" else Decimal("1"))
    multiplier = parse_decimal(mult_text) if mult_text else (Decimal("1") - fee_percent / Decimal("100"))
    if multiplier <= 0:
        raise InvalidOperation
    equivalent = amount * rate * multiplier
    stamp = datetime.now(TZ).isoformat(timespec="seconds")
    with db() as con:
        cur = con.execute("""INSERT INTO entries(chat_id,user_id,user_name,kind,target,amount,currency,
          exchange_rate,multiplier,equivalent,category,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
          (message.chat.id, message.from_user.id, display_name(message.from_user), kind, target,
           str(amount), currency, str(rate), str(multiplier), str(equivalent), category, stamp))
        return cur.lastrowid


async def transaction_handler(message: Message, text: str) -> bool:
    target = ""
    reply_target = command_target(message) if message.reply_to_message else None
    if reply_target:
        target = reply_target[1]

    # Category notation: 欧元+100 or 欧元+100/7*0.9
    match = re.fullmatch(r"([^+\s]+)\+([0-9]+(?:\.[0-9]+)?)(u)?(?:/([0-9]+(?:\.[0-9]+)?))?(?:\*([0-9]+(?:\.[0-9]+)?))?", text, re.I)
    kind = "in"
    if not match:
        match = re.fullmatch(r"(?:(.+?)\s*)?\+([0-9]+(?:\.[0-9]+)?)(u)?(?:/([0-9]+(?:\.[0-9]+)?))?(?:\*([0-9]+(?:\.[0-9]+)?))?", text, re.I)
    if match:
        # In the generic pattern, group 1 is an optional person name.
        if match.re.pattern.startswith("([^+"):
            category, amount, uflag, rate, mult = match.groups()
        else:
            person, amount, uflag, rate, mult = match.groups()
            category = ""
            if person:
                target = person.strip()
        if reply_target and not target:
            target = reply_target[1]
        if not await allowed_to_record(message):
            await message.reply("当前群尚未开始记账，或你没有记账权限。")
            return True
        try:
            eid = insert_entry(message, kind, amount, "U" if uflag else "CNY", target, rate, mult, category)
        except (InvalidOperation, ValueError):
            await message.reply("金额、汇率或费率无效，请检查后重试。")
            return True
        cfg = group_row(message.chat.id)
        await message.reply(f"✅ 已记录入款 #{eid}\n对象：{target or display_name(message.from_user)}\n金额：{amount}{'U' if uflag else '元'}\n折算：{money((Decimal(amount) * (Decimal(rate) if rate else (Decimal(cfg['exchange_rate']) if uflag else Decimal('1'))) * (Decimal(mult) if mult else Decimal('1')-Decimal(cfg['fee_percent'])/100)))}")
        return True

    match = re.fullmatch(r"(?:(.+?)\s*)?下发\s*([0-9]+(?:\.[0-9]+)?)(u|r|t)?(?:/([0-9]+(?:\.[0-9]+)?))?(?:\*([0-9]+(?:\.[0-9]+)?))?", text, re.I)
    if match:
        person, amount, currency, rate, mult = match.groups()
        if person:
            target = person.strip()
        if reply_target and not target:
            target = reply_target[1]
        if not await allowed_to_record(message):
            await message.reply("当前群尚未开始记账，或你没有记账权限。")
            return True
        cur = {"u": "U", "r": "CNY", "t": "T"}.get((currency or "t").lower(), "T")
        try:
            eid = insert_entry(message, "out", amount, cur, target, rate, mult)
        except (InvalidOperation, ValueError):
            await message.reply("金额、汇率或费率无效，请检查后重试。")
            return True
        await message.reply(f"✅ 已记录下发 #{eid}\n对象：{target or display_name(message.from_user)}\n金额：{amount} {cur}")
        return True
    return False


def entries_for(chat_id: int, since: str | None = None, user_id: int | None = None, limit: int = 100):
    sql = "SELECT * FROM entries WHERE chat_id=? AND voided=0"
    args: list[object] = [chat_id]
    if since:
        sql += " AND created_at>=?"
        args.append(since)
    if user_id:
        sql += " AND user_id=?"
        args.append(user_id)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with db() as con:
        return con.execute(sql, args).fetchall()


def render_entries(rows, compact: int = 0) -> str:
    if not rows:
        return "没有找到账单记录。"
    lines = ["📒 账单"]
    for row in rows[:compact or len(rows)]:
        icon = "➕" if row["kind"] == "in" else "➖"
        who = row["target"] or row["user_name"]
        category = f" [{row['category']}]" if row["category"] else ""
        lines.append(f"{icon} #{row['id']} {who}{category}：{row['amount']} {row['currency']}（折算 {money(row['equivalent'])}）")
    ins = sum((Decimal(r["equivalent"]) for r in rows if r["kind"] == "in"), Decimal(0))
    outs = sum((Decimal(r["equivalent"]) for r in rows if r["kind"] == "out"), Decimal(0))
    lines.append(f"\n入款折算：{money(ins)}\n下发折算：{money(outs)}\n余额：{money(ins-outs)}")
    return "\n".join(lines)


@router.message(CommandStart())
async def start(message: Message):
    await message.answer("我是群组记账机器人。将我添加到群后，管理员可发送「开始」启用记账。\n使用 +1000 入款、下发1000 记下发，发送「显示账单」查看记录。")


@router.message(F.new_chat_members)
async def bot_added(message: Message):
    me = await message.bot.me()
    if any(user.id == me.id for user in message.new_chat_members):
        ensure_group(message.chat.id, message.chat.title or "")
        if message.from_user:
            with db() as con:
                con.execute("INSERT OR REPLACE INTO members(chat_id,user_id,name,role) VALUES(?,?,?,'owner')",
                            (message.chat.id, message.from_user.id, display_name(message.from_user)))
        await message.answer("记账机器人已加入。请授予我管理员权限；邀请人已设为本群记账负责人。群管理员发送「开始」启用记账。")


@router.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}), F.text)
async def group_messages(message: Message):
    if not message.from_user or message.from_user.is_bot or not message.text:
        return
    ensure_group(message.chat.id, message.chat.title or "")
    text = message.text.strip()
    admin = await is_admin(message)
    user_id = message.from_user.id

    if text in {"开始", "开始记账"}:
        if not admin:
            return await message.reply("只有 Telegram 群管理员可以开始记账。")
        with db() as con:
            con.execute("UPDATE groups SET enabled=1 WHERE chat_id=?", (message.chat.id,))
        return await message.reply("✅ 已开始记账。")
    if text in {"停止", "停止记账"}:
        if not admin:
            return await message.reply("只有 Telegram 群管理员可以停止记账。")
        with db() as con:
            con.execute("UPDATE groups SET enabled=0 WHERE chat_id=?", (message.chat.id,))
        return await message.reply("⏸ 已停止记账。")

    if text.startswith("添加操作员") or text.startswith("删除操作员"):
        if not admin:
            return await message.reply("只有 Telegram 群管理员可以管理操作员。")
        adding = text.startswith("添加")
        is_everyone = "@所有人" in text
        if is_everyone and adding:
            with db() as con:
                con.execute("UPDATE groups SET everyone=1 WHERE chat_id=?", (message.chat.id,))
            return await message.reply("✅ 已允许全员记账。")
        targets = get_entity_users(message)
        if not targets and message.reply_to_message and message.reply_to_message.from_user:
            u = message.reply_to_message.from_user
            targets = [(u.id, display_name(u))]
        if not targets:
            return await message.reply("请回复目标成员，或使用 Telegram 的可识别提及。仅有 @用户名时，Telegram Bot API 无法可靠解析用户。")
        with db() as con:
            for target_id, name in targets:
                if adding:
                    con.execute("INSERT INTO members(chat_id,user_id,name,role) VALUES(?,?,?,'operator') ON CONFLICT(chat_id,user_id) DO UPDATE SET name=excluded.name,role='operator'", (message.chat.id,target_id,name))
                else:
                    con.execute("DELETE FROM members WHERE chat_id=? AND user_id=? AND role='operator'", (message.chat.id,target_id))
        return await message.reply(f"✅ 已{'添加' if adding else '删除'} {len(targets)} 位操作员。")

    if text == "删除全部操作员" and admin:
        with db() as con:
            con.execute("DELETE FROM members WHERE chat_id=? AND role='operator'", (message.chat.id,))
        return await message.reply("✅ 已删除全部操作员。")

    if text.startswith("设置费率") or text.startswith("设置汇率"):
        if not admin:
            return await message.reply("只有群管理员可以修改费率和汇率。")
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*$", text)
        if not m:
            return await message.reply("格式：设置费率3（表示扣除 3%）；设置汇率6.8")
        value = parse_decimal(m.group(1))
        with db() as con:
            if text.startswith("设置费率"):
                if value >= 100:
                    return await message.reply("费率需小于 100%。")
                con.execute("UPDATE groups SET fee_percent=? WHERE chat_id=?", (str(value),message.chat.id))
                reply = f"✅ 入款/下发默认费率设为 {value}%（乘数 {money(Decimal(1)-value/100)}）。"
            else:
                con.execute("UPDATE groups SET exchange_rate=? WHERE chat_id=?", (str(value),message.chat.id))
                reply = f"✅ 默认 U 汇率设为 {value}。"
        return await message.reply(reply)

    if text.startswith("设置日切"):
        if not admin:
            return await message.reply("只有群管理员可以设置日切。")
        m = re.search(r"(-1|(?:[0-9]|1[0-9]|2[0-3]))\s*$", text)
        if not m:
            return await message.reply("格式：设置日切6；设置日切-1 表示午夜日切。")
        hour = 0 if m.group(1) == "-1" else int(m.group(1))
        with db() as con:
            con.execute("UPDATE groups SET cutoff_hour=? WHERE chat_id=?", (hour,message.chat.id))
        return await message.reply(f"✅ 日切时间设为 {hour:02d}:00（机器人时区 {TZ.key}）。")

    if text.startswith("简洁模式"):
        if not admin:
            return await message.reply("只有群管理员可以更改账单显示设置。")
        m = re.search(r"([0-9]+)\s*$", text)
        limit = int(m.group(1)) if m else 6
        with db() as con:
            con.execute("UPDATE groups SET compact_limit=? WHERE chat_id=?", (max(1,min(limit,100)),message.chat.id))
        return await message.reply(f"✅ 简洁模式：最多显示 {max(1,min(limit,100))} 条。")
    if text == "完整模式":
        if not admin:
            return await message.reply("只有群管理员可以更改账单显示设置。")
        with db() as con:
            con.execute("UPDATE groups SET compact_limit=0 WHERE chat_id=?", (message.chat.id,))
        return await message.reply("✅ 已切换为完整账单模式。")
    if text == "开启分类记账" or text == "关闭分类记账":
        return await message.reply("分类前缀记账已可用，例如：欧元+100/7*0.9。分类管理界面尚未实现。")

    if text in {"上课", "下课"}:
        if not admin:
            return await message.reply("只有群管理员可以更改群发言权限。")
        try:
            permissions = ChatPermissions(can_send_messages=(text == "上课"), can_send_other_messages=(text == "上课"), can_add_web_page_previews=(text == "上课"))
            await message.bot.set_chat_permissions(message.chat.id, permissions)
            return await message.reply("✅ 已打开群发言。" if text == "上课" else "🔒 已关闭群发言。")
        except Exception as exc:
            log.info("Could not change group permissions: %s", exc)
            return await message.reply("操作失败：请确认我有管理员权限及管理群聊权限。")

    if text in {"显示账单", "账单", "总", "/我", "我的账单"}:
        user_filter = user_id if text in {"/我", "我的账单"} else None
        rows = entries_for(message.chat.id, today_start(message.chat.id).isoformat(), user_filter)
        cfg = group_row(message.chat.id)
        return await message.reply(render_entries(rows, int(cfg["compact_limit"])))
    if text == "删除账单" or text == "删除今日账单" or text == "删除全部账单":
        if not admin:
            return await message.reply("只有群管理员可以删除账单。")
        with db() as con:
            if text == "删除全部账单":
                con.execute("UPDATE entries SET voided=1 WHERE chat_id=? AND voided=0", (message.chat.id,))
            else:
                con.execute("UPDATE entries SET voided=1 WHERE chat_id=? AND created_at>=? AND voided=0", (message.chat.id,today_start(message.chat.id).isoformat()))
        return await message.reply("✅ 已将匹配账单标记为撤销（保留审计记录）。")

    if text in {"撤销入款", "撤销下发"}:
        if not await allowed_to_record(message):
            return await message.reply("你没有记账权限。")
        kind = "in" if text == "撤销入款" else "out"
        with db() as con:
            row = con.execute("SELECT id FROM entries WHERE chat_id=? AND user_id=? AND kind=? AND voided=0 ORDER BY id DESC LIMIT 1",(message.chat.id,user_id,kind)).fetchone()
            if row:
                con.execute("UPDATE entries SET voided=1 WHERE id=?",(row["id"],))
        return await message.reply(f"✅ 已撤销最近一笔{text[2:]}。" if row else "没有可撤销的记录。")

    if text == "删除" and message.reply_to_message:
        if not admin:
            return await message.reply("只有群管理员可以删除指定记录。")
        m = re.search(r"#(\d+)", message.reply_to_message.text or "")
        if not m:
            return await message.reply("请回复包含账单编号（如 #123）的机器人账单消息。")
        with db() as con:
            changed = con.execute("UPDATE entries SET voided=1 WHERE chat_id=? AND id=? AND voided=0",(message.chat.id,int(m.group(1)))).rowcount
        return await message.reply("✅ 记录已撤销。" if changed else "找不到该记录。")

    if text == "保存账单":
        if not admin:
            return await message.reply("只有群管理员可以导出完整账单。")
        rows = entries_for(message.chat.id, today_start(message.chat.id).isoformat(), limit=10000)
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["ID","时间","类型","操作员","对象","分类","金额","币种","汇率","乘数","折算"])
        for r in reversed(rows):
            writer.writerow([r["id"],r["created_at"],r["kind"],r["user_name"],r["target"],r["category"],r["amount"],r["currency"],r["exchange_rate"],r["multiplier"],r["equivalent"]])
        return await message.answer_document(BufferedInputFile(output.getvalue().encode("utf-8-sig"), filename="today-ledger.csv"))

    if text in {"管理员", "权限人", "显示操作员"}:
        with db() as con:
            ops = con.execute("SELECT name,role FROM members WHERE chat_id=? ORDER BY role,name",(message.chat.id,)).fetchall()
        admin_text = "Telegram 群管理员权限由 Telegram 管理；机器人记录的负责人/操作员：\n" + "\n".join(f"• {r['name']}（{r['role']}）" for r in ops)
        return await message.reply(admin_text)

    if text in {"通知所有人", "交易提醒", "记账置顶开启", "机器人退群", "查询映射表", "查询汇率", "Z0 OTC 币价", "lz", "lw", "lk"}:
        if text in {"lz", "lw", "lk", "Z0 OTC 币价"}:
            return await message.reply("实时 OTC 报价源未配置；为避免展示过期价格，请使用管理员设置的汇率。")
        if text == "机器人退群":
            if not admin:
                return await message.reply("只有群管理员可以移除机器人。")
            await message.reply("机器人即将退出群组。")
            return await message.bot.leave_chat(message.chat.id)
        return await message.reply("此辅助功能尚未启用。当前群汇率可通过「设置汇率6.8」设置；不支持个人信息查询。")

    # Explicitly decline sensitive-personal-data lookups instead of forwarding or storing query data.
    if re.search(r"查询\s*(手机号|身份证|银行卡|U地址)", text, re.I):
        return await message.reply("出于隐私与安全考虑，机器人不提供手机号、身份证、银行卡或加密货币地址的个人信息查询/识别功能。")

    if await transaction_handler(message, text):
        return

    # Configure shared group and owner records even if the group hasn't been initialized by the bot join event.
    if text.startswith("设置额度") and admin:
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*$", text)
        if m:
            with db() as con:
                con.execute("UPDATE groups SET limit_amount=? WHERE chat_id=?",(m.group(1),message.chat.id))
            return await message.reply("✅ 已设置额度提醒阈值。提醒通知功能暂未启用。")


async def main():
    if not TOKEN:
        raise SystemExit("Missing TELEGRAM_BOT_TOKEN environment variable")
    init_db()
    bot = Bot(TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
