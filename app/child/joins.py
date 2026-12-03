"""Entrada por pedido: o bot aprova ou recusa pedidos de entrada olhando o nome e a bio da pessoa.
Também tem a tela do canal de registros."""

import logging
import re
from html import escape

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ChatJoinRequest, Message
from sqlalchemy import delete, select

from .. import repo
from ..db import ChildBot, ChildChat, Database, JoinList, JoinListChat
from ..ui import CP, Screen, cbtn, kb, show
from .flow import ask
from .logs import send_log, who
from .words import normalize

logger = logging.getLogger(__name__)
router = Router(name="entrada")


def _list(raw: str) -> list[str]:
    return [w for w in (raw or "").splitlines() if w.strip()]


def _has(norm: str, word: str, whole: bool) -> bool:
    nw = normalize(word.strip())
    if not nw:
        return False
    if not whole:
        return nw in norm
    # palavra inteira: «vendo» não pega «vivendo»
    return re.search(r"(?<![0-9a-z])" + re.escape(nw) + r"(?![0-9a-z])", norm) is not None


def match_any(text: str, words: list[str], whole: bool = True) -> str | None:
    norm = normalize(text)
    for w in words:
        if _has(norm, w, whole):
            return w
    return None


def decide(f, name: str, bio: str, username: str | None) -> tuple[str, str]:
    """Devolve (approve|decline|hold, motivo)."""
    whole = getattr(f, "match", "word") != "contains"
    if f.need_username and not username:
        return ("decline" if f.on_block == "decline" else "hold"), "não tem @ (nome de usuário)"
    hit = match_any(name, _list(f.block_words), whole)
    if hit:
        return ("decline" if f.on_block == "decline" else "hold"), f"o nome tem «{hit}»"
    hit = match_any(bio, _list(f.block_words), whole)
    if hit:
        return ("decline" if f.on_block == "decline" else "hold"), f"a bio tem «{hit}»"
    allow = _list(f.allow_words)
    if allow:
        ok = match_any(name + "\n" + bio, allow, whole)
        if not ok:
            return "hold", "nome e bio sem nenhuma palavra da lista de liberados"
        return "approve", f"tem «{ok}»"
    return ("approve" if f.on_clean == "approve" else "hold"), "nome e bio sem palavras bloqueadas"


async def get_list(db: Database, child_id: int, list_id: int) -> JoinList | None:
    async with db.session() as s:
        jl = await s.get(JoinList, list_id)
    return jl if jl is not None and jl.child_id == child_id else None


async def list_chats(db: Database, jl: JoinList) -> set[int]:
    async with db.session() as s:
        return set(await s.scalars(select(JoinListChat.chat_row_id).where(JoinListChat.list_id == jl.id)))


async def lists_for_chat(db: Database, child_id: int, chat_row_id: int) -> list[JoinList]:
    async with db.session() as s:
        picked = set(await s.scalars(select(JoinListChat.list_id).where(JoinListChat.chat_row_id == chat_row_id)))
        rows = list(await s.scalars(select(JoinList).where(JoinList.child_id == child_id).order_by(JoinList.id)))
    return [j for j in rows if j.enabled and (j.all_chats or j.id in picked)]


def _admin_chats(chats: list[ChildChat]) -> list[ChildChat]:
    return [c for c in chats if c.bot_status in ("administrator", "creator") and not c.partner_of]


# ---------- pedidos de entrada ----------

