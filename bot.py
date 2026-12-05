import os import re import json import uuid import random import 
shutil import sqlite3 import asyncio import logging import time 
import subprocess from html import escape import aiohttp import 
yt_dlp from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, 
    ReactionTypeEmoji,
) from telegram.constants import ParseMode from telegram.ext import 
(
    ApplicationBuilder, CommandHandler, MessageHandler, 
    CallbackQueryHandler, ContextTypes, filters,
) BOT_TOKEN = os.environ["BOT_TOKEN"] MAX_SIZE_MB = 49 # Telegram 
bot file limit is about 50 MB MAX_PARALLEL = 20 # Max number of 
jobs running at the same time DOWNLOAD_DIR = "downloads" CACHE_DB = 
"cache.db" # Remembers Telegram file IDs across restarts 
UPDATE_EVERY = 1.5 # Seconds between progress message updates
# Sad / negative reactions (all of these are allowed by Telegram)
SAD_REACTIONS = ["😢", "😭", "💔", "👎", "🤡", 
"🥱", "🤨", "😐", "🥴",
                 "🙈", "🤷", "😨", "🤬", "💩", 
                 "😡"]
# Button colours (Telegram button styles): primary = blue, success 
# = green, danger = red, None = default grey
VIDEO_STYLE = "primary" # video quality buttons AUDIO_STYLE = 
"success" # audio buttons CANCEL_STYLE = "danger" # cancel buttons 
(if you add any) SEP = 
"❃──────✧❃✦❃✧──────❃" 
logging.basicConfig(level=logging.INFO) semaphore = 
asyncio.Semaphore(MAX_PARALLEL) pending = {}
# ---------- Storage cleanup ----------
def wipe(folder): """Delete a job folder (video, audio, temp files, 
    everything inside).""" shutil.rmtree(folder, 
    ignore_errors=True)
async def cleaner(max_age=2 * 3600, every=1800): """Safety net: 
    remove leftover job folders older than 2 hours.""" while True:
        await asyncio.sleep(every) try: now = time.time() for name 
            in os.listdir(DOWNLOAD_DIR):
                path = os.path.join(DOWNLOAD_DIR, name) if now - 
                os.path.getmtime(path) > max_age:
                    wipe(path) except Exception: 
            logging.exception("cleaner failed")
async def post_init(app): asyncio.create_task(cleaner())
# ---------- Cache (Telegram file IDs) ----------
def db_init(): con = sqlite3.connect(CACHE_DB) con.execute( "CREATE 
        TABLE IF NOT EXISTS cache (" "cache_key TEXT PRIMARY KEY, 
        kind TEXT, file_id TEXT)"
    ) con.commit() con.close() def cache_get(cache_key): con = 
    sqlite3.connect(CACHE_DB) row = con.execute(
        "SELECT kind, file_id FROM cache WHERE cache_key = ?", 
        (cache_key,)
    ).fetchone() con.close() return row def cache_put(cache_key, 
kind, file_id):
    con = sqlite3.connect(CACHE_DB) con.execute( "INSERT OR REPLACE 
        INTO cache (cache_key, kind, file_id) VALUES (?, ?, ?)", 
        (cache_key, kind, file_id),
    ) con.commit() con.close()
# ---------- Helpers ----------
def b(text: str) -> str: """Wrap text in bold HTML.""" return 
    f"<b>{escape(text)}</b>"
def bar(percent: float) -> str: """12-block red progress bar.""" 
    percent = max(0, min(100, percent)) filled = int(percent / 100 
    * 12) return "🟥" * filled + "⬛" * (12 - filled)
async def react_random(message): """Put a random sad reaction on 
    the user's message.""" try:
        await message.set_reaction( 
            [ReactionTypeEmoji(random.choice(SAD_REACTIONS))])
    except Exception: logging.exception("reaction failed") def 
make_button(label, data, style=None):
    """Inline button with an optional Telegram colour style.""" if 
    not style:
        return InlineKeyboardButton(label, callback_data=data) try:
        # Newer python-telegram-bot versions support `style` 
        # directly
        return InlineKeyboardButton(label, callback_data=data, 
        style=style)
    except TypeError:
        # Older versions: send the field through api_kwargs
        return InlineKeyboardButton( label, callback_data=data, 
            api_kwargs={"style": style})
