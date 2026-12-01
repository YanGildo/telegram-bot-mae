"""Montar e enviar posts: texto, mídias (foto, vídeo, álbum) e botões de link."""

import html
import json
import random
import re

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup, InputMediaDocument, InputMediaPhoto,
                           InputMediaVideo)

BUTTONS_ONLY_TEXT = "⠀"  # invisível: mensagem que só leva os botões embaixo de um álbum
TAG_RE = re.compile(r"<[^>]+>")
CUSTOM_EMOJI_RE = re.compile(r'<tg-emoji emoji-id="\d+">(.*?)</tg-emoji>', re.S)
URL_RE = re.compile(r"^(https?://|tg://)\S+$", re.I)


def plain_len(text_html: str) -> int:
    return len(html.unescape(TAG_RE.sub("", text_html or "")))


def strip_custom_emoji(text_html: str) -> str:
    return CUSTOM_EMOJI_RE.sub(r"\1", text_html or "")


# ---------- botões ----------

def normalize_url(raw: str) -> str | None:
    raw = raw.strip()
    if raw.startswith("@") and len(raw) > 1:
        raw = "https://t.me/" + raw[1:]
    elif re.match(r"^(t\.me|telegram\.me)/", raw, re.I) or re.match(r"^[\w-]+\.[a-z]{2,}(/|$)", raw, re.I):
        raw = "https://" + raw
    return raw if URL_RE.match(raw) else None


COLORS = {"verde": "success", "vermelho": "danger", "azul": "primary",
          "green": "success", "red": "danger", "blue": "primary"}
COLOR_NAME = {"success": "verde", "danger": "vermelho", "primary": "azul"}
EMOJI_TOKEN = re.compile(r"\[e:(\d+)\]")


def button_source(message) -> str:
    """Texto dos botões como a pessoa mandou, com o emoji premium virando [e:ID] (vira o ícone do botão)."""
    from html import unescape
    html = getattr(message, "html_text", None) or getattr(message, "text", None) or ""
    html = re.sub(r'<tg-emoji emoji-id="(\d+)">.*?</tg-emoji>', r"[e:\1]", html, flags=re.S)
    return unescape(re.sub(r"<[^>]+>", "", html))


def parse_buttons(text: str) -> tuple[list[list[tuple[str, str, str | None, str | None]]], list[str]]:
    """'Texto - link' por linha; vários na mesma linha separados por | ou &&.
    Opcional no fim: '- verde', '- vermelho' ou '- azul'. Emoji premium no texto vira o ícone do botão."""
    rows, errors = [], []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        row = []
        for part in re.split(r"\s*(?:\||&&)\s*", line):
            if " - " not in part:
                errors.append(part)
                continue
            style = None
            head, last = part.rsplit(" - ", 1)
            if last.strip().lower() in COLORS and " - " in head:
                style, part = COLORS[last.strip().lower()], head
            label, link = part.rsplit(" - ", 1)
            icons = EMOJI_TOKEN.findall(label)
            label = re.sub(r"\s{2,}", " ", EMOJI_TOKEN.sub("", label)).strip()
            link = normalize_url(link)
            if not label or not link:
                errors.append(part)
                continue
            row.append((label[:64], link, style, icons[0] if icons else None))
        if row:
            rows.append(row[:4])
    return rows[:10], errors


def buttons_text(rows) -> str:
    def one(b):
        t, u, st, ic = (tuple(b) + (None, None))[:4]
        return (f"[e:{ic}] " if ic else "") + f"{t} - {u}" + (f" - {COLOR_NAME[st]}" if st else "")
    return "\n".join(" | ".join(one(b) for b in row) for row in rows)


def buttons_markup(stored: str, premium: bool = True) -> InlineKeyboardMarkup | None:
    rows, _ = parse_buttons(stored)
    if not rows:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=t, url=u, style=st, icon_custom_emoji_id=ic if premium else None) for t, u, st, ic in row] for row in rows])


def strip_button_icons(markup):
    """Sem ícone premium (quando o Telegram recusa): mantém texto, link e cor."""
    if markup is None:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[b.model_copy(update={"icon_custom_emoji_id": None}) for b in row]
                                                 for row in markup.inline_keyboard])


BUTTONS_HELP = ("Um por linha: <code>Texto - link</code>. Dois na mesma linha: separe com <code>|</code>.\n"
                "🎨 Cor (opcional, no fim): <code>- verde</code>, <code>- vermelho</code> ou <code>- azul</code>.\n"
                "⭐ Emoji premium: coloque no texto do botão; ele vira o ícone do botão "
                "(aparece se a conta que criou o bot tiver Premium).\n"
                "Exemplo:\n<code>Entrar - https://t.me/seugrupo - verde | Site - seusite.com</code>")


# ---------- mídias ----------