@router.chat_join_request()
async def on_join_request(req: ChatJoinRequest, bot: Bot, child: ChildBot, db: Database) -> None:
    async with db.session() as s:
        chat = await s.scalar(select(ChildChat).where(ChildChat.child_id == child.id, ChildChat.chat_id == req.chat.id))
    if chat is None or chat.f_join is False:
        return
    lists = await lists_for_chat(db, child.id, chat.id)
    if not lists:
        return
    user = req.from_user
    verdict, why = "approve", ""
    for jl in lists:  # a lista mais rígida vale: recusa > esperar > aprovar
        v, w = decide(jl, user.full_name or "", req.bio or "", user.username)
        if v == "decline":
            verdict, why = v, w + (f" (lista «{jl.name}»)" if len(lists) > 1 else "")
            break
        if v == "hold" and verdict == "approve":
            verdict, why = v, w
        elif verdict == "approve":
            why = w
    try:
        if verdict == "approve":
            await req.approve()
        elif verdict == "decline":
            await req.decline()
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        await send_log(bot, db, child, f"⚠️ Não consegui responder o pedido de entrada de {who(user)} em "
                                       f"{escape(req.chat.title or '')}: {escape(e.message)}")
        return
    if verdict == "decline":  # só as recusas vão para o registro (aprovações seriam mensagens demais)
        bio = escape((req.bio or "")[:200]) or "<i>sem bio</i>"
        await send_log(bot, db, child, f"🚫 <b>Entrada recusada</b>\n\nQuem: {who(user)}\n"
                                       f"Onde: {escape(req.chat.title or '')}\nBio: {bio}\nMotivo: {escape(why)}")
    logger.info("@%s: pedido de %s em %s → %s (%s)", child.username, user.id, req.chat.id, verdict, why)


# ---------- telas ----------

async def screen_lists(child: ChildBot, db: Database) -> Screen:
    async with db.session() as s:
        lists = list(await s.scalars(select(JoinList).where(JoinList.child_id == child.id).order_by(JoinList.id)))
    lines = ["🚪 <b>Entrada por nome e bio</b>\n",
             "Quando o grupo ou canal pede aprovação para entrar, o bot olha o <b>nome</b> e a <b>bio</b> "
             "de quem pediu e aprova ou recusa sozinho.\n",
             "Monte <b>listas</b> (Lista 1, Lista 2…): cada uma tem as palavras, as regras e os grupos onde vale. "
             "Configure uma vez e mande para todos os grupos.\n",
             "Para funcionar: no grupo/canal → Convidar por link → crie um link com <b>Pedir aprovação de "
             "administradores</b> ligado. O bot precisa ser administrador com <b>Adicionar membros</b>.\n"]
    rows = []
    for jl in lists:
        g = "todos os grupos" if jl.all_chats else f"{len(await list_chats(db, jl))} grupo(s)"
        lines.append(f"{'✅' if jl.enabled else '❌'} <b>{escape(jl.name)}</b> · {len(_list(jl.block_words))} "
                     f"bloqueada(s) · {g}")
        rows.append([cbtn(f"{'✅' if jl.enabled else '❌'} {jl.name[:40]}", "jl", "", jl.id)])
    if not lists:
        lines.append("<i>Nenhuma lista ainda. Toque em ➕ Nova lista.</i>")
    return "\n".join(lines)[:4000], kb([cbtn("➕ Nova lista", "joins", "new", style="primary")], *rows,
                                        [cbtn("« Painel", "home")])


