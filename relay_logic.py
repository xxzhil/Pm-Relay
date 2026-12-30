"""relay3 逻辑层(可热重载):转发/过滤/命令。

核心 relay3.py 负责连接与状态,通过 register(C) 注入上下文 C。
改本文件(或 spam_filter.py)后核心会自动重载,连接不断、不用重启。
手动重载:在任意话题发 /reload。

合并版(2026-12-01):以朋友版(waylon1662/tg-pm-relay)分层架构为底,
并入 xxzhil 版 relay.py 的功能:广告三级打分 + 隔离复查话题、
/report 共享黑名单、回复 siy / siy 名字开话题、.id siy(可选,依赖 MiBot)、
自动归档限流、启动对账、重放防护、回环去重。详见 MERGE_NOTES.md。
"""

import asyncio
import html
import json
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from telethon import Button, events
from telethon.errors import FloodWaitError
from telethon.tl.functions.account import UpdateNotifySettingsRequest
from telethon.tl.functions.bots import SetBotCommandsRequest
from telethon.tl.functions.channels import GetParticipantRequest
from telethon.tl.functions.contacts import BlockRequest, GetBlockedRequest, SearchRequest, UnblockRequest
from telethon.tl.functions.folders import EditPeerFoldersRequest
from telethon.tl.functions.messages import (
    CreateForumTopicRequest,
    EditForumTopicRequest,
    ForwardMessagesRequest,
    GetForumTopicsRequest,
    ReadDiscussionRequest,
    SendReactionRequest,
)
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import (
    BotCommand,
    BotCommandScopeDefault,
    InputFolderPeer,
    InputNotifyPeer,
    InputPeerNotifySettings,
    MessageActionTopicCreate,
    MessageMediaWebPage,
    PeerChannel,
    PeerUser,
    ReactionCustomEmoji,
    ReactionEmoji,
    UpdateMessageReactions,
    User,
)

from spam_filter import AD_THRESHOLD as DEFAULT_AD_THRESHOLD
from spam_filter import ad_score

C = None  # 核心注入的上下文(register 时赋值)


# 机器人命令菜单(2026-12-02 移植自上游 waylon1662/tg-pm-relay):
# 聊天框打 / 弹出命令列表点选,兼容带 @机器人名 的命令写法。
BOT_COMMANDS = [
    ("dm", "主动私聊陌生人:/dm @用户名 [消息]"),
    ("unblock", "解除拉黑:/unblock [ID]"),
    ("blocklist", "查看拉黑名单"),
    ("report", "举报并拉黑当前话题的对方"),
    ("unverify", "取消验证:当前话题的对方下次私聊需重新验证"),
    ("lblock", "本地屏蔽:只拦中继转发,不调官方拉黑"),
    ("lunblock", "取消本地屏蔽"),
    ("release", "放行被隔离的人:/release <ID>(隔离话题里用)"),
    ("reload", "热重载逻辑层"),
    ("topics", "列出所有话题和直达链接"),
]


async def _set_bot_commands():
    """给机器人设命令菜单:聊天框打 / 自动跳出命令列表供点选(带说明)。"""
    try:
        await C.bot_client(SetBotCommandsRequest(
            scope=BotCommandScopeDefault(),
            lang_code="",
            commands=[BotCommand(command=c, description=d) for c, d in BOT_COMMANDS],
        ))
        C.log("机器人命令菜单已设置")
    except Exception as e:
        C.log(f"设置机器人命令菜单失败: {e!r}")


def register(ctx):
    global C
    C = ctx
    # 人机验证待验证表挂在 ctx 上,热重载不丢;放最前面,handler 注册完立刻就能用。
    if not hasattr(C, "pending_verify"):
        C.pending_verify = {}
    # 编辑/删除同步映射:热重载后模块是新的,内存索引从 state 重建。
    if not hasattr(C, "sync_map"):
        C.sync_map = C.state.setdefault("sync_map", {})
    if not hasattr(C, "sync_rev"):
        C.sync_rev = C.state.setdefault("sync_rev", {})
    _sync_index.clear()
    for _v in list(C.sync_map.values()):
        try:
            _sync_index.setdefault(int(_v[2]), set()).add(int(_v[1]))
        except Exception:
            pass
    reaction_mine.clear()
    ctx.user_client.add_event_handler(on_user_incoming, events.NewMessage(incoming=True))
    ctx.user_client.add_event_handler(on_user_outgoing, events.NewMessage(outgoing=True))
    # 陌生人人机验证按钮(2026-12-08):按钮是号端发给陌生人的,回调到号端。
    ctx.user_client.add_event_handler(on_user_callback, events.CallbackQuery)
    ctx.bot_client.add_event_handler(on_bot_incoming, events.NewMessage(incoming=True))
    # 隔离复查按钮(2026-12-02 移植自上游):点拉黑+举报/放行直接处理,不用记命令。
    ctx.bot_client.add_event_handler(on_bot_callback, events.CallbackQuery)
    # 编辑/删除同步(2026-12-01):群编辑/群删除只注册在 bot 侧,
    # 私聊编辑/删除只注册在 userbot 侧——两边都会收到同一条更新,注册两边会重复执行。
    ctx.bot_client.add_event_handler(on_bot_edited, events.MessageEdited(incoming=True))
    ctx.user_client.add_event_handler(on_user_edited, events.MessageEdited(incoming=True))
    ctx.bot_client.add_event_handler(on_bot_deleted, events.MessageDeleted)
    ctx.user_client.add_event_handler(on_user_deleted, events.MessageDeleted)
    # 已读同步(2026-12-01):对方已读私聊 -> 话题消息标已读(双勾),只注册在 userbot 侧。
    ctx.user_client.add_event_handler(on_user_read, events.MessageRead)
    # 贴表情同步(2026-12-02):双击消息贴的表情在话题和私聊之间双向同步,
    # 只注册在 userbot 侧(userbot 同时在群和私聊里,bot 不在私聊里)。
    # Raw 事件本身就是原始 Update,types 限定只收 UpdateMessageReactions。
    ctx.user_client.add_event_handler(on_user_reaction, events.Raw(types=UpdateMessageReactions))
    old_task = getattr(ctx, "_update_task", None)
    if old_task is not None:
        old_task.cancel()
    ctx._update_task = asyncio.create_task(_update_loop())
    # 验证过期清理只留一个在跑(热重载时取消旧的)。
    old_verify = getattr(ctx, "_verify_sweep_task", None)
    if old_verify is not None:
        old_verify.cancel()
    ctx._verify_sweep_task = asyncio.create_task(_verify_sweeper())
    asyncio.create_task(_set_bot_commands())
    old_shared = getattr(ctx, "_shared_blocklist_task", None)
    if old_shared is not None:
        old_shared.cancel()
    ctx._shared_blocklist_task = asyncio.create_task(shared_blocklist_loop())
    # 启动时一次性任务(对账 + 归档巡检):热重载时不再重复跑。
    if not getattr(ctx, "_startup_done", False):
        ctx._startup_done = True
        asyncio.create_task(_startup_tasks())
    return [
        (ctx.user_client, on_user_incoming),
        (ctx.user_client, on_user_outgoing),
        (ctx.user_client, on_user_callback),
        (ctx.bot_client, on_bot_incoming),
        (ctx.bot_client, on_bot_callback),
        (ctx.bot_client, on_bot_edited),
        (ctx.user_client, on_user_edited),
        (ctx.bot_client, on_bot_deleted),
        (ctx.user_client, on_user_deleted),
        (ctx.user_client, on_user_read),
        (ctx.user_client, on_user_reaction),
    ]


async def _startup_tasks():
    """启动时跑一次:话题对账(补映射、清理失效话题)+ 归档巡检。"""
    try:
        await reconcile_topics()
    except Exception as e:
        C.log(f"启动对账异常(忽略,不影响中继): {e!r}")
    try:
        await sweep_archives()
    except Exception as e:
        C.log(f"启动归档巡检异常(忽略,不影响中继): {e!r}")


# ---------- 版本自查:启动时查一次,之后每 6 小时查一次 GitHub 最新提交 ----------
# 目标仓库在 relay.json 里用 update_repo 配(默认 xxzhil/Pm-Relay)。
UPDATE_REPO_DEFAULT = "xxzhil/Pm-Relay"


def _update_repo():
    import json
    import os

    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay.json")
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("update_repo") or UPDATE_REPO_DEFAULT
    except Exception:
        return UPDATE_REPO_DEFAULT


def _update_notify_enabled():
    """relay.json 里 update_notify=false 时只记日志、不往群里发提示。"""
    import json
    import os

    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay.json")
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("update_notify", True) is not False
    except Exception:
        return True


def _fetch_latest_commit():
    import json
    import urllib.request

    repo = _update_repo()
    url = f"https://api.github.com/repos/{repo}/commits?per_page=1"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "tg-pm-relay", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    c = data[0]
    return repo, c["sha"], c["commit"]["message"].split("\n")[0], c["commit"]["committer"]["date"]


async def check_update():
    try:
        repo, sha, msg, date = await asyncio.to_thread(_fetch_latest_commit)
    except Exception as e:
        C.log(f"版本自查失败: {e!r}")
        return
    last = C.state.get("update_check_sha")
    if last is None:
        C.state["update_check_sha"] = sha
        C.save_json(C.STATE_PATH, C.state)
        C.log(f"版本自查:已记录当前版本 {sha[:7]}")
        return
    if sha != last:
        C.state["update_check_sha"] = sha
        C.save_json(C.STATE_PATH, C.state)
        C.log(f"版本自查:发现新版本 {sha[:7]} {msg}")
        if not _update_notify_enabled():
            return
        try:
            await C.bot_client.send_message(
                C.GROUP_ID,
                f"🔔 转发脚本有新版本\n最新提交:{msg}({date[:10]})\n仓库:https://github.com/{repo}",
            )
        except Exception as e:
            C.log(f"版本提示发送失败: {e!r}")
    else:
        C.log("版本自查:已是最新")


async def _update_loop():
    while True:
        await check_update()
        await asyncio.sleep(6 * 3600)


def display_name(user):
    name = ((user.first_name or "") + " " + (user.last_name or "")).strip()
    return name or (user.username or str(user.id))


def _plain(t):
    if t is None:
        return ""
    if isinstance(t, str):
        return t
    if isinstance(t, dict):
        return _plain(t.get("text"))
    return _plain(getattr(t, "text", None))


def message_text(msg):
    text = getattr(msg, "text", None) or ""
    try:
        todo = getattr(getattr(msg, "media", None), "todo", None)
        if todo is not None:
            parts = [_plain(getattr(todo, "title", None))]
            items = getattr(todo, "items", None) or getattr(todo, "list", None)
            if items is None and hasattr(todo, "to_dict"):
                try:
                    d = todo.to_dict()
                    items = d.get("items") or d.get("list") or []
                except Exception:
                    items = []
            for it in items or []:
                parts.append(_plain(it.get("title") or it.get("text") if isinstance(it, dict) else getattr(it, "title", None) or getattr(it, "text", None)))
            todo_text = " ".join(p for p in parts if p)
            if todo_text:
                return (text + " " + todo_text).strip() if text else todo_text
    except Exception:
        pass
    return text


def _cap(d, limit=3000):
    if len(d) > limit:
        for k in list(d)[: len(d) - limit]:
            del d[k]


def is_replay(message):
    """重放的旧消息(早于启动前 30 分钟):重部署/重启后 session 追赶离线消息会重放,
    跳过它,防止旧私聊/旧回复被重复转发。"""
    date = getattr(message, "date", None)
    if date is None:
        return False
    try:
        return date.timestamp() < C.start_ts - 1800
    except Exception:
        return False


def remember_relayed(topic_id, msg_id):
    """记下本服务发进话题的消息 ID,防回环(自己的消息不再当成回复转发)。"""
    lst = C.relayed.setdefault(str(topic_id), [])
    lst.append(msg_id)
    if len(lst) > 1000:
        del lst[: len(lst) - 1000]
    C.save_json(C.STATE_PATH, C.state)


# ---- 编辑/删除同步(2026-12-01):话题消息 <-> 私聊消息的映射 ----
# 只有本次启动后发出的消息才有映射(映射存在 state 里,重部署/删 state 后丢失),
# 旧消息编辑/删除了同步不了。映射只保留最近 2000 对。
SYNC_MAP_MAX_PAIRS = 2000
_sync_index = {}  # dm_msg_id -> {user_id,...}:私聊删除事件不带 chat,靠它定位是哪个人的私聊
# 贴表情同步用:本账号在每条消息上贴了什么,用来从聚合计数里减掉自己的,
# 剩下的就是对方贴的。只放内存,不持久化。key (side, msg_id),side "t"=话题
# "d"=私聊;value set of ("e", emoticon) | ("c", document_id)。
reaction_mine = {}


def _remember_sync_pair(topic_msg_id, user_id, dm_msg_id, direction):
    """记一对中继消息的映射。direction "out":话题里用户打的字 -> 发给对方的私聊消息;
    direction "in":对方私聊原消息 -> 话题里的副本。"""
    C.sync_map[str(topic_msg_id)] = [direction, int(user_id), int(dm_msg_id)]
    if direction == "in":
        C.sync_rev[f"{user_id}:{dm_msg_id}"] = int(topic_msg_id)
    _sync_index.setdefault(int(dm_msg_id), set()).add(int(user_id))
    if len(C.sync_map) > SYNC_MAP_MAX_PAIRS:
        for k in list(C.sync_map)[:500]:
            _forget_sync_pair(topic_msg_id=int(k), save=False)
    C.save_json(C.STATE_PATH, C.state)


def _forget_sync_pair(topic_msg_id=None, user_id=None, dm_msg_id=None, save=True):
    """删一对映射(同步删除后清理,避免下次再查到已删的消息)。"""
    if topic_msg_id is not None:
        pair = C.sync_map.pop(str(topic_msg_id), None)
        if pair:
            _u, _d = pair[1], pair[2]
            if pair[0] == "in":
                C.sync_rev.pop(f"{_u}:{_d}", None)
            s = _sync_index.get(_d)
            if s:
                s.discard(_u)
                if not s:
                    _sync_index.pop(_d, None)
    elif user_id is not None and dm_msg_id is not None:
        tid = C.sync_rev.pop(f"{user_id}:{dm_msg_id}", None)
        if tid is not None:
            C.sync_map.pop(str(tid), None)
        s = _sync_index.get(int(dm_msg_id))
        if s:
            s.discard(int(user_id))
            if not s:
                _sync_index.pop(int(dm_msg_id), None)
    if save:
        C.save_json(C.STATE_PATH, C.state)


def _topic_user(topic_id):
    """话题 ID 反查用户 ID(编辑/删除同步要知道往哪个私聊发)。"""
    for uid, tid in C.topics.items():
        if int(tid) == int(topic_id):
            return int(uid)
    return None


async def _mark_dm_read(user_id, dm_id):
    """对方私聊消息已进话题,标为已读:对方那边那条消息的勾变双勾。
    失败只记日志,不影响中继。"""
    try:
        await C.user_client.send_read_acknowledge(user_id, max_id=int(dm_id))
    except Exception as e:
        C.log(f"标已读失败 user={user_id} dm={dm_id}: {e!r}")


