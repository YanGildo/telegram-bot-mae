"""🗑 Apagar mensagens (estilo Group Help): comandos, mensagens de serviço, avisos do bot, autodestrutor
e apagar todas as mensagens de um grupo. Configurado em listas (Config 1, 2…) com os grupos onde vale."""

import asyncio
import json
import logging
from datetime import timedelta
from html import escape

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import delete, select

from .. import repo
from ..db import ChildBot, ChildChat, CleanList, CleanListChat, Database, PendingDelete, utcnow
from ..ui import CP, Screen, cbtn, kb, show
from .flow import ask
from .scheduling import interval_text

logger = logging.getLogger(__name__)
router = Router(name="apagar")

SERVICE = [  # (chave, rótulo, campos da mensagem do Telegram)
    ("join", "Entrada", ("new_chat_members",)),
    ("leave", "Saída", ("left_chat_member",)),
    ("photo", "Nova foto", ("new_chat_photo", "delete_chat_photo")),
    ("title", "Mudança do nome", ("new_chat_title",)),
    ("pin", "Msgs fixadas", ("pinned_message",)),
    ("topic", "Tópicos", ("forum_topic_created", "forum_topic_edited", "forum_topic_closed", "forum_topic_reopened",
                          "general_forum_topic_hidden", "general_forum_topic_unhidden")),
    ("boost", "Impulso", ("boost_added",)),
    ("call", "Chamada de voz", ("video_chat_started", "video_chat_ended", "video_chat_scheduled",
                                "video_chat_participants_invited")),
]
SVC_STEPS = [-1, 0, 1, 5, 15, 60, 1440]  # não apaga · na hora · minutos
NOTICE_STEPS = [1, 5, 15, 60, -1]
AUTO_STEPS = [1, 5, 15, 30, 60, 180, 720, 1440, 4320, 10080]
CMD = {"off": "Não", "slash": "/", "all": "/ ! ."}
TYPES = [("text", "💬 Texto"), ("media", "🖼 Foto/vídeo"), ("sticker", "😀 Sticker/GIF"), ("voice", "🎤 Áudio/voz"),
         ("doc", "📄 Arquivos"), ("link", "🔗 Com link")]


def _svc(cl: CleanList) -> dict:
    try:
        return json.loads(cl.svc or "{}")
    except ValueError:
        return {}


def svc_text(v: int) -> str:
    return "❌ não apaga" if v < 0 else ("💥 na hora" if v == 0 else f"⏱ {interval_text(v)}")


def _types(cl: CleanList) -> set[str]:
    return {t for t in (cl.auto_types or "").split(",") if t}


def kind_of(m: Message) -> str:
    if m.sticker or m.animation:
        return "sticker"
    if m.photo or m.video or m.video_note:
        return "media"
    if m.voice or m.audio:
        return "voice"
    if m.document:
        return "doc"
    return "text"


def has_link(m: Message) -> bool:
    ents = (m.entities or []) + (m.caption_entities or [])
    return any(e.type in ("url", "text_link", "mention") for e in ents)


async def get_list(db: Database, child_id: int, list_id: int) -> CleanList | None:
    async with db.session() as s:
        cl = await s.get(CleanList, list_id)
    return cl if cl is not None and cl.child_id == child_id else None


async def list_chats(db: Database, cl: CleanList) -> set[int]:
    async with db.session() as s:
        return set(await s.scalars(select(CleanListChat.chat_row_id).where(CleanListChat.list_id == cl.id)))


async def lists_for_chat(db: Database, child_id: int, chat_row_id: int) -> list[CleanList]:
    async with db.session() as s:
        picked = set(await s.scalars(select(CleanListChat.list_id).where(CleanListChat.chat_row_id == chat_row_id)))
        rows = list(await s.scalars(select(CleanList).where(CleanList.child_id == child_id).order_by(CleanList.id)))
    return [c for c in rows if c.all_chats or c.id in picked]