async def screen_list(child: ChildBot, db: Database, jl: JoinList) -> Screen:
    i = jl.id
    block, allow = _list(jl.block_words), _list(jl.allow_words)
    chosen = await list_chats(db, jl)
    names = [c.title for c in _admin_chats(await repo.child_chats(db, child.id)) if c.id in chosen]
    where = "🌐 todos os grupos (inclusive os novos)" if jl.all_chats else \
        (", ".join(escape(n) for n in names[:8]) + (f" e mais {len(names) - 8}" if len(names) > 8 else "")
         if names else "❌ nenhum: escolha em 📍 Grupos")
    text = (f"🚪 <b>{escape(jl.name)}</b>\n\n"
            f"Situação: {'Ligada ✅' if jl.enabled else 'Desligada ❌'}\n"
            f"📍 Vale em: {where}\n"
            f"🚫 Palavras bloqueadas (nome ou bio): {len(block)}\n"
            f"✅ Palavras de liberação: {len(allow) or 'nenhuma (todos que passam no bloqueio)'}\n"
            f"🔎 Busca: {'palavra inteira' if jl.match != 'contains' else 'contém o termo'}\n"
            f"Quem tem palavra bloqueada: <b>{'recusar' if jl.on_block == 'decline' else 'deixar para você decidir'}</b>\n"
            f"Quem passa: <b>{'aprovar sozinho' if jl.on_clean == 'approve' else 'deixar para você decidir'}</b>\n"
            f"Exigir @ (nome de usuário): {'✅' if jl.need_username else '❌'}\n\n"
            "<b>Como decide</b>\n"
            "1. Sem @ e com Exigir @ ligado → bloqueado.\n"
            "2. Nome ou bio com palavra bloqueada → bloqueado.\n"
            "3. Se houver palavras de liberação, só aprova quem tiver uma delas; o resto fica esperando você.\n"
            "4. Senão, aprova (ou deixa esperando, se você escolher).\n\n"
            "🔎 <i>Palavra inteira</i>: «vendo» não pega «vivendo». <i>Contém</i>: pega dentro de outras palavras.\n"
            "Ignora acentos e maiúsculas. Se um grupo tiver mais de uma lista, vale a mais rígida. "
            "Só as <b>recusas</b> vão para o 📋 canal de registros.")
    return text, kb([cbtn("⏸ Desligar" if jl.enabled else "▶️ Ligar", "jl", "tog", i)],
                    [cbtn("📍 Grupos " + ("(todos)" if jl.all_chats else f"({len(names)})"), "jld", "", i, style="primary")],
                    [cbtn("➕ Bloquear palavras", "jl", "addb", i), cbtn("➖ Desbloquear", "jl", "remb", i)],
                    [cbtn("➕ Palavras de liberação", "jl", "adda", i), cbtn("➖ Tirar", "jl", "rema", i)],
                    [cbtn("Bloqueado: " + ("🚫 recusar" if jl.on_block == "decline" else "⏳ esperar"), "jl", "onb", i),
                     cbtn("Passou: " + ("✅ aprovar" if jl.on_clean == "approve" else "⏳ esperar"), "jl", "onc", i)],
                    [cbtn(f"{'✅' if jl.need_username else '❌'} Exigir @", "jl", "user", i),
                     cbtn("🔎 Busca: " + ("inteira" if jl.match != "contains" else "contém"), "jl", "match", i)],
                    [cbtn("🔤 Ver listas", "jl", "list", i)],
                    [cbtn("✏️ Nome", "jl", "name", i), cbtn("🗑 Apagar lista", "jl", "kill1", i)],
                    [cbtn("« Listas", "joins")])


async def screen_dests(child: ChildBot, db: Database, jl: JoinList) -> Screen:
    chosen = await list_chats(db, jl)
    chats = _admin_chats(await repo.child_chats(db, child.id))
    text = (f"📍 <b>Grupos</b> · {escape(jl.name)}\n\nEscolha onde esta lista vale. <b>🌐 Todos os grupos</b> "
            "inclui também os que você adicionar depois.")
    rows = [[cbtn(("✅ " if jl.all_chats else "▫️ ") + "🌐 Todos os grupos", "jld", "all", jl.id,
                  style="success" if jl.all_chats else None)]]
    if not jl.all_chats:
        rows += [[cbtn(("✅ " if c.id in chosen else "▫️ ") + ("📢 " if c.type == ChatType.CHANNEL else "👥 ")
                       + (c.title or str(c.chat_id))[:40], "jld", "tog", jl.id, j=c.id)] for c in chats]
    if not chats:
        text += "\n\n<i>O bot ainda não é administrador em nenhum grupo ou canal.</i>"
    return text, kb(*rows, [cbtn("« Voltar", "jl", "", jl.id)])