async def _mark_topic_read(user_id, topic_id, max_topic_msg_id):
    """对方已读私聊 -> 把话题里对应的消息标为已读:你的话题消息变双勾。
    先按话题标已读(messages.readDiscussion,话题是 thread,msg_id=话题号);
    服务器不接受时退回整群标已读(channels.readHistory)。"""
    try:
        await C.user_client(ReadDiscussionRequest(
            peer=C.GROUP_ID, msg_id=int(topic_id), read_max_id=int(max_topic_msg_id)))
    except Exception as e:
        C.log(f"readDiscussion 失败 user={user_id}: {e!r},退回整群标已读")
        try:
            await C.user_client.send_read_acknowledge(C.GROUP_ID, max_id=int(max_topic_msg_id))
        except Exception as e2:
            C.log(f"已读同步失败 user={user_id} topic={topic_id}: {e2!r}")


def _reaction_key(reaction):
    """把一个 Reaction 对象转成可比较的 key;付费星星等不同步,返回 None。"""
    if reaction is None:
        return None
    cls = reaction.__class__.__name__
    if cls == "ReactionEmoji":
        return ("e", reaction.emoticon)
    if cls == "ReactionCustomEmoji":
        return ("c", int(reaction.document_id))
    return None  # ReactionPaid / ReactionEmpty 等不同步


def _reaction_keys_from_results(results):
    keys = set()
    for rc in results or []:
        if getattr(rc, "count", 0) > 0:
            k = _reaction_key(getattr(rc, "reaction", None))
            if k:
                keys.add(k)
    return keys


def _reactions_to_tl(keys):
    out = []
    for k in sorted(keys, key=lambda x: (x[0], str(x[1]))):
        if k[0] == "e":
            out.append(ReactionEmoji(emoticon=k[1]))
        elif k[0] == "c":
            out.append(ReactionCustomEmoji(document_id=int(k[1])))
    return out


async def _apply_reaction(peer, msg_id, keys, side):
    """把本账号在 (peer, msg_id) 上的贴表情设成 keys(空集=全部取消)。
    先乐观更新 reaction_mine 防自己触发的更新回环,失败再还原。"""
    old = reaction_mine.get((side, int(msg_id)), set())
    reaction_mine[(side, int(msg_id))] = set(keys)
    try:
        if keys:
            await C.user_client(SendReactionRequest(peer=peer, msg_id=int(msg_id), reaction=_reactions_to_tl(keys)))
        else:
            await C.user_client(SendReactionRequest(peer=peer, msg_id=int(msg_id), reaction=None))
    except Exception as e:
        reaction_mine[(side, int(msg_id))] = old
        C.log(f"反应同步失败 {side} msg={msg_id}: {e!r}")


def resolve_anchor(quote_dm):
    """私聊被引用消息 ID -> 话题副本消息 ID。"""
    if not quote_dm:
        return None
    v = C.sent_map.get(str(quote_dm))
    if v:
        return int(v)
    for gid, dmid in C.fwd_map.items():
        if dmid == quote_dm:
            return int(gid)
    return None


def resolve_quote_dm(topic_msg_id):
    """话题被引用消息 ID -> 私聊原消息 ID。"""
    v = C.fwd_map.get(str(topic_msg_id))
    if v:
        return int(v)
    for dmid, gid in C.sent_map.items():
        if int(gid) == topic_msg_id:
            return int(dmid)
    return None


async def _delete_topic(topic_id):
    """用 Bot API deleteForumTopic 真删话题(Telethon 无此接口,2026-12-02 实测可用)。
    成功返回 None,失败返回 Telegram 的错误描述(2026-12-03:以前只返回 False,
    调用方不知道原因,还照发"话题已删除"的假确认)。"""
    def _call():
        data = urllib.parse.urlencode(
            {"chat_id": C.GROUP_ID, "message_thread_id": int(topic_id)}).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{C.bot_token}/deleteForumTopic", data=data)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            # HTTPError 的 body 里有 Telegram 返回的真正错误原因
            # (如 "Bad Request: not enough rights to manage topics"),
            # 直接抛 HTTPError 只会看到一句 400,查不出原因(2026-12-03 删话题失败的教训)。
            try:
                out = json.loads(e.read().decode("utf-8"))
                desc = out.get("description") or f"HTTP {e.code}"
            except Exception:
                desc = f"HTTP {e.code}"
            raise RuntimeError(f"Bot API deleteForumTopic 失败: {desc}")

    try:
        res = await asyncio.to_thread(_call)
        if bool(res.get("ok")):
            C.log(f"删除话题 topic={topic_id} ok=True")
            return None
        err = res.get("description") or "未知错误"
        C.log(f"删除话题失败 topic={topic_id}: {err}")
        return err
    except Exception as e:
        err = str(e)
        C.log(f"删除话题失败 topic={topic_id}: {err}")
        return err


async def _block_cleanup(user_id):
    """拉黑后同步清理:删话题映射并真删话题(2026-12-02)。
    返回 (话题 id, 删话题失败原因):删成功或无话题时原因是 None。"""
    key = str(user_id)
    tid = C.topics.pop(key, None)
    C.titles.pop(key, None)
    C.save_json(C.STATE_PATH, C.state)
    del_err = None
    if tid:
        del_err = await _delete_topic(tid)
    return tid, del_err


def _topic_del_note(tid, del_err):
    """删话题结果的确认文案(2026-12-09,同步 waylon v2026.12.09):
    没话题时不声称已删除;删成功说已删除;删失败如实说原因,
    是权限问题时提示给机器人开「管理话题」权限。"""
    if tid is None:
        return ""
    if del_err is None:
        return "话题已删除"
    hint = ""
    low = del_err.lower()
    if "manage topics" in low or "not enough rights" in low:
        bot_name = getattr(C, "BOT_USERNAME", None) or "sixian_relay_bot"
        hint = f"\n请在群设置里给 @{bot_name} 开启「管理话题」权限,可手动删除话题。"
    return f"话题未能自动删除(删话题失败:{del_err}){hint}"


async def _do_block(user_id, report=False, report_reasons=None, report_sample=None):
    """拉黑(或举报+拉黑)并同步删话题,确认发到 General(话题已删)。
    举报时还会发到共享黑名单频道(合并版特有,上游没有这一步)。"""
    key = str(user_id)
    name = key
    username = None
    try:
        entity = await C.user_client.get_entity(user_id)
        if entity is not None:
            name = display_name(entity)
            username = getattr(entity, "username", None)
    except Exception:
        pass
    if name == key:
        name = (C.blocked.get(key) or {}).get("name") or key
    C.blocked[key] = {"name": name, "at": time.strftime("%Y-%m-%d %H:%M")}
    C.quarantined.pop(key, None)
    C.save_json(C.STATE_PATH, C.state)
    await block_user(user_id)
    _tid, del_err = await _block_cleanup(user_id)
    verb = "已举报并拉黑" if report else "已拉黑"
    # 删话题结果如实报(2026-12-09,同步 waylon v2026.12.09):没话题不声称已删除,
    # 删失败说原因并提示开「管理话题」权限(2026-12-03 教训:bot 缺权限时确认
    # 写已删除但话题还在)。
    topic_note = _topic_del_note(_tid, del_err)
    topic_part = f",{topic_note}" if topic_note else ""
    extra = ""
    if report:
        shared = await post_shared_report(user_id, name, username,
                                          reasons=report_reasons, sample=report_sample)
        if shared:
            extra = "\n已发到共享黑名单频道,别的部署也会自动拉黑这个号"
        elif not C.shared_channel:
            extra = "\n共享黑名单频道未配置,这次只拦了自己这边"
        else:
            extra = "\n共享频道发送失败,这次只拦了自己这边;请稍后重发一次 /report"
    await C.bot_client.send_message(
        C.GROUP_ID,
        f"🚫 {verb} {name}(ID {user_id}){topic_part}\n"
        "对方已拉入 Telegram 官方黑名单,无法再给你发消息。\n"
        f"解除:在任意话题发 /unblock {user_id}{extra}",
    )
    C.log(f"{verb} user={user_id}")
    return name


async def block_user(user_id):
    try:
        peer = await C.user_client.get_input_entity(user_id)
        await C.user_client(BlockRequest(id=peer))
        C.log(f"Telegram 已拉黑 user={user_id}")
    except Exception as e:
        C.log(f"Telegram 拉黑失败 user={user_id}: {e!r}")


async def unblock_user(user_id):
    try:
        peer = await C.user_client.get_input_entity(user_id)
        await C.user_client(UnblockRequest(id=peer))
        C.log(f"Telegram 已解除拉黑 user={user_id}")
    except Exception as e:
        C.log(f"Telegram 解除拉黑失败 user={user_id}: {e!r}")


def is_contact_user(user):
    return bool(getattr(user, "contact", False) or getattr(user, "mutual_contact", False))


async def _delete_later(client, msg_ids, delay):
    """延迟删除群消息。指令 1 秒后删;提示留着不删(2026-12-02)。"""
    await asyncio.sleep(delay)
    try:
        await client.delete_messages(C.GROUP_ID, msg_ids)
    except Exception as e:
        C.log(f"自动删除失败 ids={msg_ids}: {e!r}")


def _del_cmd(msg):
    """指令消息 1 秒后自动删(2026-12-02:所有指令都自动删,机器人提示留着)。"""
    asyncio.create_task(_delete_later(C.user_client, [msg.id], 1))


# ---------- 自动归档(带限流) ----------
ARCHIVE_MIN_INTERVAL = 60  # 同一用户两次归档调用最短间隔(秒)
_archive_blocked_until = 0.0  # FloodWait 解禁时间戳(单调时间);在此之前跳过所有归档调用
_archive_last_ok = {}  # user_id -> 上次归档成功的时间戳(单调时间)
_archive_dirty = set()  # user_id: 上次归档成功后又有新活动(对方发来或本号发出),需重新归档
_archive_resweep_scheduled = False  # 是否已有补扫后台任务在等限流解禁(防重复挂)
_sweep_running = False  # 归档巡检是否正在跑(防启动巡检和补扫并发)


def mark_archive_dirty(user_id):
    """标记该用户的私聊在上次归档后又有活动(已被顶回主列表),下次
    maybe_archive 不再按"已归档"跳过。"""
    _archive_dirty.add(user_id)


def _schedule_archive_resweep():
    """撞限流后挂一个补扫后台任务:解禁后自动再跑一遍巡检。
    已挂一个就不再挂;任务跑完(或跳过)清标志。只在 maybe_archive 撞
    FloodWaitError 时调用,平时不产生后台任务。"""
    global _archive_resweep_scheduled
    if _archive_resweep_scheduled:
        return
    _archive_resweep_scheduled = True
    asyncio.create_task(_archive_resweep_after_wait())


async def _archive_resweep_after_wait():
    """补扫后台任务:睡到限流解禁时间,跑一遍文件夹感知的巡检。
    巡检正在跑就跳过;失败只记日志,不影响中继。"""
    global _archive_resweep_scheduled
    try:
        delay = _archive_blocked_until - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        if _sweep_running:
            C.log("补扫跳过:已有归档巡检在跑")
            return
        await sweep_archives()
    except Exception as e:
        C.log(f"补扫归档异常(忽略,不影响中继): {e!r}")
    finally:
        _archive_resweep_scheduled = False


async def maybe_archive(user, verbose=True):
    """非联系人私聊归档(移到归档文件夹 folder_id=1),返回本次是否确认已归档。
    联系人(含互为联系人)不归档。失败只记日志,不影响转发。
    归档成功后顺手永久静音(2026-12-02 移植自上游 d37b337):归档聊天不再弹通知。
    节流:EditPeerFoldersRequest 限流很严,同一用户 1 分钟内多次调用、或短时间
    内几十次调用就会触发 FloodWait(实测 3161 秒)。2026-12-02 之前是"10 分钟
    内成功过就跳过",但新消息会把已归档私聊顶回主列表,导致活跃对话里 10 分钟
    都归不回去(2026-12-02 宋城 8244601956 实例)。现在改脏标记:有新活动就标
    记,只有"最近归档过且之后无活动"才跳过;真正调接口时同一用户至少间隔 60 秒。
    撞上 FloodWait 后记下解禁时间,窗口内不再调用,只记一次,不刷屏。
    2026-12-05 补扫:撞限流时挂一个后台任务,解禁后自动再跑一遍巡检
    (见 _schedule_archive_resweep),不再靠下条消息或下次重启才补归档。"""
    global _archive_blocked_until
    if is_contact_user(user):
        return False
    now = time.monotonic()
    if now < _archive_blocked_until:
        return False
    last = _archive_last_ok.get(user.id)
    if last is not None and now - last < ARCHIVE_MIN_INTERVAL:
        if user.id not in _archive_dirty:
            return True  # 最近归档过且之后无活动,视为已归档,不再调用
        return False  # 有新活动但距上次调用不到 60 秒,先跳过(脏标记保留,下次活动再试)
    try:
        peer = await C.user_client.get_input_entity(user)
    except FloodWaitError as e:
        _archive_blocked_until = time.monotonic() + e.seconds + 60
        C.log(f"自动归档被限流, {e.seconds} 秒后恢复(期间跳过归档,不再刷日志): {e!r}")
        _schedule_archive_resweep()
        return False
    except Exception as e:
        C.log(f"自动归档失败 user={user.id}: {e!r}")
        return False
    try:
        await C.user_client(
            EditPeerFoldersRequest(folder_peers=[InputFolderPeer(peer=peer, folder_id=1)])
        )
        _archive_last_ok[user.id] = now
        _archive_dirty.discard(user.id)
        if verbose:
            C.log(f"已自动归档非联系人私聊 user={user.id}")
    except FloodWaitError as e:
        _archive_blocked_until = time.monotonic() + e.seconds + 60
        C.log(f"自动归档被限流, {e.seconds} 秒后恢复(期间跳过归档,不再刷日志): {e!r}")
        _schedule_archive_resweep()
        return False
    except Exception as e:
        C.log(f"自动归档失败 user={user.id}: {e!r}")
        return False
    # 归档后顺手静音(2026-12-02 移植自上游 d37b337):归档聊天不再弹通知
    try:
        await C.user_client(
            UpdateNotifySettingsRequest(
                peer=InputNotifyPeer(peer=peer),
                settings=InputPeerNotifySettings(mute_until=2**31 - 1),
            )
        )
        if verbose:
            C.log(f"已静音归档私聊 user={user.id}")
    except Exception as e:
        C.log(f"静音失败 user={user.id}: {e!r}")
    return True


async def _dialog_folder_map():
    """一次拉全部对话,建 user_id -> folder_id 映射(folder_id=1 已归档,
    None/0 在主列表)。供巡检先查文件夹状态,只对真正在主列表的私聊调
    归档接口。拉取失败返回 None,巡检退回逐个确认(旧行为)。
    2026-12-09:Telegram 偶发 "internal issues" 会导致 GetDialogs 只返回
    部分对话(巡检计数从 89 掉到 17),拉取失败时最多重试 3 次,每次间隔 5 秒。"""
    last_err = None
    for attempt in range(3):
        folders = {}
        try:
            async for d in C.user_client.iter_dialogs():
                ent = getattr(d, "entity", None)
                if ent is None or not isinstance(ent, User):
                    continue
                raw = getattr(d, "dialog", None)
                folders[ent.id] = getattr(raw, "folder_id", None) if raw is not None else None
            return folders
        except Exception as e:
            last_err = e
            C.log(f"拉对话列表失败(第 {attempt + 1}/3 次): {e!r}")
            if attempt < 2:
                await asyncio.sleep(5)
    C.log(f"拉对话列表失败,巡检退回逐个确认: {last_err!r}")
    return None