async def _later(db: Database, child_id: int, chat_id: int, msg_id: int, minutes: int) -> None:
    async with db.session() as s:
        s.add(PendingDelete(child_id=child_id, chat_id=chat_id, message_ids=str(msg_id),
                            due_at=utcnow() + timedelta(minutes=minutes)))
        await s.commit()


async def _remove(bot: Bot, db: Database, child_id: int, m: Message, minutes: int) -> None:
    if minutes <= 0:
        try:
            await m.delete()
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
    else:
        await _later(db, child_id, m.chat.id, m.message_id, minutes)


async def notice_minutes(db: Database, child_id: int, chat_id: int) -> int | None:
    """Em quanto tempo os avisos de punição do bot somem nesse grupo (None = padrão; -1 = ficam)."""
    async with db.session() as s:
        row = await s.scalar(select(ChildChat.id).where(ChildChat.child_id == child_id, ChildChat.chat_id == chat_id))
    if row is None:
        return None
    lists = await lists_for_chat(db, child_id, row)
    return lists[0].notice_min if lists else None


async def process(message: Message, bot: Bot, child: ChildBot, db: Database, is_admin) -> bool:
    """Chamado para cada mensagem de grupo. Devolve True se a mensagem foi apagada na hora (para parar aí)."""
    async with db.session() as s:
        chat = await s.scalar(select(ChildChat).where(ChildChat.child_id == child.id, ChildChat.chat_id == message.chat.id))
    if chat is None:
        return False
    lists = await lists_for_chat(db, child.id, chat.id)
    if not lists:
        return False
    # 1) mensagens de serviço
    for key, _, fields in SERVICE:
        if any(getattr(message, f, None) for f in fields):
            mins = [v for v in (_svc(c).get(key, -1) for c in lists) if v >= 0]
            if mins:
                await _remove(bot, db, child.id, message, min(mins))
                return min(mins) == 0
            return False
    user = message.from_user
    if user is None or (user.is_bot and user.id == bot.id):
        return False
    text = message.text or message.caption or ""
    admin = None
    # 2) comandos
    if text and text[0] in "/!.":
        admin = await is_admin(user.id)
        for c in lists:
            mode = c.cmd_admin if admin else c.cmd_users
            if mode == "all" or (mode == "slash" and text.startswith("/")):
                if text[:1] == "." and (len(text) < 2 or not text[1].isalpha()):
                    continue  # "..." ou ". " não é comando
                await _remove(bot, db, child.id, message, 0)
                return True
    # 3) autodestrutor
    for c in lists:
        if not c.auto_on:
            continue
        want = _types(c)
        kind = kind_of(message)
        if want and kind not in want and not ("link" in want and has_link(message)):
            continue
        if not c.auto_admins:
            admin = await is_admin(user.id) if admin is None else admin
            if admin:
                continue
        await _later(db, child.id, message.chat.id, message.message_id, c.auto_min)
        break
    return False


# ---------- apagar todas as mensagens ----------

async def wipe(bot: Bot, db: Database, child: ChildBot, chat_id: int, title: str, owner_id: int) -> None:
    """Apaga tudo de trás para frente, de 100 em 100 (o Telegram pula o que já não existe)."""
    try:
        marker = await bot.send_message(chat_id, "🧹 Apagando as mensagens…", disable_notification=True)
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        await bot.send_message(owner_id, f"❌ Não consegui apagar em {escape(title)}: {escape(e.message)}")
        return
    top, done, fails = marker.message_id, 0, 0
    for end in range(top, 0, -100):
        ids = list(range(max(1, end - 99), end + 1))
        try:
            await bot.delete_messages(chat_id, ids)
            done += len(ids)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except (TelegramBadRequest, TelegramForbiddenError):
            fails += 1
            if fails > 20:
                break
        await asyncio.sleep(0.05)
    try:
        await bot.send_message(owner_id, f"💥 Pronto: limpei as mensagens de <b>{escape(title)}</b>.\n"
                                         "Mensagens de serviço de criação do grupo o Telegram não deixa apagar.")
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


# ---------- telas ----------