class Stage: """One separate progress message per stage (same look 
    as the video). The message is deleted when the stage ends.""" 
    def __init__(self, bot, chat_id, title, status, fake=False):
        self.bot = bot self.chat_id = chat_id self.title = title 
        self.status = status self.fake = fake # fake = slowly 
        moving bar (for unknown duration) self.percent = 0.0 
        self.msg = None self.task = None self.running = False 
        self.last = ""
    def text(self): return ( f"<b>⁝ {escape(self.title)} 
            ⁝</b>\n" f"{SEP}\n" f"{bar(self.percent)}\n" f"⚡ 
            {self.percent:.0f}%\n" 
            f"<i>{escape(self.status)}</i>\n" f"{SEP}"
        ) async def begin(self): self.percent = 0.0 self.msg = 
        await self.bot.send_message(
            self.chat_id, self.text(), parse_mode=ParseMode.HTML) 
        self.last = self.text() self.running = True self.task = 
        asyncio.create_task(self._loop())
    async def _loop(self): while self.running: await 
            asyncio.sleep(UPDATE_EVERY) if self.fake:
                self.percent += (90 - self.percent) * 0.2 await 
            self._render()
    async def _render(self): text = self.text() if text != 
        self.last and self.msg:
            try: await self.msg.edit_text(text, 
                parse_mode=ParseMode.HTML) self.last = text
            except Exception: pass async def end(self):
        # Show 100% first, then delete the message
        self.running = False if self.task: self.task.cancel() 
        self.percent = 100 await self._render() await 
        asyncio.sleep(0.5) try:
            await self.msg.delete() except Exception: pass async 
    def abort(self):
        self.running = False if self.task: self.task.cancel() try: 
            if self.msg:
                await self.msg.delete() except Exception: pass 
async def start(update: Update, context: 
ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text( b("Hello! Send me any video or 
        audio link and I will download it for you.") + "\n\n" + 
        b("Supported: YouTube, Facebook, Instagram, TikTok, 
        Twitter/X, "
            "Reddit, SoundCloud and many more sites."), 
        parse_mode=ParseMode.HTML,
    ) def get_info(url: str): opts = {"quiet": True, "noplaylist": 
    True, "socket_timeout": 30} with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False) def 
pick_qualities(info: dict):
    duration = info.get("duration") or 0 by_height = {} for f in 
    info.get("formats", []):
        h = f.get("height") if not h or f.get("vcodec") in (None, 
        "none"):
            continue size = f.get("filesize") or 
        f.get("filesize_approx") if not size and f.get("tbr") and 
        duration:
            size = f["tbr"] * 1000 / 8 * duration if 
        f.get("acodec") in (None, "none") and duration:
            size = (size or 0) + 128 * 1000 / 8 * duration if h not 
        in by_height or (size or 0) > (by_height[h] or 0):
            by_height[h] = size heights = sorted(by_height.keys(), 
    reverse=True) if not heights:
        return [] if len(heights) >= 3: chosen = [heights[0], 
        heights[len(heights) // 2], heights[-1]]
    else: chosen = heights return [(h, by_height[h]) for h in 
    chosen]
def fmt_mb(size): if not size: return "?" return f"{size / 1024 / 
    1024:.1f} MB"
# ---------- Message handlers ----------
async def handle_other(update: Update, context: 
ContextTypes.DEFAULT_TYPE):
    """Photos, stickers, voice, etc. -> random sad reaction.""" if 
    update.message:
        await react_random(update.message) async def 
handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message text = (message.text or "").strip()
    # Not a link -> random sad reaction only
    if not text.startswith(("http://", "https://")): await 
        react_random(message) return
    chat_id = message.chat_id bot = context.bot
    # Progress message while the link is being checked
    stage = Stage(bot, chat_id, "CHECKING URL", "🔗 Reading 
                  your link, please wait...", fake=True)
    await stage.begin() try: info = await 
        asyncio.to_thread(get_info, text)
    except Exception: logging.exception("info failed") await 
        stage.abort() await react_random(message) # bad link -> 
        reaction return
    await stage.end() key = uuid.uuid4().hex[:10] qualities = 
    pick_qualities(info)
    # video_id + extractor make the cache key unique per video
    video_id = f"{info.get('extractor_key', 'x')}:{info.get('id', 
    text)}" pending[key] = {
        "url": text, "heights": [h for h, _ in qualities], 
        "video_id": video_id, "user_msg_id": message.message_id, # 
        the link message, deleted later
    }
    rows = [] for i, (h, size) in enumerate(qualities): label = 
        f"📥 {h}p - {fmt_mb(size)}" if size and size > 
        MAX_SIZE_MB * 1024 * 1024:
            label += " (will compress)" 
        rows.append([make_button(label, f"v{i}|{key}", 
        VIDEO_STYLE)])
    rows.append([make_button("📥 Audio (MP3)", f"a|{key}", 
    AUDIO_STYLE)]) title = (info.get("title") or "")[:80] await 
    bot.send_message(
        chat_id, b(title) + "\n\n" + b("Choose a quality:"), 
        parse_mode=ParseMode.HTML, 
        reply_markup=InlineKeyboardMarkup(rows),
    )