async def sweep_archives():
    """启动巡检:把已有话题的陌生人私聊逐个确认归档状态。
    服务重启期间被顶回主列表的私聊,靠这一遍补齐,不必等对方下条消息。
    每次成功归档后停 3 秒(2026-12-03):EditPeerFoldersRequest 限流很严,
    启动时几十个归档请求一下子打出去会触发 FloodWait(实测 3770 秒),
    之后一小时内全部归档都被禁,陌生人私聊就"经常不自动归档"。
    2026-12-05 改文件夹感知:先一次拉对话列表,只对真正在主列表的私聊调
    接口,已归档的不调接口直接记为已确认;映射里找不到对话的跳过(没有对话
    就没什么可归档)。限流后补扫也走这里(见 _archive_resweep_after_wait)。
    巡检正在跑时直接跳过,防启动巡检和补扫并发。"""
    global _sweep_running
    if _sweep_running:
        C.log("归档巡检跳过:已有巡检在跑")
        return
    _sweep_running = True
    try:
        folders = await _dialog_folder_map()
        n = 0
        for key in list(C.topics.keys()):
            uid = int(key)
            if folders is not None:
                if uid not in folders:
                    continue  # 没有对话就没什么可归档
                if folders[uid] == 1:
                    n += 1  # 已在归档文件夹,直接记为已确认,不调接口
                    continue
            try:
                entity = await C.user_client.get_entity(uid)
            except Exception:
                continue
            if entity is not None and await maybe_archive(entity, verbose=False):
                n += 1
                await asyncio.sleep(3)
        C.log(f"启动归档巡检完成: 已确认归档 {n} 个陌生人私聊")
    finally:
        _sweep_running = False


async def _topic_alive(topic_id):
    try:
        msg = await C.bot_client.get_messages(C.GROUP_ID, ids=topic_id)
        return msg is not None
    except Exception:
        return True


async def reconcile_topics():
    """启动对账:按群里话题标题的 ' | <user_id>' 后缀重建映射。
    补齐新话题;只清理经确认已失效的话题映射(逐个验活),避免误删
    朋友版旧话题(标题里没有 ID 后缀,无法从标题反推)。
    只有完整取完话题列表才做清理,取不到或取一半时只补齐、不清理。"""
    try:
        found = {}
        offset_date = None
        offset_id = 0
        offset_topic = 0
        complete = False
        while True:
            res = await C.user_client(GetForumTopicsRequest(
                peer=C.GROUP_ID, offset_date=offset_date,
                offset_id=offset_id, offset_topic=offset_topic, limit=100))
            batch = getattr(res, "topics", []) or []
            if not batch:
                complete = True
                break
            for t in batch:
                m = re.search(r"\|\s*(\d+)\s*$", getattr(t, "title", "") or "")
                if m:
                    uid = m.group(1)
                    if uid not in found or t.id > found[uid]:
                        found[uid] = t.id
            if len(batch) < 100:
                complete = True
                break
            last = batch[-1]
            offset_date = getattr(last, "date", None)
            offset_id = getattr(last, "id", 0)
            offset_topic = getattr(last, "id", 0)
        added = 0
        blocked = C.state.get("blocked", {})
        for uid, tid in found.items():
            if uid in blocked:
                continue  # 已拉黑的人不重建映射(2026-12-02)
            if C.topics.get(uid) != tid:
                C.topics[uid] = tid
                added += 1
        removed = 0
        if complete and found:
            for uid in list(C.topics):
                if uid not in found:
                    # 标题里没 ID 后缀的旧话题无法反推,逐个验活,确认没了才删映射。
                    if not await _topic_alive(C.topics[uid]):
                        del C.topics[uid]
                        removed += 1
        if added or removed:
            C.save_json(C.STATE_PATH, C.state)
        C.log(f"话题对账完成: 群内 {len(found)} 个用户话题,补齐 {added} 个"
              f",清理失效 {removed} 个")
    except Exception as e:
        C.log(f"话题对账失败(用现有映射继续): {e!r}")

# ---------- 话题 ----------
def _quarantine_title():
    """隔离复查话题名(默认 '🗑 垃圾消息'),relay.json 可配 quarantine_topic_title。"""
    return getattr(C, "quarantine_title", "🗑 垃圾消息") or "🗑 垃圾消息"


def _ad_threshold():
    return getattr(C, "ad_threshold", DEFAULT_AD_THRESHOLD) or DEFAULT_AD_THRESHOLD


async def _create_forum_topic(title):
    result = await C.bot_client(
        CreateForumTopicRequest(peer=C.GROUP_ID, title=title, icon_color=0x6FB9F0)
    )
    updates = getattr(result, "updates", [])
    if not isinstance(updates, list):
        updates = getattr(updates, "updates", [])
    for upd in updates:
        msg = getattr(upd, "message", None)
        if msg is not None and isinstance(
            getattr(msg, "action", None), MessageActionTopicCreate
        ):
            return msg.id
    raise RuntimeError("创建话题失败:未在返回中找到话题消息")


async def _rebuild_topic_for_thread(topic_id):
    """按话题 ID 反查用户,作废已删话题映射并重建,返回新话题 ID(失败返回 None)。
    供转发进话题报 thread not found 时调用:只验一次的 verified_topics
    缓存会让已删话题一直复用,消息反复丢进已删话题。"""
    key = None
    for k, tid in list(C.topics.items()):
        if tid == topic_id:
            key = k
            break
    if key is None:
        return None
    C.topics.pop(key, None)
    C.verified_topics.discard(key)
    C.save_json(C.STATE_PATH, C.state)
    C.log(f"话题已被删除,重建 user={key} old_topic={topic_id}")
    try:
        user = await C.user_client.get_entity(int(key))
    except Exception:
        return None
    try:
        return await ensure_topic(user)
    except Exception as e:
        C.log(f"重建话题失败 user={key}: {e!r}")
        return None


async def ensure_topic(user):
    """给私聊用户开/取话题。标题带 ' | <id>' 后缀,供启动对账反推。
    话题名:显示名(默认) / 用户名 / '新消息'。"""
    key = str(user.id)
    if key in C.topics and key in C.verified_topics:
        return C.topics[key]
    async with C.topic_lock:
        if key in C.topics:
            if key in C.verified_topics:
                return C.topics[key]
            topic_id = C.topics[key]
            if await _topic_alive(topic_id):
                C.verified_topics.add(key)
                return topic_id
            C.log(f"话题已失效 user={user.id} topic={topic_id},删掉映射重建话题")
            del C.topics[key]
            C.save_json(C.STATE_PATH, C.state)
        try:
            fresh = await C.user_client.get_entity(user.id)
            if fresh is not None:
                user = fresh
        except Exception as e:
            C.log(f"刷新用户信息失败 user={user.id}: {e!r}")
        # 标题带 ID 后缀:群里按标题能找到对应用户,服务重启后对账也能重建映射。
        title = (display_name(user) or "").strip()
        if not title and getattr(user, "username", None):
            title = f"@{user.username}"
        title = f"{title or '新消息'} | {user.id}"[:128]
        topic_id = await _create_forum_topic(title)
        C.topics[key] = topic_id
        C.titles[key] = title
        C.verified_topics.add(key)
        C.save_json(C.STATE_PATH, C.state)
        uname = f"@{user.username}" if user.username else "(无用户名)"
        header = (
            f"👤 {display_name(user)}\n"
            f"用户名:{uname}\n"
            f"ID:{user.id}\n"
            f"—— 直接在这个话题里打字/发图回复,就会以本号名义发给对方 ——"
        )
        sent = await C.bot_client.send_message(
            C.GROUP_ID, header, reply_to=topic_id,
            buttons=[[
                Button.inline("🚫 拉黑+举报", f"t:report:{user.id}".encode()),
            ]],
        )
        remember_relayed(topic_id, sent.id)
        C.log(f"新建话题 user={user.id} topic={topic_id}")
        await maybe_archive(user)
        return topic_id


async def ensure_spam_topic():
    """隔离复查话题(垃圾话题):标题可配(默认 '🗑 垃圾消息');已有缓存的映射先验活。"""
    async with C.topic_lock:
        topic_id = C.state.get("spam_topic")
        if topic_id:
            if await _topic_alive(topic_id):
                return topic_id
            C.log(f"垃圾话题已失效 topic={topic_id},重建")
        topic_id = await _create_forum_topic(_quarantine_title())
        C.state["spam_topic"] = topic_id
        C.save_json(C.STATE_PATH, C.state)
        header = (
            f"{_quarantine_title()}\n"
            "命中广告打分阈值的私聊会被转到这里,不单独建话题,等你复查。\n"
            "确认是广告:发 /report <ID> 举报并拉黑(会发到共享黑名单);\n"
            "误杀:发 /release <ID> 放行,对方的消息会恢复正常中继。"
        )
        await C.bot_client.send_message(C.GROUP_ID, header, reply_to=topic_id)
        C.log(f"新建垃圾话题 topic={topic_id}")
        return topic_id


async def maybe_rename_topic(user, topic_id):
    """对方改名后同步话题标题(保留 ' | <id>' 后缀)。失败也记录标题,避免每条消息重试。"""
    key = str(user.id)
    want_name = (display_name(user) or "").strip()
    if not want_name and getattr(user, "username", None):
        want_name = f"@{user.username}"
    new_title = f"{want_name or '新消息'} | {user.id}"[:128]
    if not new_title or C.titles.get(key) == new_title:
        return
    try:
        await C.bot_client(
            EditForumTopicRequest(peer=C.GROUP_ID, topic_id=topic_id, title=new_title)
        )
        C.log(f"话题改名同步 user={user.id} topic={topic_id} -> {new_title!r}")
    except Exception as e:
        C.log(f"话题改名失败 user={user.id} topic={topic_id}: {e!r}")
    C.titles[key] = new_title
    C.save_json(C.STATE_PATH, C.state)


async def _forward_spam(sender, message_id, topic_id):
    await C.user_client(
        ForwardMessagesRequest(
            from_peer=sender.id,
            id=[message_id],
            to_peer=C.GROUP_ID,
            top_msg_id=topic_id,
            random_id=[random.getrandbits(63)],
        )
    )


async def quarantine_message(sender, message, score, reasons):
    """把疑似广告进隔离复查话题,并记入 state['quarantined'],附 /report /release。
    失败(比如话题创建失败)时返回 False,调用方应把消息按正常流程转发。"""
    key = str(sender.id)
    q = C.quarantined.get(key) or {"name": display_name(sender), "at": time.strftime("%Y-%m-%d %H:%M"), "count": 0}
    q["count"] += 1
    q["reasons"] = reasons
    q["sample"] = (getattr(message, "text", None) or "")[:200]
    C.quarantined[key] = q
    C.save_json(C.STATE_PATH, C.state)
    topic_id = await ensure_spam_topic()
    uname = f"@{sender.username}" if getattr(sender, "username", None) else "无"
    header = (
        f"🚫 疑似广告(评分 {score})\n"
        f"👤 {display_name(sender)} {uname} (ID {sender.id})\n"
        f"原因:{'、'.join(reasons) if reasons else '纯表情拼字'}\n"
        "点下面的按钮处理(命令也还能用:/report /release <ID>)"
    )
    try:
        sent = await C.bot_client.send_message(
            C.GROUP_ID, header, reply_to=topic_id,
            buttons=[[
                Button.inline("🚫 拉黑+举报", f"q:report:{sender.id}".encode()),
                Button.inline("✅ 放行", f"q:release:{sender.id}".encode()),
            ]],
        )
        remember_relayed(topic_id, sent.id)
        await _forward_spam(sender, message.id, topic_id)
        C.log(f"疑似广告进隔离复查 user={sender.id} score={score} reasons={reasons}")
        await maybe_archive(sender, verbose=False)
        return True
    except Exception as e:
        C.log(f"隔离复查失败 user={sender.id}: {e!r}")
        return False


# ---------- 陌生人私聊 -> 话题(机器人发) ----------

async def post_inbound(sender, msg, topic_id):
    try:
        return await _post_inbound_once(sender, msg, topic_id)
    except Exception as e:
        err = repr(e).lower().replace("_", " ")
        # 话题已被删(thread not found):作废映射、重建话题并重试一次,别丢消息。
        # Telethon 的报错是 MESSAGE_THREAD_NOT_FOUND,下划线要先转空格再匹配。
        if "thread not found" in err:
            try:
                new_tid = await _rebuild_topic_for_thread(topic_id)
                if new_tid:
                    sent = await _post_inbound_once(sender, msg, new_tid, reply_to_override=new_tid)
                    C.log(f"话题重建后重试成功 topic={new_tid}")
                    return sent
            except Exception as e2:
                C.log(f"话题重建重试失败 topic={topic_id}: {e2!r}")
        raise