def _groups(chats: list[ChildChat]) -> list[ChildChat]:
    return [c for c in chats if c.type != ChatType.CHANNEL and not c.partner_of
            and c.bot_status in ("administrator", "creator")]


async def screen_lists(child: ChildBot, db: Database) -> Screen:
    async with db.session() as s:
        lists = list(await s.scalars(select(CleanList).where(CleanList.child_id == child.id).order_by(CleanList.id)))
    lines = ["🗑 <b>Apagar mensagens</b>\n",
             "Quais mensagens o bot apaga nos grupos. Monte configurações (Config 1, Config 2…) e escolha os "
             "grupos de cada uma: configura uma vez e vale em todos.\n",
             "• 🤖 <b>Comandos</b>: apaga mensagens que começam com / ! ou .\n"
             "• 💥 <b>Mensagens de serviço</b>: entrou, saiu, mudou foto/nome, fixou…\n"
             "• 🕐 <b>Exclusão cronometrada</b>: em quanto tempo somem os avisos de punição do bot\n"
             "• ♻️ <b>Autodestrutor</b>: apaga as mensagens depois de um tempo, por tipo\n"
             "• 💥 <b>Apagar todas as mensagens</b> de um grupo (botão no fim)\n",
             "O bot precisa ser administrador com <b>Apagar mensagens</b>.\n"]
    rows = []
    for c in lists:
        g = "todos os grupos" if c.all_chats else f"{len(await list_chats(db, c))} grupo(s)"
        lines.append(f"• <b>{escape(c.name)}</b> · {g}")
        rows.append([cbtn(f"⚙️ {c.name[:40]}", "cl", "", c.id)])
    if not lists:
        lines.append("<i>Nenhuma configuração ainda. Toque em ➕ Nova configuração.</i>")
    return "\n".join(lines)[:4000], kb([cbtn("➕ Nova configuração", "clean", "new", style="primary")], *rows,
                                       [cbtn("💥 Apagar todas as mensagens", "clean", "wipe")],
                                       [cbtn("« Painel", "home")])


async def screen_list(child: ChildBot, db: Database, cl: CleanList) -> Screen:
    i = cl.id
    chosen = await list_chats(db, cl)
    names = [c.title for c in _groups(await repo.child_chats(db, child.id)) if c.id in chosen]
    where = "🌐 todos os grupos (inclusive os novos)" if cl.all_chats else \
        (", ".join(escape(n) for n in names[:8]) + (f" e mais {len(names) - 8}" if len(names) > 8 else "")
         if names else "❌ nenhum: escolha em 📍 Grupos")
    svc = _svc(cl)
    on_svc = [lbl for k, lbl, _ in SERVICE if svc.get(k, -1) >= 0]
    text = (f"⚙️ <b>{escape(cl.name)}</b>\n\n📍 Vale em: {where}\n\n"
            f"🤖 Comandos: admins <b>{CMD[cl.cmd_admin]}</b> · usuários <b>{CMD[cl.cmd_users]}</b>\n"
            f"💥 Serviço: {', '.join(on_svc) if on_svc else 'nada'}\n"
            f"🕐 Avisos de punição somem: {'nunca' if cl.notice_min < 0 else 'em ' + interval_text(cl.notice_min)}\n"
            f"♻️ Autodestrutor: {'✅ depois de ' + interval_text(cl.auto_min) if cl.auto_on else '❌ desligado'}")
    return text, kb([cbtn("📍 Grupos " + ("(todos)" if cl.all_chats else f"({len(names)})"), "cld", "", i, style="primary")],
                    [cbtn("🤖 Comandos", "cl", "cmd", i), cbtn("💥 Mensagens de serviço", "cl", "svc", i)],
                    [cbtn("🕐 Exclusão cronometrada", "cl", "tim", i), cbtn("♻️ Autodestrutor", "cl", "auto", i)],
                    [cbtn("✏️ Nome", "cl", "name", i), cbtn("🗑 Apagar config", "cl", "kill1", i)],
                    [cbtn("« Apagar mensagens", "clean")])