def load_media(raw: str) -> list[dict]:
    try:
        data = json.loads(raw or "[]")
        return [m for m in data if m.get("t") in ("photo", "video", "doc") and m.get("f")]
    except ValueError:
        return []


def media_from_message(message) -> dict | None:
    """Guarda a referência do arquivo do Telegram. Reenviar pela referência não recomprime nada:
    sai exatamente o mesmo arquivo (foto na maior resolução, vídeo e arquivo originais)."""
    if message.photo:
        p = message.photo[-1]
        return {"t": "photo", "f": p.file_id, "u": p.file_unique_id}
    if message.video:
        return {"t": "video", "f": message.video.file_id, "u": message.video.file_unique_id}
    if message.document:  # foto/vídeo mandado como arquivo: qualidade original, sem compressão
        return {"t": "doc", "f": message.document.file_id, "u": message.document.file_unique_id}
    return None


def unique_ids(media: list[dict]) -> set[str]:
    return {m["u"] for m in media if m.get("u")}


def media_summary(media: list[dict]) -> str:
    if not media:
        return "sem mídia"
    if len(media) > 1:
        return f"álbum com {len(media)}"
    return {"photo": "foto", "video": "vídeo", "doc": "arquivo"}[media[0]["t"]]


def media_icon(media: list[dict]) -> str:
    if len(media) > 1:
        return "📚"
    if media and media[0]["t"] == "video":
        return "🎬"
    if media and media[0]["t"] == "doc":
        return "📎"
    return "🖼"


def random_text(raw: str) -> str:
    options = [t.strip() for t in re.split(r"\n-{3,}\n", raw or "") if t.strip()]
    return random.choice(options) if options else ""


# ---------- enviar ----------

async def send_post(bot: Bot, chat_id: int, text_html: str, media: list[dict],
                    markup: InlineKeyboardMarkup | None, caption_above: bool = False,
                    preview: bool = True, preview_url: str | None = None) -> list[int]:
    """Envia o post e devolve os ids das mensagens. Se o Telegram recusar o emoji premium, manda o comum.
    preview=False tira a prévia do link; preview_url escolhe qual link vira prévia."""
    lp = {"is_disabled": True} if not preview else ({"url": preview_url} if preview_url else None)
    try:
        return await _send(bot, chat_id, text_html, media, markup, caption_above, lp)
    except TelegramBadRequest:
        plain = strip_custom_emoji(text_html)
        bare = strip_button_icons(markup)
        if plain == text_html and (markup is None or bare == markup):
            raise
        return await _send(bot, chat_id, plain, media, bare, caption_above, lp)


async def _send(bot: Bot, chat_id: int, text: str, media: list[dict], markup, above: bool, lp=None) -> list[int]:
    text = text or ""
    if not media:
        if not text.strip():
            raise ValueError("post vazio")
        m = await bot.send_message(chat_id, text, reply_markup=markup, link_preview_options=lp)
        return [m.message_id]
    long_text = plain_len(text) > 1024  # legenda grande demais: mídia primeiro, texto depois
    caption = None if long_text or not text.strip() else text
    ids: list[int] = []
    if len(media) == 1:
        m0 = media[0]
        if m0["t"] == "doc":
            msg = await bot.send_document(chat_id, m0["f"], caption=caption, reply_markup=None if long_text else markup)
        else:
            send = bot.send_photo if m0["t"] == "photo" else bot.send_video
            msg = await send(chat_id, m0["f"], caption=caption, show_caption_above_media=above if caption else None,
                             reply_markup=None if long_text else markup)
        ids.append(msg.message_id)
    else:
        # o Telegram não mistura arquivo com foto/vídeo no mesmo álbum: separa em dois se precisar
        docs = [m for m in media[:10] if m["t"] == "doc"]
        visual = [m for m in media[:10] if m["t"] != "doc"]
        first = True
        for group in (visual, docs):
            if not group:
                continue
            items = []
            for m in group:
                c = caption if first else None
                first = False
                if m["t"] == "doc":
                    items.append(InputMediaDocument(media=m["f"], caption=c))
                    continue
                kw = {"caption": c, "show_caption_above_media": above if c else None}
                items.append(InputMediaPhoto(media=m["f"], **kw) if m["t"] == "photo" else InputMediaVideo(media=m["f"], **kw))
            if len(items) == 1:  # sobrou um só: manda sozinho
                single = group[0]
                one = await _send(bot, chat_id, items[0].caption or "", [single], None, above, lp)
                ids += one
            else:
                msgs = await bot.send_media_group(chat_id, items)
                ids += [x.message_id for x in msgs]
    if long_text:
        m = await bot.send_message(chat_id, text, reply_markup=markup, link_preview_options=lp)
        ids.append(m.message_id)
    elif len(media) > 1 and markup is not None:
        m = await bot.send_message(chat_id, BUTTONS_ONLY_TEXT, reply_markup=markup)  # álbum não aceita botões
        ids.append(m.message_id)
    return ids