async def _post_inbound_once(sender, msg, topic_id, reply_to_override=None):
    rt = getattr(msg, "reply_to", None)
    quote_dm = getattr(rt, "reply_to_msg_id", None) if rt else None
    anchor = resolve_anchor(quote_dm)
    reply_to = reply_to_override if reply_to_override is not None else (anchor or topic_id)
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaWebPage):
        media = None
    is_todo = media is not None and getattr(media, "todo", None) is not None
    sent = None
    if media is None or is_todo:
        text = message_text(msg) if is_todo else (msg.raw_text or "")
        entities = None if is_todo else (msg.entities or None)
        if "@" in text and "." in text.split("@")[-1]:
            # 带邮箱的消息可能被客户端过滤(如 Reza)藏掉;@ 后插零宽字符并去掉实体,
            # 话题里可见可复制(2026-12-21 实测)。
            pass  # 邮箱原文发送,不插零宽字符(2026-12-30 修复复制空格 bug)
        try:
            sent = await C.bot_client.send_message(
                C.GROUP_ID, text, reply_to=reply_to, formatting_entities=entities
            )
        except Exception:
            sent = await C.bot_client.send_message(C.GROUP_ID, text, reply_to=reply_to)
    elif getattr(media, "poll", None) is not None or getattr(media, "dice", None) is not None \
            or getattr(media, "contact", None) is not None or getattr(media, "geo", None) is not None \
            or getattr(media, "venue", None) is not None:
        # 投票/骰子/联系人/位置等小众类型:机器人重发不了,userbot 直接原生转发(无引用框)
        result = await C.user_client(
            ForwardMessagesRequest(
                from_peer=sender.id,
                id=[msg.id],
                to_peer=C.GROUP_ID,
                top_msg_id=topic_id,
                random_id=[random.getrandbits(63)],
            )
        )
        updates = getattr(result, "updates", [])
        if not isinstance(updates, list):
            updates = getattr(updates, "updates", [])
        for upd in updates:
            m = getattr(upd, "message", None)
            if m is not None and getattr(m, "id", None):
                sent = m
                C.skip_bot_relay.add(m.id)
    else:
        # 常规媒体:转发到中转群(静默,已归档,不打扰)-> 机器人重发进话题 -> 删中转消息
        # 未配置中转群时回退旧方式:转发给机器人私聊中转(2026-11-26)
        handoff_peer = C.HANDOFF_PEER if C.HANDOFF_PEER is not None else C.BOT_PEER
        async with C.inbound_lock:
            await C.user_client(
                ForwardMessagesRequest(
                    from_peer=sender.id,
                    id=[msg.id],
                    to_peer=handoff_peer,
                    random_id=[random.getrandbits(63)],
                    silent=True,
                )
            )
            bot_msg = await asyncio.wait_for(C.inbound_q.get(), timeout=30)
            try:
                sent = await C.bot_client.send_file(
                    C.GROUP_ID,
                    bot_msg.media,
                    caption=bot_msg.raw_text or None,
                    formatting_entities=bot_msg.entities or None,
                    reply_to=reply_to,
                )
            except Exception:
                sent = await C.bot_client.send_file(
                    C.GROUP_ID, bot_msg.media, caption=bot_msg.raw_text or None, reply_to=reply_to
                )
            try:
                await C.user_client.delete_messages(handoff_peer, [bot_msg.id])
            except Exception:
                pass
    if sent is not None and getattr(sent, "id", None):
        C.fwd_map[str(sent.id)] = msg.id
        _cap(C.fwd_map)
        # 记映射:对方私聊原消息 <-> 话题里的副本,编辑/删除同步靠它
        _remember_sync_pair(sent.id, sender.id, msg.id, "in")
        # 对方消息已进话题,按 mark_read_on_forward 开关决定是否标为已读
        # (默认关:不暴露已读状态;设 true 恢复旧行为,对方那边勾变双勾)
        if getattr(C, "mark_read_on_forward", False):
            await _mark_dm_read(sender.id, msg.id)
        C.save_json(C.STATE_PATH, C.state)
    C.dedup_log(f"转发私聊 user={sender.id} -> topic={topic_id} msg={msg.id}")
    C.log(f"已发话题 user={sender.id} topic={topic_id} msg={msg.id}")


# ---------- 话题回复 -> 对方(userbot 发) ----------

async def send_outbound(msg, user_id, topic_id):
    quote_dm = resolve_quote_dm(msg.reply_to_msg_id) if msg.reply_to_msg_id else None
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaWebPage):
        media = None
    sent_dm = None
    if media is None:
        text = msg.raw_text or ""
        if not text:
            return
        try:
            sent_dm = await C.user_client.send_message(
                user_id, text, formatting_entities=msg.entities or None, reply_to=quote_dm
            )
        except Exception:
            sent_dm = await C.user_client.send_message(user_id, text)
    else:
        # 媒体:userbot 直接从话题取原图重发给对方,不经机器人私聊中转(2026-11-26);
        # 取不到时回退旧中转(机器人转发给你的账号 -> userbot 重发 -> 删中转消息)
        async with C.outbound_lock:
            src = None
            try:
                src = await C.user_client.get_messages(C.GROUP_ID, ids=msg.id)
            except Exception:
                src = None
            if src is not None and getattr(src, "media", None):
                try:
                    sent_dm = await C.user_client.send_file(
                        user_id,
                        src.media,
                        caption=src.text or None,
                        formatting_entities=src.entities or None,
                        reply_to=quote_dm,
                    )
                except Exception:
                    sent_dm = await C.user_client.send_file(
                        user_id, src.media, caption=src.text or None
                    )
            else:
                await C.bot_client(
                    ForwardMessagesRequest(
                        from_peer=C.GROUP_ID,
                        id=[msg.id],
                        to_peer=C.ME_ID,
                        random_id=[random.getrandbits(63)],
                        silent=True,
                    )
                )
                my_msg = await asyncio.wait_for(C.outbound_q.get(), timeout=30)
                try:
                    sent_dm = await C.user_client.send_file(
                        user_id,
                        my_msg.media,
                        caption=my_msg.raw_text or None,
                        formatting_entities=my_msg.entities or None,
                        reply_to=quote_dm,
                    )
                except Exception:
                    sent_dm = await C.user_client.send_file(
                        user_id, my_msg.media, caption=my_msg.raw_text or None
                    )
                try:
                    await C.user_client.delete_messages(C.BOT_PEER, [my_msg.id])
                except Exception:
                    pass
    if sent_dm is not None and getattr(sent_dm, "id", None):
        C.sent_map[str(sent_dm.id)] = msg.id
        _cap(C.sent_map)
        # 记映射:话题里这条消息 <-> 对方私聊里的这条,编辑/删除同步靠它
        _remember_sync_pair(msg.id, user_id, sent_dm.id, "out")
        C.save_json(C.STATE_PATH, C.state)
    C.log(f"回复已发出 topic={topic_id} -> user={user_id}")


async def handle_dm_command(msg, text, from_topic_id):
    """/dm @用户名 [消息]:主动私聊陌生人(2026-11-29)。建话题+以本号发首条,回复自动进话题。"""
    async def note(t, tid=None):
        target = tid or from_topic_id
        if target and int(target) != 1:
            sent_note = await C.bot_client.send_message(C.GROUP_ID, t, reply_to=target)
        else:
            sent_note = await C.bot_client.send_message(C.GROUP_ID, t)

    rest = text[3:].strip()
    if not rest:
        await note("用法:/dm @用户名 你想说的话(只发 /dm @用户名 则先建话题)")
        return
    parts = rest.split(None, 1)
    target = parts[0]
    body = parts[1].strip() if len(parts) > 1 else ""
    try:
        if target.lstrip("@").isdigit():
            entity = await C.user_client.get_entity(int(target.lstrip("@")))
        else:
            entity = await C.user_client.get_entity(target)
    except Exception as e:
        await note(f"⚠️ 找不到这个人:{target}({e})")
        return
    if entity is None or getattr(entity, "bot", False):
        await note("⚠️ 对方是机器人或无法识别,没法私聊")
        return
    if entity.id == C.ME_ID:
        await note("⚠️ 不能给自己发")
        return
    if str(entity.id) in C.blocked:
        await note(f"⚠️ {display_name(entity)} 在拉黑名单里,先 /unblock {entity.id} 再发")
        return
    is_new_topic = str(entity.id) not in C.topics
    try:
        topic_id = await ensure_topic(entity)
    except Exception as e:
        await note(f"⚠️ 建话题失败:{e}")
        return
    if is_new_topic and is_contact_user(entity):
        await backfill_history(entity, topic_id)
    if not body:
        await note(f"✅ 已建好 {display_name(entity)} 的话题,去里面打字就能聊了")
        return
    try:
        sent = await C.user_client.send_message(entity.id, body)
    except Exception as e:
        await note(f"⚠️ 发送失败:{e}")
        return
    try:
        copy_msg = await C.bot_client.send_message(C.GROUP_ID, f"📤 我:{body}", reply_to=topic_id)
        if getattr(sent, "id", None):
            C.sent_map[str(sent.id)] = copy_msg.id
            _cap(C.sent_map)
            C.save_json(C.STATE_PATH, C.state)
    except Exception:
        pass
    C.log(f"主动私聊 user={entity.id} topic={topic_id} msg={getattr(sent, 'id', '?')}")
    await note(f"✅ 已发给 {display_name(entity)},去他的话题里继续聊")


async def backfill_history(entity, topic_id, limit=50, exclude_id=None):
    """联系人首次建话题时补历史:最近 limit 条私聊按时间顺序补进话题(双向,2026-11-29)。"""
    forwarded = set(C.fwd_map.values())
    msgs = []
    async for m in C.user_client.iter_messages(entity, limit=limit):
        if getattr(m, "action", None) is not None:
            continue
        if exclude_id is not None and m.id == exclude_id:
            continue
        if not m.out and m.id in forwarded:
            continue
        msgs.append(m)
    count = 0
    for m in reversed(msgs):
        try:
            if m.out:
                text = (m.text or "").strip()
                if not text:
                    text = "[媒体消息]"
                copy_msg = await C.bot_client.send_message(
                    C.GROUP_ID, f"📤 我:{text}", reply_to=topic_id
                )
                C.sent_map[str(m.id)] = copy_msg.id
                _cap(C.sent_map)
            else:
                await post_inbound(entity, m, topic_id)
            count += 1
            await asyncio.sleep(0.3)
        except Exception as e:
            C.log(f"补历史失败 user={entity.id} msg={m.id}: {e!r}")
    if count:
        C.save_json(C.STATE_PATH, C.state)
    C.log(f"联系人补历史 user={entity.id} topic={topic_id} 补发 {count} 条")
    return count

# ---------- siy 主动开话题私聊 ----------
# 用户在中继群任一话题里发 "siy 对方名字",按名字找到对方并开新话题,
# 触发条件严格锚定:整条消息去首尾空白后必须以 siy + 空白开头,
# siy 前面不能有任何字母/数字/符号,中间也不能少空格(如 siy张三 不触发)。
# 这样普通回复里偶然出现 "siy 名字" 也不会误触发,除非整条消息就是指令。
SIY_CMD_RE = re.compile(r"^siy\s+(.+)$", re.IGNORECASE | re.DOTALL)
# .id siy:回复某人消息发 ".id siy",或 ".id <目标> siy",查信息的同时开话题私聊。
# siy 必须在最后一位;只在群里生效。
ID_SIY_RE = re.compile(r"^\.id\s+(?:(\S+)\s+)?siy\s*$", re.IGNORECASE)

LINK_DELETE_DELAY = 5  # 回复 siy 后群里的话题链接消息停留秒数,到点自动删


def _name_matches(user, query):
    q = query.lower()
    parts = [getattr(user, "first_name", "") or "",
             getattr(user, "last_name", "") or "",
             getattr(user, "username", "") or ""]
    return any(q in (p or "").lower() for p in parts if p)


async def resolve_siy_target(query):
    """解析 siy 后面的名字,返回 (user, candidates)。
    user 不为 None 时是唯一匹配;candidates 是多候选时的列表。"""
    query = (query or "").strip()
    if not query:
        return None, []
    # 1) 纯数字 ID
    if query.isdigit():
        try:
            return await C.user_client.get_entity(int(query)), []
        except Exception:
            return None, []
    # 2) @用户名 / 裸用户名
    uname = query[1:] if query.startswith("@") else query
    if re.fullmatch(r"[A-Za-z0-9_]{5,32}", uname):
        try:
            return await C.user_client.get_entity(uname), []
        except Exception:
            pass
    # 3) 显示名:先搜本地会话(最近 500 个),再走 Telegram 全局搜索
    candidates = []
    seen = set()
    try:
        async for dlg in C.user_client.iter_dialogs(limit=500):
            if not getattr(dlg, "is_user", False):
                continue
            u = dlg.entity
            if u is None or getattr(u, "id", None) in seen:
                continue
            if _name_matches(u, query):
                seen.add(u.id)
                candidates.append(u)
    except Exception as e:
        C.log(f"siy 本地搜索失败: {e!r}")
    if not candidates:
        try:
            res = await C.user_client(SearchRequest(q=query, limit=10))
            for u in getattr(res, "users", []) or []:
                if getattr(u, "id", None) not in seen:
                    seen.add(u.id)
                    candidates.append(u)
        except Exception as e:
            C.log(f"siy 全局搜索失败: {e!r}")
    if len(candidates) == 1:
        return candidates[0], []
    return None, candidates


def _topic_link(tid):
    """话题直达链接,点开直接进该话题。"""
    group_num = str(abs(C.GROUP_ID))
    if group_num.startswith("100"):
        group_num = group_num[3:]
    return f"https://t.me/c/{group_num}/{tid}"


async def _auto_delete_link(chat_id, msg_id, delay=LINK_DELETE_DELAY):
    """话题链接消息到点自动删。点链接的动作检测不到,所以用定时删;
    2 秒内没点上就重新回复 siy,或直接用话题里确认消息中的链接。"""
    await asyncio.sleep(delay)
    try:
        await C.user_client.delete_messages(chat_id, msg_id)
    except Exception as e:
        C.log(f"自动删除话题链接失败: {e!r}")


async def _topic_note(text, topic_id):
    """往话题里发一条提示(机器人身份);General 话题(topic 1)不带 reply_to。"""
    if topic_id and int(topic_id) != 1:
        sent = await C.bot_client.send_message(C.GROUP_ID, text, reply_to=int(topic_id))
    else:
        sent = await C.bot_client.send_message(C.GROUP_ID, text)
    remember_relayed(int(topic_id) if topic_id else 0, sent.id)
    return sent


async def handle_siy_command(topic_id, query):
    """处理 siy 名字:解析对方,开新话题,回确认(带话题直达链接)。
    query 已由调用方从消息里切出来(去空白);为空时显示用法。
    然后直接在新话题里打字就能私聊发给对方。开话题本身不给对方发任何消息,
    对方只在用户在新话题里打字后才收到私聊。
    名字支持:纯数字 ID、@用户名、裸用户名、显示名(搜本地会话+全局搜索)。"""
    query = (query or "").strip()

    async def note(msg):
        await _topic_note(msg, topic_id)

    if not query:
        await note("用法: siy 对方名字 (用户名、ID 或显示名)\n"
                   "例: siy someone 或 siy 123456")
        return
    user, candidates = await resolve_siy_target(query)
    if user is not None:
        if str(user.id) in C.blocked:
            await note(f"⚠️ {display_name(user)}(ID {user.id}) 在拉黑名单里,"
                       "先 /unblock 再开话题")
            return
        try:
            tid = await ensure_topic(user)
        except Exception as e:
            await note(f"⚠️ 开话题失败: {e}")
            return
        uname = f"@{user.username}" if getattr(user, "username", None) else "(无用户名)"
        link = _topic_link(tid)
        await note(
            f"✅ 已开新话题: {display_name(user)} {uname} (ID {user.id})\n"
            f"点这里进入: {link}\n"
            "直接在那个话题里打字,就会私聊发给对方"
        )
        C.log(f"siy 开话题 user={user.id} topic={tid} query={query!r}")
        return
    if candidates:
        lines = [f"找到 {len(candidates)} 个匹配,请用 @用户名或 ID 重新指定:"]
        for u in candidates[:10]:
            uname = f"@{u.username}" if getattr(u, "username", None) else "(无用户名)"
            lines.append(f"• {display_name(u)} {uname} ID {u.id}")
        lines.append("例: siy someone 或 siy 123456")
        await note("\n".join(lines))
        return
    await note(f"找不到 “{query}”,请确认对方的 @用户名、ID 或显示名是否正确")