def screen_cmd(cl: CleanList) -> Screen:
    i = cl.id
    text = ("🤖 <b>Apagar comandos</b>\n\nApaga mensagens que começam com comando. Exemplo: <code>/regras</code>, "
            "<code>!regras</code>, <code>.regras</code>.\n\n"
            f"<b>Admins</b>: {CMD[cl.cmd_admin]}\n<b>Usuários</b>: {CMD[cl.cmd_users]}")

    def row(who, cur):
        return [cbtn(("✅ " if cur == k else "") + v, "cl", f"c{who}", i, j=n, style="success" if cur == k else None)
                for n, (k, v) in enumerate(CMD.items())]
    return text, kb([cbtn("Admins", "cl", "cmd", i, style="primary")], row("a", cl.cmd_admin),
                    [cbtn("Usuários", "cl", "cmd", i, style="primary")], row("u", cl.cmd_users),
                    [cbtn("« Voltar", "cl", "", i)])


def screen_svc(cl: CleanList) -> Screen:
    i, svc = cl.id, _svc(cl)
    lines = ["💥 <b>Mensagens de serviço</b>\n", "As que o Telegram manda quando alguém entra, sai, muda a foto… "
             "Toque para trocar: ❌ não apaga → 💥 na hora → ⏱ depois de um tempo.\n", "<b>Situação</b>"]
    rows = []
    for k, lbl, _ in SERVICE:
        v = svc.get(k, -1)
        lines.append(f"{lbl}: {svc_text(v)}")
        rows.append([cbtn(lbl, "cl", "svc", i, style="primary"),
                     cbtn(svc_text(v), "cl", "s_" + k, i, style="success" if v >= 0 else None)])
    rows.append([cbtn("💥 Tudo na hora", "cl", "sall", i), cbtn("❌ Nada", "cl", "snone", i)])
    return "\n".join(lines), kb(*rows, [cbtn("« Voltar", "cl", "", i)])


def screen_tim(cl: CleanList) -> Screen:
    i = cl.id
    v = cl.notice_min
    text = ("🕐 <b>Exclusão cronometrada</b>\n\nEm quanto tempo somem os avisos que o bot manda no grupo "
            "(advertência, silenciado, banido por palavra proibida).\n\n"
            f"Agora: <b>{'nunca' if v < 0 else interval_text(v)}</b>")
    btns = [cbtn(("✅ " if v == m else "") + ("Nunca" if m < 0 else interval_text(m)), "cl", "tset", i, j=m + 1)
            for m in NOTICE_STEPS]
    return text, kb(btns, [cbtn("« Voltar", "cl", "", i)])


def screen_auto(cl: CleanList) -> Screen:
    i, want = cl.id, _types(cl)
    text = ("♻️ <b>Autodestrutor</b>\n\nApaga as mensagens do grupo depois do tempo escolhido, filtrando por tipo. "
            "Sem nenhum tipo marcado, vale para todas.\n\n"
            f"Situação: {'✅ ligado' if cl.auto_on else '❌ desligado'}\n"
            f"Tempo: <b>{interval_text(cl.auto_min)}</b>\n"
            f"Tipos: {', '.join(lbl for k, lbl in TYPES if k in want) or 'todos'}\n"
            f"Mensagens de admins: {'também apaga' if cl.auto_admins else 'não apaga'}")
    tbtn = [cbtn(("✅ " if k in want else "▫️ ") + lbl, "cl", "atype", i, j=n) for n, (k, lbl) in enumerate(TYPES)]
    return text, kb([cbtn("⏸ Desativar" if cl.auto_on else "✅ Ativar", "cl", "aon", i,
                          style=None if cl.auto_on else "success")],
                    [cbtn("⏱ Tempo: " + interval_text(cl.auto_min), "cl", "amin", i)],
                    tbtn[:3], tbtn[3:],
                    [cbtn(("✅" if cl.auto_admins else "❌") + " Apagar também de admins", "cl", "aadm", i)],
                    [cbtn("« Voltar", "cl", "", i)])