# ---------- Download (with progress) ----------
def run_download(url, mode, height, folder, stage: Stage, loop): 
    outtmpl = os.path.join(folder, "%(title).80s.%(ext)s") def 
    hook(d):
        if d["status"] == "downloading": total = 
            d.get("total_bytes") or d.get("total_bytes_estimate") 
            if total:
                stage.percent = d["downloaded_bytes"] * 100 / total 
    opts = {
        "outtmpl": outtmpl, "noplaylist": True, "quiet": True, 
        "socket_timeout": 30, "progress_hooks": [hook],
    }
    if mode == "a": opts.update({ "format": "bestaudio/best", 
            "postprocessors": [{
                "key": "FFmpegExtractAudio", "preferredcodec": 
                "mp3", "preferredquality": "192",
            }],
        })
    else: opts.update({ "format": 
            f"bestvideo[height<={height}]+bestaudio/best[height<={height}]/best", 
            "merge_output_format": "mp4",
        })
    with yt_dlp.YoutubeDL(opts) as ydl: ydl.download([url]) files = 
    [os.path.join(folder, f) for f in os.listdir(folder)] return 
    files[0] if files else None
# ---------- Compress (with progress) ----------
def run_compress(src, dst, target_mb, stage: Stage): probe = 
    subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", 
        "format=duration",
         "-of", "json", src], capture_output=True, text=True, 
        check=True,
    ) duration = 
    float(json.loads(probe.stdout)["format"]["duration"]) 
    audio_kbps = 96 video_kbps = max(int(target_mb * 8 * 1024 / 
    duration) - audio_kbps, 100) proc = subprocess.Popen(
        ["ffmpeg", "-y", "-i", src, "-c:v", "libx264", "-b:v", 
         f"{video_kbps}k", "-maxrate", f"{video_kbps}k", 
         "-bufsize", f"{video_kbps * 2}k", "-preset", "veryfast", 
         "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-movflags", 
         "+faststart", "-progress", "pipe:1", "-nostats", dst],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, 
        text=True,
    ) for line in proc.stdout: m = re.match(r"out_time_ms=(\d+)", 
        line.strip()) if m and duration:
            done = int(m.group(1)) / 1_000_000 stage.percent = done 
            * 100 / duration
    proc.wait() if proc.returncode != 0: raise RuntimeError("ffmpeg 
        failed")
# ---------- Upload (with progress) ----------
async def upload_file(path, chat_id, stage: Stage, as_audio: bool): 
    """Streams the file to the Bot API, measures progress, returns 
    the file_id.""" total = os.path.getsize(path) sent = 0 async 
    def reader():
        nonlocal sent with open(path, "rb") as f: while True: chunk 
                = f.read(256 * 1024) if not chunk:
                    break sent += len(chunk) stage.percent = sent * 
                100 / total yield chunk
    method = "sendAudio" if as_audio else "sendVideo" field = 
    "audio" if as_audio else "video" form = aiohttp.FormData() 
    form.add_field("chat_id", str(chat_id)) if not as_audio:
        form.add_field("supports_streaming", "true") 
    form.add_field(field, reader(), 
    filename=os.path.basename(path),
                   content_type="application/octet-stream") url = 
    f"https://api.telegram.org/bot{BOT_TOKEN}/{method}" timeout = 
    aiohttp.ClientTimeout(total=1800) async with 
    aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, data=form) as resp: result = 
            await resp.json() if not result.get("ok"):
                raise RuntimeError(result) msg = result["result"] 
            media = msg.get(field) or {} return 
            media.get("file_id")