async def handle_reply_siy(event):
    """回复 siy:在任何群里回复别人消息,只发 siy,就给被回复的人开/续话题私聊。
    有旧话题就在旧话题继续,没有就新建。成功后把群里那条 siy 原地改成话题链接,
    LINK_DELETE_DELAY 秒后自动删(点链接的动作检测不到,用定时删;中继群是公开群,
    链接留久了别人也能点进来)。确认(带话题直达链接)发进对方话题。自动跳转做不到
    (Telegram 没有让机器人/另一会话替你切界面的接口),确认里的链接点一下
    就进话题。
    返回 True 表示这条就是回复 siy 触发(不论后半段成败,调用方不再继续走
    正常流程);返回 False 表示不是有效的回复触发(调用方按原流程处理)。"""
    rt = event.message.reply_to
    # 必须是回复某条具体消息:话题里的普通消息只有 reply_to_top_id,
    # 没有 reply_to_msg_id,不能算回复。
    if rt is None or getattr(rt, "reply_to_msg_id", None) is None:
        return False
    try:
        replied = await event.get_reply_message()
    except Exception:
        return False
    if replied is None:
        return False
    # 话题创建服务消息不能作为回复对象
    if isinstance(getattr(replied, "action", None), MessageActionTopicCreate):
        return False
    try:
        sender = await replied.get_sender()
    except Exception:
        return False
    if sender is None or not isinstance(sender, User):
        return False  # 频道/群组本身、匿名管理员等不能私聊
    if getattr(sender, "bot", False) or sender.id == C.ME_ID:
        return False  # 机器人和自己不触发
    try:
        existed = str(sender.id) in C.topics
        tid = await ensure_topic(sender)
        uname = f"@{sender.username}" if getattr(sender, "username", None) else "(无用户名)"
        verb = "已在旧话题继续" if existed else "已开新话题"
        sent = await C.bot_client.send_message(
            C.GROUP_ID,
            f"✅ {verb}: {display_name(sender)} {uname} (ID {sender.id})\n"
            f"点这里进入: {_topic_link(tid)}\n"
            "直接在那个话题里打字,就会私聊发给对方",
            reply_to=tid,
        )
        remember_relayed(tid, sent.id)
        # 把群里那条 siy 原地改成话题链接,LINK_DELETE_DELAY 秒后自动删,
        # 减少别人点进来的窗口。
        link_text = (
            f"✅ {'旧话题' if existed else '已开话题'}: {display_name(sender)}\n"
            f"点这里进入: {_topic_link(tid)}"
        )
        try:
            await event.message.edit(link_text)
        except Exception as e:
            C.log(f"编辑 siy 触发消息失败,改删: {e!r}")
            try:
                await event.message.delete()
            except Exception:
                pass
        else:
            asyncio.create_task(
                _auto_delete_link(event.chat_id, event.message.id)
            )
        C.log(f"回复 siy 开话题 user={sender.id} topic={tid} chat={event.chat_id}")
    except Exception as e:
        # 开话题失败时触发消息留着(看得见没生效),只记日志
        C.log(f"回复 siy 处理失败 user={sender.id}: {e!r}")
    return True


# .id 简介的注册时间插值点:与 .id 插件同一组数字、同一公式,两边算出来的
# 注册年月必须一致(插件里 8994995123 算出来是 2026年9月)。
_ID_REG_POINTS = [
    (0, 1376438400),
    (5e7, 14e8),
    (15e7, 1451606400),
    (35e7, 1483228800),
    (5e8, 1514764800),
    (9e8, 1559347200),
    (11e8, 1585699200),
    (145e7, 1609459200),
    (215e7, 1640995200),
    (51e8, 1654041600),
    (56e8, 1672531200),
    (68e8, 1704067200),
    (78e8, 1735689600),
    (85e8, 1767225600),
]


def _id_registration(uid):
    """注册时间(基于 ID 估算)。找不到对应区间时和插件一样用首尾两点插值。"""
    if uid < 0:
        return "频道/群组"
    lower = _ID_REG_POINTS[0]
    upper = _ID_REG_POINTS[-1]
    for i in range(len(_ID_REG_POINTS) - 1):
        if _ID_REG_POINTS[i][0] <= uid <= _ID_REG_POINTS[i + 1][0]:
            lower, upper = _ID_REG_POINTS[i], _ID_REG_POINTS[i + 1]
            break
    try:
        ts = lower[1] + (uid - lower[0]) * (upper[1] - lower[1]) / (upper[0] - lower[0])
        d = datetime.fromtimestamp(ts)
        return f"{d.year}年{d.month}月"
    except Exception:
        return "未知"


async def fetch_id_info(user, chat_id):
    """查一个用户的 .id 简介(与 .id 插件同一格式,不含跳转链接),返回 HTML 文本。
    user 是已解析的 User 实体;chat_id 是触发所在的群,用于取入群时间。
    查不到返回 None(调用方只开话题、不发简介)。"""
    uid = user.id
    try:
        user = await C.user_client.get_entity(uid)
        full = await C.user_client(GetFullUserRequest(user))
    except Exception as e:
        C.log(f".id siy 查用户信息失败 user={uid}: {e!r}")
        return None
    full_user = getattr(full, "full_user", None)
    bio = getattr(full_user, "about", None) or "无简介"
    if len(bio) > 200:
        bio = bio[:200] + "..."
    common = getattr(full_user, "common_chats_count", 0) or 0
    dc = "未知"
    try:
        fu = (getattr(full, "users", None) or [None])[0]
        photo = getattr(fu, "photo", None)
        if photo is None or photo.__class__.__name__ == "UserProfilePhotoEmpty":
            dc = "无头像"
        elif hasattr(photo, "dc_id"):
            dc = f"DC{photo.dc_id}"
    except Exception:
        pass
    joined = None
    try:
        chat = await C.user_client.get_entity(chat_id)
        part = await C.user_client(GetParticipantRequest(chat, user))
        date = getattr(getattr(part, "participant", None), "date", None)
        if date:
            if getattr(date, "tzinfo", None) is None:
                date = date.replace(tzinfo=timezone.utc)
            joined = date.astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        pass
    first = getattr(user, "first_name", None) or ""
    last = getattr(user, "last_name", None) or ""
    username = getattr(user, "username", None)
    name = (first + (" " + last if last else "")).strip() \
        or (("@" + username) if username else f"用户 {uid}")
    status = [s for s in [
        getattr(user, "bot", False) and "🤖 机器人",
        getattr(user, "verified", False) and "✅ 已验证",
        getattr(user, "premium", False) and "⭐ Premium",
        getattr(user, "scam", False) and "⚠️ 诈骗",
        getattr(user, "fake", False) and "❌ 虚假",
    ] if s]
    esc = html.escape
    lines = [
        f"👤 <b>{esc(name)}</b>",
        "",
        "<b>基本信息：</b>",
        f"• 用户名：<code>{esc('@' + username if username else '无用户名')}</code>",
        f"• 用户ID：<code>{uid}</code>",
        f"• 注册时间（基于ID估算）：<code>{esc(_id_registration(uid))}</code>",
    ]
    if joined:
        lines.append(f"• 入群时间：<code>{esc(joined)}</code>")
    lines.append(f"• DC：<code>{esc(dc)}</code>")
    lines.append(f"• 共同群：<code>{common}</code> 个")
    if status:
        lines.append(f"• 状态：{' '.join(status)}")
    lines.append("")
    lines.append("<b>简介：</b>")
    lines.append(f"<code>{esc(bio)}</code>")
    return "\n".join(lines)


async def _id_siy_flash(chat_id, text, delay=5):
    """.id siy 失败时群里的一条短提示,到点自动删(群里不留痕迹)。"""
    try:
        m = await C.user_client.send_message(chat_id, text)
    except Exception as e:
        C.log(f".id siy 失败提示发送失败: {e!r}")
        return
    asyncio.create_task(_auto_delete_link(chat_id, m.id, delay=delay))


async def handle_id_siy(event):
    """`.id siy`:在任何群里回复别人消息发 `.id siy`,或 `.id <目标> siy`。
    群里什么都不留:触发消息一收到就删(它是回复对方的,留着会给对方发
    @ 提醒;秒删后提醒也被撤回)。简介直接发进和对方的话题里,只给自己看,
    不在群里显示。群里只留一条话题链接,2 秒后自动删,点它进话题。
    确认(带话题直达链接)也发进对方话题。MiBot 的 .id 插件带 siy 时
    什么都不做,整条流程都在这里。
    返回 True 表示这条就是 .id siy 触发(不论后半段成败,调用方不再继续
    走正常流程);返回 False 表示不是有效的触发(调用方按原流程处理)。"""
    text = (event.message.text or "").strip()
    m = ID_SIY_RE.match(text)
    if not m:
        return False
    target_arg = m.group(1)
    # 先删触发消息:它是回复对方的,留着就会给对方发 @ 提醒;秒删后对方的
    # 提醒也会被撤回,群里不留痕迹。MiBot 的 .id 插件带 siy 时不碰这条消息,
    # 所以删了不影响查询。
    try:
        await event.message.delete()
    except Exception as e:
        C.log(f".id siy 删除触发消息失败: {e!r}")
    user = None
    if target_arg:
        user, _cands = await resolve_siy_target(target_arg)
        if user is None:
            await _id_siy_flash(event.chat_id, f"❌ 找不到 “{target_arg}”,请确认 @用户名、ID 或显示名是否正确")
            return True
    else:
        rt = event.message.reply_to
        # 必须是回复某条具体消息:话题里的普通消息只有 reply_to_top_id,
        # 没有 reply_to_msg_id,不能算回复。
        if rt is None or getattr(rt, "reply_to_msg_id", None) is None:
            await _id_siy_flash(event.chat_id, "❌ .id siy 要回复某条消息,或写成 .id <ID> siy")
            return True
        try:
            replied = await event.get_reply_message()
        except Exception:
            replied = None
        if replied is None:
            await _id_siy_flash(event.chat_id, "❌ 取不到被回复的那条消息")
            return True
        # 话题创建服务消息不能作为回复对象
        if isinstance(getattr(replied, "action", None), MessageActionTopicCreate):
            return True
        try:
            sender = await replied.get_sender()
        except Exception:
            sender = None
        if sender is None or not isinstance(sender, User):
            await _id_siy_flash(event.chat_id, "❌ 被回复的不是用户,没法私聊")
            return True
        if getattr(sender, "bot", False) or sender.id == C.ME_ID:
            await _id_siy_flash(event.chat_id, "❌ 机器人和自己没法开话题私聊")
            return True
        user = sender
    if user is None:
        return True
    if str(user.id) in C.blocked:
        C.log(f".id siy 目标在拉黑名单,跳过 user={user.id}")
        await _id_siy_flash(event.chat_id, "⚠️ 该用户在拉黑名单里,先 /unblock 再开话题")
        return True
    try:
        existed = str(user.id) in C.topics
        tid = await ensure_topic(user)
        uname = f"@{user.username}" if getattr(user, "username", None) else "(无用户名)"
        verb = "已在旧话题继续" if existed else "已开新话题"
        # 简介直接发进话题(只给自己看),不在群里显示;记下来,别让它被当成
        # 用户的回复再转发给对方。
        info = await fetch_id_info(user, event.chat_id)
        if info:
            try:
                im = await C.bot_client.send_message(
                    C.GROUP_ID, info, reply_to=tid, parse_mode="html"
                )
                remember_relayed(tid, im.id)
            except Exception as e:
                C.log(f".id siy 简介发进话题失败 user={user.id}: {e!r}")
        sent = await C.bot_client.send_message(
            C.GROUP_ID,
            f"✅ {verb}: {display_name(user)} {uname} (ID {user.id})\n"
            f"点这里进入: {_topic_link(tid)}\n"
            "直接在那个话题里打字,就会私聊发给对方",
            reply_to=tid,
        )
        remember_relayed(tid, sent.id)
        # 群里只留一条话题链接(不回复已删的触发消息),2 秒后自动删,点它进话题。
        link_text = (
            f"✅ {'旧话题' if existed else '已开话题'}: {display_name(user)}\n"
            f"点这里进入: {_topic_link(tid)}"
        )
        try:
            link_msg = await C.user_client.send_message(event.chat_id, link_text)
        except Exception as e:
            C.log(f".id siy 发送话题链接失败: {e!r}")
        else:
            asyncio.create_task(
                _auto_delete_link(event.chat_id, link_msg.id, delay=2)
            )
        C.log(f".id siy 开话题 user={user.id} topic={tid} chat={event.chat_id}")
    except Exception as e:
        C.log(f".id siy 处理失败 user={user.id}: {e!r}")
        await _id_siy_flash(event.chat_id, "❌ 开话题失败,稍后重试")
    return True

# ---------- 共享广告黑名单:举报 + 订阅 ----------
# 举报格式固定,订阅方只认带 "ID: <数字>" 行的消息,
# 别的闲聊不会被误认成举报。订阅方只加新 ID、不自动删(删改走本地 /unblock)。
REPORT_HEADER = "🚫 广告举报"
REPORT_ID_RE = re.compile(r"^ID:\s*(\d+)\s*$", re.MULTILINE)


async def post_shared_report(user_id, name, username=None, reasons=None, sample=None):
    """把一次举报发到共享黑名单频道。未配置频道时返回 False(只本地拉黑)。
    成功返回 True。直接传 ID/名字,不依赖 get_entity 解析(刚重启后实体
    缓存是空的,查不到也会照常发)。"""
    if not C.shared_channel:
        return False
    uname = f"@{username}" if username else "(无用户名)"
    lines = [
        REPORT_HEADER,
        f"👤 {name} {uname}",
        f"ID: {user_id}",
    ]
    if reasons:
        lines.append(f"原因: {'; '.join(reasons)}")
    if sample:
        lines.append(f"证据: {sample}")
    lines.append(f"举报时间: {time.strftime('%Y-%m-%d %H:%M')}")
    try:
        await C.user_client.send_message(C.shared_channel, "\n".join(lines))
        return True
    except Exception as e:
        C.log(f"举报发到共享频道失败: {e!r}")
        return False


async def sync_shared_blocklist():
    """从共享黑名单频道同步举报:读最近 200 条,把里面带 "ID: <数字>" 行的新 ID 拉黑
    (标 shared)。频道是专用广告记录频道,所以任何带 ID 行的消息都算举报,不限
    于固定格式——用户以前手记的 ID 也能同步进来。负数 ID(群/频道)不会被匹配。
    未配置频道或读不到时跳过,不影响正常中继。返回新增数量。"""
    if not C.shared_channel:
        return 0
    try:
        channel = await C.user_client.get_entity(C.shared_channel)
    except Exception as e:
        C.log(f"共享黑名单频道解析失败 {C.shared_channel!r}: {e!r}")
        return 0
    added = 0
    try:
        async for msg in C.user_client.iter_messages(channel, limit=200):
            text = getattr(msg, "text", None) or ""
            m = REPORT_ID_RE.search(text)
            if not m:
                continue
            uid = m.group(1)
            if uid in C.blocked:
                continue
            name = uid
            for line in text.split("\n"):
                if line.startswith("👤 "):
                    name = line[2:].strip()
                    if " @" in name:
                        name = name.split(" @")[0]
                    break
            C.blocked[uid] = {"name": name, "at": time.strftime("%Y-%m-%d %H:%M"),
                              "shared": True}
            added += 1
        if added:
            C.save_json(C.STATE_PATH, C.state)
            C.log(f"共享黑名单同步:新增拉黑 {added} 个")
    except Exception as e:
        C.log(f"共享黑名单同步失败: {e!r}")
    return added