async def screen_dests(child: ChildBot, db: Database, cl: CleanList) -> Screen:
    chosen = await list_chats(db, cl)
    groups = _groups(await repo.child_chats(db, child.id))
    text = f"📍 <b>Grupos</b> · {escape(cl.name)}\n\nEscolha onde esta configuração vale."
    rows = [[cbtn(("✅ " if cl.all_chats else "▫️ ") + "🌐 Todos os grupos", "cld", "all", cl.id,
                  style="success" if cl.all_chats else None)]]
    if not cl.all_chats:
        rows += [[cbtn(("✅ " if c.id in chosen else "▫️ ") + (c.title or str(c.chat_id))[:40], "cld", "tog", cl.id,
                       j=c.id)] for c in groups]
    if not groups:
        text += "\n\n<i>O bot ainda não é administrador em nenhum grupo.</i>"
    return text, kb(*rows, [cbtn("« Voltar", "cl", "", cl.id)])


async def screen_wipe(child: ChildBot, db: Database) -> Screen:
    groups = _groups(await repo.child_chats(db, child.id))
    text = ("💥 <b>Apagar todas as mensagens</b>\n\nEscolha o grupo. O bot apaga <b>todas</b> as mensagens dele.\n\n"
            "⚠️ <b>Atenção:</b> não dá para desfazer. Pede confirmação antes.")
    rows = [[cbtn((c.title or str(c.chat_id))[:40], "clean", "wipe1", j=c.id)] for c in groups]
    return text, kb(*rows, [cbtn("« Voltar", "clean")])


# ---------- botões ----------