# ---------- Button handler ----------
async def button(update: Update, context: 
ContextTypes.DEFAULT_TYPE):
    q = update.callback_query await q.answer() mode, key = 
    q.data.split("|") data = pending.get(key) if not data:
        await q.edit_message_text( b("This request has expired. 
            Please send the link again."), 
            parse_mode=ParseMode.HTML)
        return height = None if mode.startswith("v"): height = 
        data["heights"][int(mode[1:])] mode = "v"
    chat_id = q.message.chat_id bot = context.bot
    # Delete the quality selection message
    try: await q.message.delete() except Exception: pass
    # Delete the link the user sent
    try: await bot.delete_message(chat_id, data["user_msg_id"]) 
    except Exception:
        logging.exception("could not delete the user's link 
        message")
    # Cache check: same video + same quality was sent before
    cache_key = f"{data['video_id']}|{mode}|{height}" cached = 
    cache_get(cache_key) if cached:
        kind, file_id = cached try: if kind == "audio": await 
                bot.send_audio(chat_id, file_id)
            else: await bot.send_video(chat_id, file_id, 
                supports_streaming=True)
            pending.pop(key, None) return except Exception: 
            logging.exception("cached send failed, downloading 
            again")
    folder = os.path.join(DOWNLOAD_DIR, uuid.uuid4().hex) 
    os.makedirs(folder, exist_ok=True) current = None try:
        async with semaphore:
            # Stage 1: download
            current = Stage(bot, chat_id, "DOWNLOADING", "📥 
                            Grabbing your file...")
            await current.begin() path = await asyncio.to_thread( 
                run_download, data["url"], mode, height, folder, 
                current, asyncio.get_running_loop())
            await current.end() current = None if not path or not 
            os.path.exists(path):
                await bot.send_message( chat_id, b("❌ Download 
                    failed."), parse_mode=ParseMode.HTML)
                return
            # Stage 2: compress (only if needed)
            if mode != "a" and os.path.getsize(path) > MAX_SIZE_MB 
            * 1024 * 1024:
                current = Stage(bot, chat_id, "COMPRESSING", 
                                "🗜 Shrinking it to fit 
                                Telegram...")
                await current.begin() small = os.path.join(folder, 
                "compressed.mp4") await asyncio.to_thread(
                    run_compress, path, small, MAX_SIZE_MB - 2, 
                    current)
                await current.end() current = None os.remove(path) 
                path = small
            # Stage 3: upload (the video stays in the chat, never 
            # deleted)
            current = Stage(bot, chat_id, "UPLOADING", "📤 
                            Sending it to your chat...")
            await current.begin() is_audio = path.endswith(".mp3") 
            file_id = await upload_file(path, chat_id, current, 
            is_audio) await current.end() current = None
            # Upload finished -> remove the video/audio from 
            # storage right now
            wipe(folder) if file_id: cache_put(cache_key, "audio" 
                if is_audio else "video", file_id)
    except Exception: logging.exception("failed") if current: await 
            current.abort()
        await bot.send_message( chat_id, b("❌ Something went 
            wrong. Please try another link."), 
            parse_mode=ParseMode.HTML,
        ) finally: pending.pop(key, None)
        # Whatever happened (success, error, failed download), 
        # nothing stays on the server. The chat message itself is 
        # never touched.
        wipe(folder) def main():
    # Start clean: remove anything left over from a crash or 
    # restart
    wipe(DOWNLOAD_DIR) os.makedirs(DOWNLOAD_DIR, exist_ok=True) 
    db_init() app = 
    (ApplicationBuilder().token(BOT_TOKEN).concurrent_updates(True)
           .post_init(post_init).build()) 
    app.add_handler(CommandHandler("start", start)) 
    app.add_handler(CallbackQueryHandler(button)) 
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, 
    handle_link))
    # Photos, stickers, voice, files... -> random sad reaction
    app.add_handler(MessageHandler( ~filters.TEXT & 
        ~filters.COMMAND & ~filters.StatusUpdate.ALL, 
        handle_other))
    app.run_polling() if __name__ == "__main__":
    main()