async def shared_blocklist_loop():
    """启动时先同步一次,之后每 6 小时同步一次共享黑名单。
    热重载时旧任务被取消、新任务重建,循环继续。"""
    while True:
        try:
            await sync_shared_blocklist()
        except Exception as e:
            C.log(f"共享黑名单同步异常: {e!r}")
        await asyncio.sleep(6 * 3600)


# ---------- 话题命令 ----------
async def execute_command(cmd, arg, user_id, topic_id):
    """在话题里执行的服务命令:/report(/block 是其隐藏别名) /unblock [/unblock <ID>] /blocklist
    /unverify /lblock [/本地屏蔽] /lunblock [/取消屏蔽]
    (命令本身不会发给对方)。/blocklist 和 /unblock <ID> 在任意话题都能用。"""

    async def note(text):
        sent = await C.bot_client.send_message(C.GROUP_ID, text, reply_to=topic_id)
        remember_relayed(topic_id, sent.id)

    if cmd == "/blocklist":
        if not C.blocked:
            await note("🚫 拉黑名单是空的")
        else:
            lines = ["🚫 拉黑名单:"]
            for uid, info in C.blocked.items():
                shared = " (共享)" if info.get("shared") else ""
                local = " (本地)" if info.get("local") else ""
                lines.append(f"• {info.get('name', '?')}(ID {uid}) {info.get('at', '')}{shared}{local}")
            lines.append("解除:全拉黑用 /unblock,本地屏蔽用 /lunblock(都在对方话题里发)")
            await note("\n".join(lines))
        return
    if cmd == "/unblock" and arg and str(arg).isdigit():
        arg = str(arg)
        if arg in C.blocked:
            info = C.blocked.pop(arg)
            C.save_json(C.STATE_PATH, C.state)
            await unblock_user(int(arg))
            await note(f"✅ 已解除拉黑 {info.get('name', '')}(ID {arg}),对方已移出 Telegram 黑名单,私聊会重新转发进来")
            C.log(f"解除拉黑 user={arg}")
        else:
            await note(f"ℹ️ ID {arg} 不在拉黑名单里")
        return
    if not user_id:
        await note("⚠️ 请在某个陌生人的话题里发这个命令")
        return
    key = str(user_id)
    if cmd in ("/block", "/report"):
        # /block 是 /report 的隐藏别名(2026-12-05 简化):行为与举报完全一致,
        # 拉黑 + 删话题 + 发共享黑名单频道。
        await _do_block(user_id, report=True)
    elif cmd == "/unblock":
        if key in C.blocked:
            info = C.blocked.pop(key)
            C.save_json(C.STATE_PATH, C.state)
            await unblock_user(user_id)
            await note(f"✅ 已解除拉黑 {info.get('name', '')}(ID {user_id}),对方已移出 Telegram 黑名单,私聊会重新转发进来")
            C.log(f"解除拉黑 user={user_id}")
        else:
            await note("ℹ️ 这个人不在拉黑名单里")

    elif cmd == "/unverify":
        # 手动取消验证(2026-12-09):从 verified/initiated 移除,删话题映射并真删话题。
        # 三个都要清,否则任一命中都会跳过验证。下次对方私聊会重新触发验证。
        was_verified = key in C.verified
        C.verified.pop(key, None)
        C.initiated.pop(key, None)
        tid, del_err = await _block_cleanup(user_id)
        C.save_json(C.STATE_PATH, C.state)
        if tid is None and not was_verified:
            await note("ℹ️ 这个人本来就没验证过，也没有话题")
        else:
            topic_note = _topic_del_note(tid, del_err)
            topic_part = f"，{topic_note}" if topic_note else ""
            await C.bot_client.send_message(
                C.GROUP_ID,
                f"✅ 已取消验证 (ID {user_id}){topic_part}\n"
                "对方下次私聊会重新触发验证。",
            )
        C.log(f"手动取消验证 user={user_id} was_verified={was_verified} topic={tid} del_err={del_err}")
    elif cmd in ("/lblock", "/本地屏蔽"):
        # 本地屏蔽(2026-12-09):只加本地 blocked 名单+删话题,不调 Telegram 官方拉黑,
        # 不发共享黑名单频道。对方仍能发私聊,但中继直接丢弃,不再转发进话题。
        # 与 /block 的区别:/block 还会调 Telegram 官方拉黑(对方发不出消息)并可发共享频道。
        name = key
        entity = None
        try:
            entity = await C.user_client.get_entity(user_id)
            if entity is not None:
                name = display_name(entity)
        except Exception:
            pass
        if name == key:
            name = (C.blocked.get(key) or {}).get("name") or key
        C.blocked[key] = {"name": name, "at": time.strftime("%Y-%m-%d %H:%M"), "local": True}
        C.quarantined.pop(key, None)
        C.save_json(C.STATE_PATH, C.state)
        tid, del_err = await _block_cleanup(user_id)
        # 屏蔽时顺手归档一次(2026-12-11):不然私聊还留在主列表
        if entity is not None:
            await maybe_archive(entity, verbose=False)
        topic_note = _topic_del_note(tid, del_err)
        topic_part = f"，{topic_note}" if topic_note else ""
        await C.bot_client.send_message(
            C.GROUP_ID,
            f"🚫 已本地屏蔽 {name}(ID {user_id}){topic_part}\n"
            "对方仍能发私聊，但中继会直接丢弃，不再转发。\n"
            "取消:在任意话题发 /lunblock\n"
            "（与 /block 的区别：/block 还会调 Telegram 官方拉黑，对方发不出消息）",
        )
        C.log(f"本地屏蔽 user={user_id} topic={tid}")
    elif cmd in ("/lunblock", "/取消屏蔽"):
        # 取消本地屏蔽:只从本地 blocked 名单移除,不调 Telegram 官方解除拉黑。
        # 若对方是 /block 全拉黑的,须用 /unblock 才能连 Telegram 官方一起解除。
        info = C.blocked.get(key)
        if info is None:
            await note("ℹ️ 这个人不在屏蔽名单里")
        elif not info.get("local"):
            await note("ℹ️ 这个人是 /block 全拉黑的（Telegram 官方也拉黑了），请用 /unblock 解除")
        else:
            C.blocked.pop(key)
            C.save_json(C.STATE_PATH, C.state)
            await note(f"✅ 已取消本地屏蔽 {info.get('name', '')}(ID {user_id}),对方的私聊会重新转发进来")
            C.log(f"取消本地屏蔽 user={user_id}")


async def quarantine_command(topic_id, target_id, cmd):
    """在隔离复查话题里对某个被隔离的人执行命令:/report <id> /unblock <id> /release <id>
    (/block 是 /report 的隐藏别名,行为与举报完全一致)"""

    async def note(msg):
        sent = await C.bot_client.send_message(C.GROUP_ID, msg, reply_to=topic_id)
        remember_relayed(topic_id, sent.id)

    if cmd == "/block":
        # /block 是 /report 的隐藏别名(2026-12-05 简化),下面走举报分支。
        cmd = "/report"
    key = str(target_id)
    if cmd == "/unblock":
        if key in C.blocked:
            info = C.blocked.pop(key)
            C.save_json(C.STATE_PATH, C.state)
            await note(f"✅ 已解除拉黑 {info.get('name', '')}(ID {target_id})")
            C.log(f"隔离话题解除拉黑 user={target_id}")
        else:
            await note("ℹ️ 这个人不在拉黑名单里")
    elif cmd == "/release":
        if key not in C.quarantined:
            await note("ℹ️ 这个人不在隔离名单里")
            return
        info = C.quarantined.pop(key)
        C.save_json(C.STATE_PATH, C.state)
        try:
            entity = await C.user_client.get_entity(target_id)
        except Exception:
            entity = None
        if entity is None:
            await note(f"⚠️ 找不到用户 {target_id},放行失败")
            C.quarantined[key] = info
            C.save_json(C.STATE_PATH, C.state)
            return
        try:
            tid = await ensure_topic(entity)
        except Exception as e:
            await note(f"⚠️ 建正常话题失败:{e}")
            C.quarantined[key] = info
            C.save_json(C.STATE_PATH, C.state)
            return
        await note(
            f"✅ 已放行 {info.get('name', '')}(ID {target_id}),"
            f"已建正常话题,之后的消息正常中继"
        )
        C.log(f"隔离放行 user={target_id} topic={tid}")
    elif cmd == "/report":
        # 举报:确认是广告,本地拉黑 + 发到共享黑名单频道(别的部署订阅后自动拉黑)。
        # 不在隔离名单里的人也能举报(比如在群里看到的广告号,直接报 ID)。
        # get_entity 可能查不到(重启后实体缓存是空的),查不到也照常发共享。
        name = key
        username = None
        try:
            entity = await C.user_client.get_entity(target_id)
            if entity is not None:
                name = display_name(entity)
                username = getattr(entity, "username", None)
        except Exception:
            entity = None
        if name == key:
            name = (C.blocked.get(key) or {}).get("name") or key
        C.blocked[key] = {"name": name, "at": time.strftime("%Y-%m-%d %H:%M")}
        info = C.quarantined.pop(key, None)
        C.save_json(C.STATE_PATH, C.state)
        await block_user(target_id)
        await _block_cleanup(target_id)
        shared = await post_shared_report(
            target_id, name, username,
            reasons=(info or {}).get("reasons"),
            sample=(info or {}).get("sample"),
        )
        if shared:
            await note(f"🚫 已举报并拉黑 {name}(ID {target_id})\n"
                       "已发到共享黑名单频道,别的部署也会自动拉黑这个号")
        elif not C.shared_channel:
            await note(f"🚫 已拉黑 {name}(ID {target_id})\n"
                       "共享黑名单频道未配置,这次只拦了自己这边;"
                       "配好频道后举报会自动共享")
        else:
            await note(f"🚫 已拉黑 {name}(ID {target_id})\n"
                       "共享频道发送失败,这次只拦了自己这边;"
                       "请稍后重发一次 /report")
        C.log(f"隔离话题举报 user={target_id} shared={shared}")


# ---------- 事件处理 ----------
# ---------- 陌生人人机验证(2026-12-08) ----------
# 新陌生人第一次私聊,先不建话题、不转发,号端发一条带按钮的验证消息。
# 点按钮通过后才建话题、把暂存的消息转发进话题,之后该人免验证。
# 已有话题 / 联系人 / 已验证 / 本号主动私聊过的人不验证。
# verify_timeout(默认 600 秒)内不验证:有共同群只丢消息;无共同群直接私聊的
# 立即拉黑+举报(2026-12-23)。验证消息发送失败会重试,无共同群时扣住不转发。
# 待验证存在 C.pending_verify(内存,重启/热重载不丢,因为挂在 ctx 上)。

def _verify_needed(sender, key):
    """是否需要对这个人做人机验证(仅验证分支调用,模式已在 on_user_incoming 里分过)。"""
    if is_contact_user(sender):
        return False
    if key in C.topics:
        return False
    if key in C.verified:
        return False
    if key in C.initiated:
        return False
    return True