@router.callback_query(CP.filter(F.s.in_({"clean", "cl", "cld"})))
async def on_clean(cb: CallbackQuery, callback_data: CP, state: FSMContext, bot: Bot, child: ChildBot,
                   db: Database) -> None:
    if not await repo.is_child_admin(db, child, cb.from_user.id):
        await cb.answer("Só o dono e os admins do bot usam este painel.", show_alert=True)
        return
    s_, a, i, j = callback_data.s, callback_data.a, callback_data.i, callback_data.j
    await state.clear()
    if s_ == "clean":
        if a == "new":
            async with db.session() as s:
                n = len(list(await s.scalars(select(CleanList.id).where(CleanList.child_id == child.id))))
                cl = CleanList(child_id=child.id, name=f"Config {n + 1}")
                s.add(cl)
                await s.commit()
            await cb.answer()
            return await show(cb, await screen_list(child, db, cl))
        if a == "wipe":
            await cb.answer()
            return await show(cb, await screen_wipe(child, db))
        if a in ("wipe1", "wipe2"):
            async with db.session() as s:
                c = await s.get(ChildChat, j)
            if c is None or c.child_id != child.id:
                await cb.answer("Grupo não encontrado.", show_alert=True)
                return
            if a == "wipe1":
                await cb.answer()
                return await show(cb, (f"💥 <b>Apagar TODAS as mensagens de {escape(c.title)}?</b>\n\n"
                                       "⚠️ Essa ação é irreversível: depois de confirmar, não dá para cancelar.",
                                       kb([cbtn("✅ Avançar, apagar tudo", "clean", "wipe2", j=j, style="danger")],
                                          [cbtn("« Voltar", "clean", "wipe")])))
            await cb.answer("Apagando… te aviso quando terminar.")
            asyncio.create_task(wipe(bot, db, child, c.chat_id, c.title or "", cb.from_user.id))
            return await show(cb, await screen_lists(child, db))
        await cb.answer()
        return await show(cb, await screen_lists(child, db))

    cl = await get_list(db, child.id, i)
    if cl is None:
        await cb.answer("Configuração não encontrada.", show_alert=True)
        return await show(cb, await screen_lists(child, db))

    async def save(**fields):
        async with db.session() as s:
            row = await s.get(CleanList, cl.id)
            for k, v in fields.items():
                setattr(row, k, v)
            await s.commit()

    async def fresh():
        return await get_list(db, child.id, i)

    if s_ == "cld":
        if a == "all":
            await save(all_chats=not cl.all_chats)
        elif a == "tog":
            async with db.session() as s:
                c = await s.get(ChildChat, j)
                if c is None or c.child_id != child.id:
                    await cb.answer("Grupo não encontrado.", show_alert=True)
                    return
                row = await s.scalar(select(CleanListChat).where(CleanListChat.list_id == cl.id,
                                                                 CleanListChat.chat_row_id == j))
                if row:
                    await s.delete(row)
                else:
                    s.add(CleanListChat(list_id=cl.id, chat_row_id=j))
                await s.commit()
        await cb.answer()
        return await show(cb, await screen_dests(child, db, await fresh()))

    screen = None
    if a == "cmd":
        screen = screen_cmd
    elif a in ("ca", "cu") and 0 <= j < len(CMD):
        await save(**{"cmd_admin" if a == "ca" else "cmd_users": list(CMD)[j]})
        screen = screen_cmd
    elif a == "svc":
        screen = screen_svc
    elif a.startswith("s_") or a in ("sall", "snone"):
        svc = _svc(cl)
        if a == "sall":
            svc = {k: 0 for k, _, _ in SERVICE}
        elif a == "snone":
            svc = {}
        else:
            k = a[2:]
            cur = svc.get(k, -1)
            svc[k] = SVC_STEPS[(SVC_STEPS.index(cur) + 1) % len(SVC_STEPS)] if cur in SVC_STEPS else -1
        await save(svc=json.dumps(svc))
        screen = screen_svc
    elif a == "tim":
        screen = screen_tim
    elif a == "tset" and j - 1 in NOTICE_STEPS:
        await save(notice_min=j - 1)
        screen = screen_tim
    elif a == "auto":
        screen = screen_auto
    elif a == "aon":
        await save(auto_on=not cl.auto_on)
        screen = screen_auto
    elif a == "amin":
        cur = cl.auto_min if cl.auto_min in AUTO_STEPS else AUTO_STEPS[-1]
        await save(auto_min=AUTO_STEPS[(AUTO_STEPS.index(cur) + 1) % len(AUTO_STEPS)])
        screen = screen_auto
    elif a == "atype" and 0 <= j < len(TYPES):
        want = _types(cl)
        want ^= {TYPES[j][0]}
        await save(auto_types=",".join(sorted(want)))
        screen = screen_auto
    elif a == "aadm":
        await save(auto_admins=not cl.auto_admins)
        screen = screen_auto
    elif a == "name":
        return await ask(cb, state, "clean_name", "✏️ <b>Nome da configuração</b>\n\nEx.: <code>Grupos de games</code>.",
                         cbtn("❌ Cancelar", "cl", "", i), list_id=i)
    elif a == "kill1":
        await cb.answer()
        return await show(cb, (f"🗑 <b>Apagar «{escape(cl.name)}»?</b>\n\nAs regras dela deixam de valer.",
                               kb([cbtn("🗑 Sim, apagar", "cl", "kill2", i, style="danger"), cbtn("« Voltar", "cl", "", i)])))
    elif a == "kill2":
        async with db.session() as s:
            await s.execute(delete(CleanListChat).where(CleanListChat.list_id == cl.id))
            await s.execute(delete(CleanList).where(CleanList.id == cl.id))
            await s.commit()
        await cb.answer("Configuração apagada.")
        return await show(cb, await screen_lists(child, db))
    await cb.answer()
    cl = await fresh()
    await show(cb, screen(cl) if screen else await screen_list(child, db, cl))


async def handle_input(kind: str, data: dict, message: Message, child: ChildBot, db: Database) -> Screen | str:
    cl = await get_list(db, child.id, data.get("list_id", 0))
    if cl is None:
        return "Configuração não encontrada."
    raw = (message.text or "").strip()
    if not raw:
        return "Envie o nome ou /cancelar."
    async with db.session() as s:
        row = await s.get(CleanList, cl.id)
        row.name = raw[:60]
        await s.commit()
    return await screen_list(child, db, await get_list(db, child.id, cl.id))