async def screen_logchat(child: ChildBot, db: Database) -> Screen:
    async with db.session() as s:
        row = await s.get(ChildBot, child.id)
    chats = [c for c in await repo.child_chats(db, child.id) if c.bot_status in ("administrator", "creator")]
    current = next((c.title for c in chats if c.chat_id == row.log_chat_id), None)
    text = ("📋 <b>Canal de registros</b>\n\n"
            "Um canal ou grupo (de preferência só seu e da equipe) onde o bot conta tudo o que fez:\n"
            "• 🔇 silenciados, 🚷 banidos e ❗ expulsos pelas palavras proibidas, com os botões "
            "<b>🔊 Desmutar</b> e <b>♻️ Desbanir</b>\n"
            "• ⚠️ advertências, com <b>🧹 Zerar advertências</b>\n"
            "• 🚪 pedidos de entrada recusados\n"
            "• 🔁 aviso quando o acervo ou uma programação completa a rodada\n\n"
            "Crie o canal, coloque o bot como administrador e escolha abaixo. "
            "Ele não recebe posts das programações.\n\n"
            f"Agora: <b>{escape(current) if current else 'nenhum'}</b>")
    rows = [[cbtn(("✅ " if c.chat_id == row.log_chat_id else "▫️ ") + ("📢 " if c.type == ChatType.CHANNEL else "👥 ")
                  + (c.title or str(c.chat_id))[:40], "logc", "set", c.id)] for c in chats]
    if row.log_chat_id:
        rows.append([cbtn("✖️ Sem canal de registros", "logc", "none")])
    return text, kb(*rows, [cbtn("« Painel", "home")])