def _verify_timeout_mins():
    try:
        return max(1, int(getattr(C, "verify_timeout", 600) or 600) // 60)
    except Exception:
        return 10


def _verify_keyword():
    """验证关键词:relay.json 的 verify_keyword(任意文字/字母/数字,可空)。
    空时只认贴纸,不认文字。relay3.py 在启动时从配置读进 ctx。"""
    return str(getattr(C, "verify_keyword", "") or "").strip()


async def _common_chats_count(sender):
    """查与对方的共同群数量。查不到返回 None(不按无共同群处理,避免误拉黑)。"""
    try:
        full = await C.user_client(GetFullUserRequest(sender))
        return int(getattr(full.full_user, "common_chats_count", 0) or 0)
    except Exception as e:
        C.log(f"查共同群失败 user={sender.id}: {e!r}")
        return None


def _verify_text(no_common):
    mins = _verify_timeout_mins()
    kw = _verify_keyword()
    if kw:
        verify_line = f"请发任意一张表情包，或回复 {kw} 完成验证。"
    else:
        verify_line = "请发任意一张表情包完成验证。"
    if no_common:
        consequence = f"{mins} 分钟内不验证，将被拉黑并举报。"
    else:
        consequence = f"{mins} 分钟内不验证，这条消息会被直接丢掉。"
    return (
        "你好，我是私聊助手。\n"
        "陌生人私聊需要先验证你是真人。\n"
        f"{verify_line}\n"
        f"{consequence}"
    )


async def _send_verify_prompt(sender_id, pending):
    """确保验证消息真的发到对方:最多重试 3 次。成功记 verify_msg_id 返回 True。"""
    for attempt in range(3):
        try:
            sent = await C.user_client.send_message(
                sender_id, _verify_text(bool(pending.get("no_common"))))
            pending["verify_msg_id"] = sent.id
            return True
        except Exception as e:
            C.log(f"验证消息发送失败 user={sender_id} 第{attempt + 1}次: {e!r}")
            if attempt < 2:
                await asyncio.sleep(2 * (attempt + 1))
    return False


async def start_verification(sender, msg, no_common=False):
    """开始验证:暂存消息,发验证提示(只发一次),归档私聊不让主人看到原消息。
    返回 True 表示已接管(调用方直接 return);False 表示验证消息发不出去,调用方按正常流程转发,不丢消息。"""
    key = str(sender.id)
    pending = C.pending_verify.get(key)
    if pending is None:
        pending = {"msgs": [], "at": time.time(), "verify_msg_id": None,
                   "no_common": bool(no_common)}
        C.pending_verify[key] = pending
        if not await _send_verify_prompt(sender.id, pending):
            if not no_common:
                del C.pending_verify[key]
                return False
            # 无共同群:验证消息没发出去也不能放行转发,先扣住消息,
            # 后续每条消息和每分钟清理都会重试发送,超时仍拉黑举报。
            C.log(f"无共同群陌生人验证消息未送达,暂扣消息待重试 user={sender.id}")
        C.log(f"陌生人验证开始 user={sender.id} no_common={bool(no_common)}")
    elif pending.get("verify_msg_id") is None:
        # 每一轮/每条消息都确保验证信息已发给对方。
        await _send_verify_prompt(sender.id, pending)
    pending["msgs"].append(msg)
    try:
        await maybe_archive(sender, verbose=False)
    except Exception:
        pass
    return True


async def _handle_verify_callback(event, uid):
    """验证通过(按钮/贴纸/关键词 共用):标记已验证,建话题,把暂存的消息按顺序转发进去。
    event 为 None 时是文字/贴纸验证,不回 callback answer。"""
    key = str(uid)
    pending = C.pending_verify.get(key)
    # 标记已验证(即使 pending 已过期/丢失,点了按钮也算人,下次消息直接过)。
    C.verified[key] = {"at": time.time()}
    C.save_json(C.STATE_PATH, C.state)
    if event is not None:
        try:
            await event.answer("✅ 验证通过")
        except Exception:
            pass
    if pending is None:
        return
    # 去掉按钮,改成通过提示。
    try:
        await C.user_client.edit_message(
            uid, pending.get("verify_msg_id"),
            text="✅ 验证通过，你的消息已转发。",
            buttons=None,
        )
    except Exception:
        pass
    del C.pending_verify[key]
    # 建话题,把暂存的消息按顺序转发进去。
    try:
        sender = await C.user_client.get_entity(uid)
    except Exception:
        sender = None
    if sender is None:
        return
    try:
        topic_id = await ensure_topic(sender)
        await maybe_rename_topic(sender, topic_id)
        for m in pending.get("msgs", []):
            try:
                await post_inbound(sender, m, topic_id)
            except Exception as e:
                C.log(f"验证通过后转发暂存消息失败 user={uid}: {e!r}")
        await maybe_archive(sender, verbose=False)
        C.log(f"陌生人验证通过 user={uid} topic={topic_id} 转发 {len(pending.get('msgs', []))} 条")
    except Exception as e:
        C.log(f"验证通过后建话题失败 user={uid}: {e!r}")


async def on_user_callback(event):
    """号端收到的按钮回调:只处理陌生人人机验证按钮(v:<user_id>)。
    按钮是号端发给陌生人的,点按钮的是陌生人本人,不是主人。
    注意:号端发的内联按钮在官版 Telegram 也不渲染(2026-12-09),按钮基本点不了,
    验证主要靠发贴纸或回关键词(见 on_user_incoming 的 pending_verify 分支)。"""
    try:
        data = (event.data or b"").decode()
    except Exception:
        return
    if not data.startswith("v:"):
        return
    parts = data.split(":")
    if len(parts) != 2 or not parts[1].isdigit():
        return
    uid = int(parts[1])
    if event.sender_id != uid:
        try:
            await event.answer("这不是你的验证")
        except Exception:
            pass
        return
    await _handle_verify_callback(event, uid)


async def _verify_sweeper():
    """定期清理过期未验证的暂存(默认 10 分钟),消息直接丢掉,不转发给主人。"""
    while True:
        await asyncio.sleep(60)
        try:
            timeout = int(getattr(C, "verify_timeout", 600) or 600)
            now = time.time()
            # 验证消息还没送达的,每分钟重试一次,确保对方收到验证信息。
            for k, v in list(C.pending_verify.items()):
                if v.get("verify_msg_id") is None and now - float(v.get("at", 0)) <= timeout:
                    await _send_verify_prompt(int(k), v)
            expired = [
                k for k, v in list(C.pending_verify.items())
                if now - float(v.get("at", 0)) > timeout
            ]
            for key in expired:
                pending = C.pending_verify.pop(key, None)
                if pending is None:
                    continue
                mins = _verify_timeout_mins()
                if pending.get("no_common"):
                    # 无共同群直接私聊且超时未验证:立即拉黑 + 举报。
                    try:
                        await C.user_client.edit_message(
                            int(key), pending.get("verify_msg_id"),
                            text=f"⏰ {mins} 分钟内未完成验证，已拉黑并举报。",
                            buttons=None,
                        )
                    except Exception:
                        pass
                    sample = ""
                    for m in pending.get("msgs", []):
                        sample = (getattr(m, "text", "") or "").strip()
                        if sample:
                            break
                    await _do_block(
                        int(key), report=True,
                        report_reasons=["无共同群直接私聊", f"{mins} 分钟内未通过人机验证"],
                        report_sample=sample[:200] or None,
                    )
                    try:
                        entity = await C.user_client.get_entity(int(key))
                        mark_archive_dirty(int(key))
                        await maybe_archive(entity, verbose=False)
                    except Exception:
                        pass
                    C.log(f"无共同群未验证已拉黑举报 user={key} 丢掉 {len(pending.get('msgs', []))} 条")
                    continue
                try:
                    await C.user_client.edit_message(
                        int(key), pending.get("verify_msg_id"),
                        text=f"⏰ 验证已过期（{mins} 分钟内未验证），如需联系请重新发送消息。",
                        buttons=None,
                    )
                except Exception:
                    pass
                C.log(f"陌生人验证过期丢弃 user={key} 丢掉 {len(pending.get('msgs', []))} 条")
        except Exception as e:
            C.log(f"验证过期清理异常(忽略): {e!r}")


async def on_user_incoming(event):
    """私聊进来的消息:拉黑丢弃 / 重放跳过 / 广告进隔离 / 其余进话题。"""
    if not event.is_private:
        return
    sender = await event.get_sender()
    if sender is None:
        return
    # 机器人向号端转发的媒体消息(bot 模式的出站回路),入出站队列。
    if sender.id == C.BOT_ID:
        if getattr(event.message, "fwd_from", None) is not None:
            await C.outbound_q.put(event.message)
        return
    if getattr(sender, "bot", False):
        return
    if sender.id in C.IGNORE_IDS:
        return
    if str(sender.id) in C.blocked:
        C.log(f"已拉黑,丢弃私聊 user={sender.id}")
        mark_archive_dirty(sender.id)  # 新消息会把归档顶回主列表,标记待重新归档
        await maybe_archive(sender, verbose=False)  # 拉黑的人发消息也顶回主列表,顺手重新归档
        return
    if is_replay(event.message):
        C.log(f"跳过重放的旧私聊 user={sender.id} msg={event.message.id}")
        return
    is_contact = is_contact_user(sender)
    if not is_contact:
        mark_archive_dirty(sender.id)  # 新消息会把归档顶回主列表,标记待重新归档
        # 对方指令不转发(2026-12-09):陌生人把本号当机器人,发 /start 之类
        # 首字符是 / 的消息直接丢弃,不转发进话题;验证关键词(不以 / 开头)
        # 和贴纸不受影响。
        _txt = (getattr(event.message, "text", "") or "").strip()
        if _txt.startswith("/"):
            C.log(f"对方指令不转发 user={sender.id} text={_txt[:30]}")
            return
    key = str(sender.id)
    is_new = key not in C.topics
    # 陌生人处理两个分支(2026-12-08,relay.json 里 stranger_mode 选):
    # verify:跳过广告打分和隔离,新陌生人先人机验证;report(默认):广告打分 -> 隔离复查。
    mode = str(getattr(C, "stranger_mode", "report") or "report").lower()
    if mode == "verify":
        if key in C.pending_verify:
            # 表情包/文字验证:发任意一张贴纸,或回复 verify_keyword(配置),都能通过
            txt = (getattr(event.message, "text", "") or "").strip()
            kw = _verify_keyword()
            kw_ok = bool(kw) and txt.lower() == kw.lower()
            if kw_ok or getattr(event.message, "sticker", None) is not None:
                await _handle_verify_callback(None, sender.id)
                return
            C.pending_verify[key]["msgs"].append(event.message)
            if C.pending_verify[key].get("verify_msg_id") is None:
                await _send_verify_prompt(sender.id, C.pending_verify[key])
            return
        if _verify_needed(sender, key):
            common = await _common_chats_count(sender)
            if await start_verification(sender, event.message, no_common=(common == 0)):
                return
            # 验证消息发不出去,按正常流程转发,不丢消息。
    else:
        # 广告打分只针对陌生人(联系人不打分);已被隔离的发信人直接进隔离复查。
        score, reasons = (0, [])
        if not is_contact:
            score, reasons = ad_score(event.message, is_new)
        if key in C.quarantined or (not is_contact and score >= _ad_threshold()):
            if await quarantine_message(sender, event.message, score, reasons):
                return
            # 隔离失败(比如话题创建失败)时按正常流程转发,不丢消息。
    try:
        is_new_topic = key not in C.topics
        topic_id = await ensure_topic(sender)
        await maybe_rename_topic(sender, topic_id)
        if is_new_topic and is_contact:
            await backfill_history(sender, topic_id, exclude_id=event.message.id)
        await post_inbound(sender, event.message, topic_id)
        await maybe_archive(sender, verbose=False)  # 保持归档
    except Exception as e:
        C.log(f"转发失败 user={sender.id}: {e!r}")


async def on_bot_callback(event):
    """隔离复查按钮(2026-12-02 移植自上游):点拉黑+举报/放行直接处理,不用记命令。
    旧消息上残留的拉黑按钮(t:block/q:block)仍能点,按举报处理。"""
    if event.sender_id != C.ME_ID:
        try:
            await event.answer("只有主人能点这个")
        except Exception:
            pass
        return
    try:
        data = (event.data or b"").decode()
    except Exception:
        return
    parts = data.split(":")
    if len(parts) != 3 or parts[0] not in ("q", "t") or not parts[2].isdigit():
        return
    action, uid = parts[1], int(parts[2])
    if parts[0] == "t":
        # 信息卡按钮:拉黑+举报(话题会随之删除);旧的拉黑按钮按举报处理。
        if action not in ("block", "report"):
            return
        label = "已拉黑+举报"
        try:
            await _do_block(uid, report=True)
        except Exception as e:
            C.log(f"信息卡按钮处理失败 action={action} user={uid}: {e!r}")
            try:
                await event.answer(f"处理失败:{e}")
            except Exception:
                pass
            return
        try:
            await event.answer(label)
        except Exception:
            pass
        return
    # 旧的拉黑按钮(q:block)按举报处理,与 /report 完全一致。
    cmd = {"block": "/report", "report": "/report", "release": "/release"}.get(action)
    if not cmd:
        return
    label = {"block": "已拉黑+举报", "report": "已拉黑+举报", "release": "已放行"}[action]
    topic_id = C.state.get("spam_topic")
    try:
        await quarantine_command(topic_id, uid, cmd)
    except Exception as e:
        C.log(f"按钮处理失败 action={action} user={uid}: {e!r}")
        try:
            await event.answer(f"处理失败:{e}")
        except Exception:
            pass
        return
    # 把按钮所在的那条说明改成已处理并去掉按钮,免得重复点。
    try:
        msg = await event.get_message()
        if msg is not None:
            await C.bot_client.edit_message(
                C.GROUP_ID, msg.id,
                text=(msg.text or "") + f"\n✔ {label}",
                buttons=None,
            )
    except Exception as e:
        C.log(f"按钮说明改已处理失败: {e!r}")
    try:
        await event.answer(label)
    except Exception:
        pass


async def handle_topics_command(topic_id):
    """/topics:只列群里现有的话题(昵称+@用户名+ID+直达链接),人多时找话题不用翻。
    已删话题的旧映射、已拉黑的人都不列(2026-12-02)。"""
    # 群里实际存在的话题
    existing = set()
    try:
        offset_date = None
        offset_id = 0
        offset_topic = 0
        while True:
            res = await C.user_client(GetForumTopicsRequest(
                peer=C.GROUP_ID, offset_date=offset_date,
                offset_id=offset_id, offset_topic=offset_topic, limit=100))
            batch = getattr(res, "topics", []) or []
            if not batch:
                break
            for t in batch:
                existing.add(t.id)
            if len(batch) < 100:
                break
            last = batch[-1]
            offset_date = getattr(last, "date", None)
            offset_id = getattr(last, "id", 0)
            offset_topic = getattr(last, "id", 0)
    except Exception:
        existing = None  # 取不到时退回只按映射列
    # 官方黑名单(有些人是直接 BlockRequest 拉黑的,state 里没记)
    official_blocked = set()
    try:
        blk = await C.user_client(GetBlockedRequest(offset=0, limit=100))
        for b in getattr(blk, "blocked", []):
            pid = getattr(b.peer_id, "user_id", None)
            if pid:
                official_blocked.add(str(pid))
    except Exception:
        pass
    blocked = C.state.get("blocked", {})
    items = [
        (uid, tid) for uid, tid in sorted(C.topics.items(), key=lambda kv: int(kv[1]))
        if uid not in blocked and uid not in official_blocked
        and (existing is None or int(tid) in existing)
    ]
    if not items:
        await _topic_note("还没有任何话题", topic_id)
        return
    lines = [f"📋 共 {len(items)} 个话题:"]
    for uid, tid in items:
        name = C.titles.get(uid)
        username = None
        try:
            ent = await C.user_client.get_entity(int(uid))
            disp = " ".join(
                x for x in [getattr(ent, "first_name", None), getattr(ent, "last_name", None)] if x
            ).strip()
            if disp:
                name = disp
            username = getattr(ent, "username", None)
        except Exception:
            pass
        name = name or "未知用户"
        uname = f"@{username}" if username else "(无用户名)"
        lines.append(f"◆ {name} {uname} (ID {uid})\n{_topic_link(tid)}")
    sent = await _topic_note("\n\n".join(lines), topic_id)
    # 列表 5 分钟后自动删,不占地方(2026-12-02)
    asyncio.create_task(_delete_later(C.bot_client, [sent.id], 300))


async def on_bot_incoming(event):
    """机器人侧收到的消息:媒体中转/私聊/话题回复/命令。"""
    msg = event.message
    if event.is_private:
        sender = await event.get_sender()
        if sender is not None and sender.id == C.ME_ID:
            if getattr(msg, "fwd_from", None) is not None:
                await C.inbound_q.put(msg)
        return
    if C.HANDOFF_ID and event.chat_id == int(C.HANDOFF_ID):
        # 中转群:陌生人媒体经此交给机器人重发进话题(2026-11-26)
        sender = await event.get_sender()
        if sender is not None and sender.id == C.ME_ID:
            if getattr(msg, "fwd_from", None) is not None:
                await C.inbound_q.put(msg)
        return
    if event.chat_id != C.GROUP_ID:
        return
    if getattr(msg, "action", None) is not None:
        return
    if msg.id in C.skip_bot_relay:
        C.skip_bot_relay.discard(msg.id)
        return
    sender = await event.get_sender()
    if sender is None or sender.id != C.ME_ID:
        return
    if is_replay(msg):
        return  # 重放的旧回复不重发给对方
    rt = msg.reply_to
    topic_id = None
    if rt is not None:
        topic_id = getattr(rt, "reply_to_top_id", None) or (
            msg.reply_to_msg_id if getattr(rt, "forum_topic", False) else None
        )
    if not topic_id:
        topic_id = 1  # General 话题的消息没有 reply_to 头,按话题 1 处理(仅 /dm、/reload、siy 命令)
    text0 = (msg.text or "").strip()
    # 命令首词(去 @机器人名 后缀,兼容 /dm@机器人名 这类写法)。
    first_cmd = text0.split(None, 1)[0].split("@")[0].lower() if text0 else ""
    # /dm 命令(在任意话题、群组里都能触发);dm_enabled=false 时只提示、不执行、不转发。
    if first_cmd == "/dm":
        if not getattr(C, "dm_enabled", True):
            try:
                note = await C.bot_client.send_message(
                    C.GROUP_ID, "⚠️ 主动私聊已关闭（relay.json 里把 dm_enabled 设为 true 开启）",
                    reply_to=int(topic_id) if int(topic_id) != 1 else None,
                )
            except Exception:
                pass
            _del_cmd(msg)
            return
        _del_cmd(msg)
        await handle_dm_command(msg, text0, int(topic_id))
        return
    # /reload 命令
    if first_cmd == "/reload":
        _del_cmd(msg)
        ok, info = await C.request_reload()
        await C.bot_client.send_message(
            C.GROUP_ID,
            "✅ 逻辑已热重载" if ok else f"⚠️ 热重载失败,仍用旧逻辑:{info}",
            reply_to=int(topic_id) if int(topic_id) != 1 else None,
        )
        return
    # /topics 命令:列出所有话题(名字+直达链接)。
    if first_cmd == "/topics":
        _del_cmd(msg)
        await handle_topics_command(int(topic_id))
        return
    # siy 指令:在群里任何话题发 "siy 对方名字",开新话题私聊对方(不转发给任何人)。
    # 严格锚定:只有整条消息以 siy + 空白开头才触发,前面带任何字符都不触发。
    # siy_enabled=false 时只提示、不执行、不转发(否则原文会被当成普通回复发给对方)。
    m = SIY_CMD_RE.match(text0)
    if m or text0.lower() == "siy":
        if not getattr(C, "siy_enabled", True):
            try:
                note = await C.bot_client.send_message(
                    C.GROUP_ID, "⚠️ siy 开话题已关闭（relay.json 里把 siy_enabled 设为 true 开启）",
                    reply_to=int(topic_id) if int(topic_id) != 1 else None,
                )
            except Exception:
                pass
            _del_cmd(msg)
            return
        _del_cmd(msg)
        if m:
            await handle_siy_command(topic_id, m.group(1))
        else:
            await handle_siy_command(topic_id, "")
        return
    # 隔离复查话题里的带 ID 命令:/report <id> /unblock <id> /release <id>
    # (/block 仍可打,是 /report 的隐藏别名,分发里保留)
    if topic_id == C.state.get("spam_topic"):
        parts = text0.split()
        qcmd = parts[0].split("@")[0].lower() if parts else ""
        if len(parts) == 2 and qcmd in ("/block", "/unblock", "/release", "/report") \
                and parts[1].isdigit():
            _del_cmd(msg)
            await quarantine_command(topic_id, int(parts[1]), qcmd)
            return
    user_id = None
    for uid, tid in C.topics.items():
        if int(tid) == int(topic_id):
            user_id = int(uid)
            break
    text = (msg.text or "").strip()
    if text.startswith("."):
        return  # MiBot 命令
    parts = text.split()
    cmd = parts[0].split("@")[0].lower() if parts else ""
    arg = parts[1] if len(parts) > 1 else None
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaWebPage):
        media = None
    if not media and cmd in ("/block", "/unblock", "/blocklist", "/report", "/unverify", "/lblock", "/lunblock", "/本地屏蔽", "/取消屏蔽"):
        _del_cmd(msg)
        await execute_command(cmd, arg, user_id, int(topic_id))
        return  # 服务命令不转发给对方
    if user_id is None:
        return  # Muse 空间等其他话题,不碰
    if text.startswith("/"):
        return  # 本号在话题里发的 / 指令不转发给对方(未知指令也不转,防误发)
    try:
        await send_outbound(msg, user_id, int(topic_id))
        mark_archive_dirty(user_id)  # 本号回复会把私聊带回主列表,标记待重新归档
    except Exception as e:
        C.log(f"回复失败 topic={topic_id} user={user_id}: {e!r}")
        try:
            err = await C.bot_client.send_message(
                C.GROUP_ID, f"⚠️ 回复发送失败:{e}", reply_to=int(topic_id)
            )
            remember_relayed(topic_id, err.id)
        except Exception:
            pass
    # 回复发出后保持归档:本号的回复发送会把私聊带回主列表,发出后立即补归档。
    try:
        entity = await C.user_client.get_entity(user_id)
        if entity is not None:
            await maybe_archive(entity, verbose=False)
    except Exception:
        pass


async def on_user_outgoing(event):
    """号端发出的消息(只处理群里):回复 siy /.id siy 触发。
    这两个触发只在群里生效;中继群话题里的正常回复由机器人侧处理。"""
    # 私聊外发:本号主动私聊某人,记下来免验证(用户要求)。
    # 排除两类:①验证进行中的人(验证消息本身是外发);②已有话题/已验证的人(本来就免验证)。
    if event.is_private:
        try:
            peer = event.chat_id
            if peer is not None:
                key = str(peer)
                if key not in C.topics and key not in C.verified and key not in C.pending_verify:
                    C.initiated[key] = {"at": time.time()}
                    C.save_json(C.STATE_PATH, C.state)
        except Exception as e:
            C.log(f"记录主动私聊失败: {e!r}")
        return
    if not event.is_group:
        return
    if is_replay(event.message):
        return
    text = (event.message.text or "").strip()
    # 回复 siy:群里回复别人消息只发 siy,给被回复人开/续话题。
    # siy_enabled=false 时不触发(消息原样留在群里,不做任何事)。
    if getattr(C, "siy_enabled", True) and text.lower() == "siy":
        if await handle_reply_siy(event):
            return
        return
    # .id siy:回复消息发 ".id siy" 或 ".id <目标> siy",查信息 + 开话题。
    # 默认关闭(id_siy_enabled=false),因为它依赖 MiBot 的 .id 插件。
    if getattr(C, "id_siy_enabled", False) and ID_SIY_RE.match(text):
        await handle_id_siy(event)
        return
    # 本服务自己转发进话题的消息(记在 relayed 里)不再当成回复处理。
    rt = event.message.reply_to
    topic_id = getattr(rt, "top_msg_id", None) if rt is not None else None
    if topic_id and event.message.id in C.relayed.get(str(topic_id), []):
        return


# ---------- 编辑/删除同步(2026-12-01) ----------
# 用户在话题里编辑/删除自己发过的消息 -> 对方私聊里的对应消息同步改/删;
# 对方在私聊里编辑/删除 -> 话题里的对应副本同步改/删。
# 只有本次启动后发出的消息才有映射;媒体消息只同步文字说明,换图本身同步不了。


async def on_bot_edited(event):
    """机器人侧看到用户在话题里编辑了自己发过的消息 -> 同步编辑对方私聊里的对应消息。
    只注册在 bot 侧(userbot 侧也会收到同一条编辑,注册两边会重复执行)。"""
    msg = event.message
    if event.chat_id != C.GROUP_ID:
        return
    sender = await event.get_sender()
    if sender is None or sender.id != C.ME_ID:
        return  # 只处理用户自己的编辑(bot 自己的/别人的不动)
    if is_replay(msg):
        return
    rt = getattr(msg, "reply_to", None)
    topic_id = getattr(rt, "reply_to_top_id", None) if rt else None
    if not topic_id:
        # 与 on_bot_incoming 同款兜底:reply_to_top_id 缺失时按论坛话题取 reply_to_msg_id
        topic_id = (getattr(msg, "reply_to_msg_id", None)
                    if getattr(rt, "forum_topic", False) else None)
    if not topic_id:
        return
    if msg.id in C.relayed.get(str(topic_id), []):
        return  # 服务自己发进话题的消息不参与同步
    pair = C.sync_map.get(str(msg.id))
    if not pair or pair[0] != "out":
        return  # 没映射(启动前发的),或对方发来的副本(不替对方改他原消息)
    user_id = _topic_user(topic_id)
    if user_id is None or pair[1] != user_id:
        return
    dm_id = pair[2]
    try:
        new_text = getattr(msg, "text", None) or ""
        media = getattr(msg, "media", None)
        if isinstance(media, MessageMediaWebPage):
            media = None
        if media:
            if not new_text:
                return  # 媒体消息只改了图/清了说明,没法同步
            await C.user_client.edit_message(user_id, dm_id, text=new_text)
        elif new_text:
            try:
                await C.user_client.edit_message(
                    user_id, dm_id, text=new_text,
                    formatting_entities=getattr(msg, "entities", None) or None,
                )
            except Exception:
                await C.user_client.edit_message(user_id, dm_id, text=new_text)
        else:
            return
        C.log(f"编辑已同步 topic={topic_id} msg={msg.id} -> user={user_id} dm={dm_id}")
    except Exception as e:
        C.log(f"编辑同步失败 topic={topic_id} msg={msg.id}: {e!r}")


async def on_user_edited(event):
    """对方在私聊里编辑了消息 -> 同步编辑话题里的对应副本(机器人发的,用 bot 改)。"""
    if not event.is_private:
        return
    sender = await event.get_sender()
    if sender is None or getattr(sender, "bot", False):
        return
    if is_replay(event.message):
        return
    topic_msg_id = C.sync_rev.get(f"{sender.id}:{event.message.id}")
    if not topic_msg_id:
        return
    try:
        new_text = getattr(event.message, "text", None) or ""
        media = getattr(event.message, "media", None)
        if isinstance(media, MessageMediaWebPage):
            media = None
        if media and not new_text:
            return
        if not new_text and not media:
            return
        if media:
            await C.bot_client.edit_message(
                C.GROUP_ID, topic_msg_id, text=new_text)
        else:
            try:
                await C.bot_client.edit_message(
                    C.GROUP_ID, topic_msg_id, text=new_text,
                    formatting_entities=getattr(event.message, "entities", None) or None,
                )
            except Exception:
                await C.bot_client.edit_message(
                    C.GROUP_ID, topic_msg_id, text=new_text)
        C.log(f"对方编辑已同步 user={sender.id} dm={event.message.id} -> topic msg={topic_msg_id}")
    except Exception as e:
        C.log(f"对方编辑同步失败 user={sender.id} dm={event.message.id}: {e!r}")


async def on_bot_deleted(event):
    """群里删除同步:只注册在 bot 侧(userbot 侧也会收到同一条删除,注册两边会重复执行)。
    用户删自己发的消息 -> 删对方私聊里的对应消息;
    删的是对方发来的副本时只清映射,不删对方原消息。"""
    chat_id = getattr(event, "chat_id", None)
    if chat_id != C.GROUP_ID:
        return
    deleted = list(getattr(event, "deleted_ids", []) or [])
    if not deleted:
        return
    changed = False
    for mid in deleted:
        pair = C.sync_map.get(str(mid))
        if not pair:
            continue
        if pair[0] == "out":
            try:
                await C.user_client.delete_messages(pair[1], pair[2])
                C.log(f"删除已同步 topic msg={mid} -> user={pair[1]} dm={pair[2]}")
            except Exception as e:
                C.log(f"删除同步失败 topic msg={mid}: {e!r}")
        # "in" 的只清映射,不删对方原消息
        _forget_sync_pair(topic_msg_id=mid, save=False)
        changed = True
    if changed:
        C.save_json(C.STATE_PATH, C.state)


async def on_user_read(event):
    """对方已读私聊 -> 把话题里对应的消息标为已读,你的话题消息变双勾。
    只注册在 userbot 侧(私聊是 userbot 的会话)。只处理私聊(对方读了账号
    发给他的私聊消息);群里的已读事件不处理。靠映射找已读到的最远一条
    话题消息,按话题标已读(见 _mark_topic_read)。只有本次启动后发出的
    消息才有映射,旧消息已读了也同步不了。"""
    if getattr(event, "contents", False):
        return  # 内容已读(语音播放等),不是消息已读
    if not event.is_private:
        return
    user_id = event.chat_id
    if not user_id or user_id == C.ME_ID:
        return
    max_dm = event.max_id
    if not max_dm:
        return
    topic_id = C.topics.get(str(user_id))
    if not topic_id:
        return
    max_topic = 0
    for tmid, pair in list(C.sync_map.items()):
        if pair[0] == "out" and pair[1] == user_id and pair[2] <= max_dm:
            max_topic = max(max_topic, int(tmid))
    if not max_topic:
        return
    await _mark_topic_read(user_id, topic_id, max_topic)


async def on_user_reaction(event):
    """贴表情同步:双击消息贴的表情(❤️👍等)在话题和私聊之间双向同步。
    Telethon 没有现成的反应事件,用 Raw 接 UpdateMessageReactions。
    注意 Raw 事件本身就是原始 Update 对象,没有 .update 包装;types 参数
    已限定只收反应更新。更新给的是聚合计数,先减掉本账号自己贴过的
    (reaction_mine),剩下的就是对方贴的,再原样贴到对面;两边最终收敛成
    所有表情的并集,删除同理。
    只注册在 userbot 侧(userbot 同时在群和私聊里)。只有本次启动后发出
    的消息才有映射,旧消息贴表情同步不了。"""
    update = event
    if not isinstance(update, UpdateMessageReactions):
        return
    peer = update.peer
    msg_id = int(update.msg_id)
    results = update.reactions.results if getattr(update, "reactions", None) else []
    agg = _reaction_keys_from_results(results)
    # 话题里的反应 -> 同步到私聊
    if isinstance(peer, PeerChannel):
        group_channel_id = abs(C.GROUP_ID) - 1000000000000 if C.GROUP_ID and C.GROUP_ID < -1000000000000 else None
        if group_channel_id is None or int(peer.channel_id) != group_channel_id:
            return
        top_msg_id = getattr(update, "top_msg_id", None)
        if not top_msg_id:
            return  # 不在话题里(主群),没有映射
        pair = C.sync_map.get(str(msg_id))
        if not pair:
            return
        user_id, dm_msg_id = int(pair[1]), int(pair[2])
        mine = reaction_mine.get(("t", msg_id), set())
        other = agg - mine  # 你贴的
        target = reaction_mine.get(("d", dm_msg_id), set())
        if other == target:
            return  # 已同步,无变化(也是防回环)
        await _apply_reaction(user_id, dm_msg_id, other, "d")
        return
    # 私聊里的反应 -> 同步到话题
    if isinstance(peer, PeerUser):
        user_id = int(peer.user_id)
        if not user_id or user_id == C.ME_ID:
            return
        topic_msg_id = None
        for tmid, pair in list(C.sync_map.items()):
            if int(pair[1]) == user_id and int(pair[2]) == msg_id:
                topic_msg_id = int(tmid)
                break
        if not topic_msg_id:
            return
        mine = reaction_mine.get(("d", msg_id), set())
        other = agg - mine  # 陌生人贴的
        target = reaction_mine.get(("t", topic_msg_id), set())
        if other == target:
            return
        await _apply_reaction(C.GROUP_ID, topic_msg_id, other, "t")
        return


async def on_user_deleted(event):
    """私聊删除同步:只注册在 userbot 侧(bot 不在私聊里)。
    对方删自己的消息 -> 删话题里的对应副本;
    对方删的是我发给他的消息时,话题里那条留着(自己的发送记录不替对方擦)。
    群里的删除事件 userbot 侧也会收到,这里直接忽略(归 bot 侧处理)。
    私聊删除事件不带 chat 信息,靠映射反查:一个私聊消息号同时对应多个人时无法定位,直接跳过。"""
    chat_id = getattr(event, "chat_id", None)
    if chat_id is not None:
        return
    deleted = list(getattr(event, "deleted_ids", []) or [])
    if not deleted:
        return
    changed = False
    for mid in deleted:
        users = _sync_index.get(int(mid), set())
        if len(users) != 1:
            if len(users) > 1:
                C.log(f"私聊删除无法定位:消息号 {mid} 同时对应 {len(users)} 个人,跳过")
            continue
        user_id = next(iter(users))
        topic_msg_id = C.sync_rev.get(f"{user_id}:{mid}")
        if not topic_msg_id:
            continue  # 对方删的是我发给他的消息,话题里那条留着不动
        try:
            await C.user_client.delete_messages(C.GROUP_ID, topic_msg_id)
            C.log(f"对方删除已同步 user={user_id} dm={mid} -> topic msg={topic_msg_id}")
        except Exception as e:
            C.log(f"对方删除同步失败 user={user_id} dm={mid}: {e!r}")
        _forget_sync_pair(user_id=user_id, dm_msg_id=mid, save=False)
        changed = True
    if changed:
        C.save_json(C.STATE_PATH, C.state)