@router.callback_query(CP.filter(F.s.in_({"joins", "jl", "jld", "logc"})))
async def on_joins(cb: CallbackQuery, callback_data: CP, state: FSMContext, bot: Bot, child: ChildBot,
                   db: Database) -> None:
    if not await repo.is_child_admin(db, child, cb.from_user.id):
        await cb.answer("Só o dono e os admins do bot usam este painel.", show_alert=True)
        return
    s_, a, i, j = callback_data.s, callback_data.a, callback_data.i, callback_data.j
    await state.clear()
    if s_ == "logc":
        note = None
        if a == "set":
            async with db.session() as s:
                c = await s.get(ChildChat, i)
                row = await s.get(ChildBot, child.id)
                if c and c.child_id == child.id:
                    row.log_chat_id = c.chat_id
                    await s.commit()
            if c:
                try:
                    await bot.send_message(c.chat_id, "📋 Este é o canal de registros do bot. As ações dele aparecem aqui.",
                                           disable_notification=True)
                    note = "Canal de registros definido."
                except (TelegramBadRequest, TelegramForbiddenError) as e:
                    note = f"Salvei, mas não consegui postar lá: {e.message}"
        elif a == "none":
            async with db.session() as s:
                row = await s.get(ChildBot, child.id)
                row.log_chat_id = None
                await s.commit()
            note = "Sem canal de registros."
        await cb.answer(note, show_alert=bool(note and "não consegui" in note))
        return await show(cb, await screen_logchat(child, db))
    if s_ == "joins":
        if a == "new":
            async with db.session() as s:
                n = len(list(await s.scalars(select(JoinList.id).where(JoinList.child_id == child.id))))
                jl = JoinList(child_id=child.id, name=f"Lista {n + 1}", enabled=False)
                s.add(jl)
                await s.commit()
            await cb.answer()
            return await show(cb, await screen_list(child, db, jl))
        await cb.answer()
        return await show(cb, await screen_lists(child, db))
    jl = await get_list(db, child.id, i)
    if jl is None:
        await cb.answer("Lista não encontrada.", show_alert=True)
        return await show(cb, await screen_lists(child, db))

    async def save(**fields):
        async with db.session() as s:
            row = await s.get(JoinList, jl.id)
            for k, v in fields.items():
                setattr(row, k, v)
            await s.commit()

    if s_ == "jld":
        if a == "all":
            await save(all_chats=not jl.all_chats)
        elif a == "tog":
            async with db.session() as s:
                c = await s.get(ChildChat, j)
                if c is None or c.child_id != child.id:
                    await cb.answer("Grupo não encontrado.", show_alert=True)
                    return
                row = await s.scalar(select(JoinListChat).where(JoinListChat.list_id == jl.id,
                                                                JoinListChat.chat_row_id == j))
                if row:
                    await s.delete(row)
                else:
                    s.add(JoinListChat(list_id=jl.id, chat_row_id=j))
                await s.commit()
        await cb.answer()
        return await show(cb, await screen_dests(child, db, await get_list(db, child.id, i)))

    if a == "tog":
        await save(enabled=not jl.enabled)
    elif a == "onb":
        await save(on_block="hold" if jl.on_block == "decline" else "decline")
    elif a == "onc":
        await save(on_clean="hold" if jl.on_clean == "approve" else "approve")
    elif a == "user":
        await save(need_username=not jl.need_username)
    elif a == "match":
        await save(match="contains" if jl.match != "contains" else "word")
    elif a in ("addb", "remb", "adda", "rema"):
        what = "bloqueadas" if a.endswith("b") else "de liberação"
        verb = "Adicionar" if a.startswith("add") else "Tirar"
        return await ask(cb, state, f"join_{a}", f"<b>{verb} palavras {what}</b>\n\nUma por linha ou separadas por "
                         "vírgula. Ex.: <code>promo, vip grátis, 18+</code>"
                         + ("\nEnvie <code>*</code> para limpar a lista." if verb == "Tirar" else ""),
                         cbtn("❌ Cancelar", "jl", "", i), list_id=i)
    elif a == "name":
        return await ask(cb, state, "join_name", "✏️ <b>Nome da lista</b>\n\nEx.: <code>Grupos de games</code>.",
                         cbtn("❌ Cancelar", "jl", "", i), list_id=i)
    elif a == "list":
        body = ("<b>🚫 Bloqueadas</b>\n" + ("\n".join(f"• {escape(w)}" for w in _list(jl.block_words)) or "<i>nenhuma</i>")
                + "\n\n<b>✅ Liberação</b>\n" + ("\n".join(f"• {escape(w)}" for w in _list(jl.allow_words)) or "<i>nenhuma</i>"))
        await cb.answer()
        return await show(cb, (f"🔤 <b>{escape(jl.name)}</b>\n\n{body}"[:4000], kb([cbtn("« Voltar", "jl", "", i)])))
    elif a == "kill1":
        await cb.answer()
        return await show(cb, (f"🗑 <b>Apagar «{escape(jl.name)}»?</b>\n\nAs regras dela deixam de valer em todos os grupos.",
                               kb([cbtn("🗑 Sim, apagar", "jl", "kill2", i, style="danger"), cbtn("« Voltar", "jl", "", i)])))
    elif a == "kill2":
        async with db.session() as s:
            await s.execute(delete(JoinListChat).where(JoinListChat.list_id == jl.id))
            await s.execute(delete(JoinList).where(JoinList.id == jl.id))
            await s.commit()
        await cb.answer("Lista apagada.")
        return await show(cb, await screen_lists(child, db))
    await cb.answer()
    await show(cb, await screen_list(child, db, await get_list(db, child.id, i)))


async def handle_input(kind: str, data: dict, message: Message, child: ChildBot, db: Database) -> Screen | str:
    jl = await get_list(db, child.id, data.get("list_id", 0))
    if jl is None:
        return "Lista não encontrada."
    raw = (message.text or "").strip()
    if kind == "join_name":
        if not raw:
            return "Envie o nome ou /cancelar."
        async with db.session() as s:
            row = await s.get(JoinList, jl.id)
            row.name = raw[:60]
            await s.commit()
        return await screen_list(child, db, await get_list(db, child.id, jl.id))
    entries = [w.strip() for w in re.split(r"[\n,]+", raw) if w.strip()]
    field = "block_words" if kind.endswith("b") else "allow_words"
    words = _list(getattr(jl, field))
    if kind.startswith("join_add"):
        known = {normalize(w) for w in words}
        words += [w for w in entries if normalize(w) not in known]
    elif raw == "*":
        words = []
    else:
        drop = {normalize(w) for w in entries}
        words = [w for w in words if normalize(w) not in drop]
    async with db.session() as s:
        row = await s.get(JoinList, jl.id)
        setattr(row, field, "\n".join(words))
        await s.commit()
    return await screen_list(child, db, await get_list(db, child.id, jl.id))
