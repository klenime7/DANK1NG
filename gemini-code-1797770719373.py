"""
音樂播放功能

指令：
    /connect    加入指定語音房
    /play       播放音樂（不填連結時：暫停中會繼續播放，否則播放清單第 0 首）
    /pause      暫停播放音樂
    /next       播放下一首音樂
    /add        加入音樂到播放清單中
    /musiclist  顯示目前的播放清單（編號從 0 開始：0, 1, 2, ...）
    /delmusic   從播放清單刪除指定編號的音樂（使用 0, 1, 2, ...）
    /disconnect 離開語音房
"""

import asyncio  # 非同步事件迴圈與背景執行緒工具（如 asyncio.to_thread）
import logging  # 系統日誌記錄模組
import tempfile  # 取得作業系統暫存目錄路徑
import time  # 提供重試刪除檔案時的短暫延遲
import urllib.parse  # 對搜尋關鍵字進行 URL 編碼
import uuid  # 產生唯一識別碼，避免暫存檔名互相覆蓋
from pathlib import Path  # 物件導向的檔案路徑處理工具

import discord  # discord.py 核心套件
import yt_dlp  # 解析與下載 YouTube 等平台音訊的套件
from discord import app_commands  # Discord 斜線指令（Slash Commands）模組
from discord.ext import commands  # Discord Bot 與 Cog 架構模組

# 取得以目前模組名稱命名的日誌記錄器
logger = logging.getLogger(__name__)

# 暫存音訊資料夾（位於系統暫存目錄下的 discord_music_cache）
TEMP_DIR = Path(tempfile.gettempdir()) / "discord_music_cache"

# yt-dlp 共用基礎設定
YDL_BASE_OPTIONS = {
    "noplaylist": True,  # 遇到播放清單連結時僅處理單一影片，避免一次解析整份清單
    "quiet": True,  # 關閉標準輸出訊息
    "noprogress": True,  # 關閉下載進度條輸出
    "js_runtimes": {"node": {}},  # 指定使用 Node.js 作為 JavaScript 執行環境以解析來源
}

# FFmpeg 只讀本機暫存檔，完全不連網，不需要 -reconnect 或 HTTP headers
FFMPEG_OPTIONS = {
    "options": "-vn",  # -vn 表示忽略視訊軌，僅解碼音訊軌
}


def _safe_unlink(filepath: Path) -> bool:
    """安全刪除暫存檔；在 Windows 上若檔案剛被 FFmpeg 釋放會有短暫鎖定，重試幾次即可"""
    for attempt in range(5):
        try:
            # missing_ok=True 表示檔案若已不存在也不會拋出 FileNotFoundError
            filepath.unlink(missing_ok=True)
            return True
        except PermissionError:
            # 檔案仍被其他行程（如 FFmpeg）佔用時，等待 0.1 秒後重試（最多等待 4 次）
            if attempt < 4:
                time.sleep(0.1)
        except OSError as exc:
            # 其他作業系統層級錯誤（例如權限不足或路徑異常），記錄警告後放棄
            logger.warning("Failed to delete temp audio %s: %s", filepath, exc)
            return False
    logger.warning("Temp audio still locked after retries: %s", filepath)
    return False


class TempFileAudio(discord.FFmpegPCMAudio):
    """播放本機暫存音訊檔，等 FFmpeg 結束後自動刪除暫存檔"""

    def __init__(self, filepath: Path | str, **kwargs) -> None:
        self.filepath = Path(filepath)  # 記錄要播放與清理的本機暫存檔路徑
        self._deleted = False  # 避免 cleanup 被重複呼叫時重複刪除檔案
        super().__init__(str(self.filepath), **kwargs)

    def cleanup(self) -> None:
        # 先讓父類別終止 FFmpeg 行程並等待釋放檔案控制代碼，再刪除暫存檔
        super().cleanup()
        if not self._deleted:
            if _safe_unlink(self.filepath):
                self._deleted = True


def _reject_live(info: dict, *, incomplete: bool = False) -> str | None:
    """yt-dlp 的 match_filter 回呼函式，用來阻擋下載進行中的直播串流"""
    if info.get("is_live"):
        return "不支援播放進行中的直播"
    return None


def _pick_valid_entry(info: dict | None) -> dict | None:
    """從 yt-dlp 搜尋結果中挑出第一筆有效的影片（排除空結果與 /browse/ 藝人頁）"""
    if not info:
        return None
    entries = info.get("entries")
    # 若沒有 entries 欄位，代表 info 本身就是單一影片物件
    if entries is None:
        return info

    for entry in entries:
        if not entry:
            continue
        entry_url = entry.get("url") or ""
        entry_id = str(entry.get("id") or "")
        # 排除 YouTube Music 的藝人/專輯瀏覽頁（無法直接當作音訊播放）
        if "/browse/" in entry_url:
            continue
        # 確認為有效影片網址，或具備標準 11 碼 YouTube 影片 ID
        if "watch?v=" in entry_url or len(entry_id) == 11:
            return entry
    return None


def resolve_track(query: str) -> dict[str, str]:
    """解析網址或關鍵字，只取歌名與網頁連結（不下載檔案，給 /add 與搜尋共用）"""
    query = query.strip()
    if not query:
        raise ValueError("請輸入音樂網址或歌名")

    # 情境 1：使用者輸入的是完整網址
    if query.startswith(("http://", "https://")):
        opts = {
            **YDL_BASE_OPTIONS,
            "extract_flat": "in_playlist",  # 若遇清單僅作扁平提取，加快解析速度
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(query, download=False)

        entry = _pick_valid_entry(info)
        if not entry:
            raise ValueError("找不到符合的影片")
        if entry.get("is_live"):
            raise ValueError("不支援播放進行中的直播")

        # 優先取 webpage_url；若無則透過 11 碼影片 ID 組出標準 YouTube 網址，再退回 url 或原輸入
        entry_id = str(entry.get("id") or "")
        webpage_url = (
            entry.get("webpage_url")
            or (f"https://www.youtube.com/watch?v={entry_id}" if len(entry_id) == 11 else None)
            or entry.get("url")
            or query
        )
        return {
            "title": entry.get("title") or "未知曲目",
            "webpage_url": webpage_url,
        }

    # 情境 2：關鍵字搜尋
    # YouTube 一般搜尋有時對部分關鍵字（例如「偷偷愛」）會回傳空清單，
    # 找不到時自動改用 YouTube Music 搜尋（#songs / #videos）作為備援
    encoded = urllib.parse.quote(query)
    candidates = (
        f"ytsearch1:{query}",
        f"https://music.youtube.com/search?q={encoded}#songs",
        f"https://music.youtube.com/search?q={encoded}#videos",
    )
    search_opts = {
        **YDL_BASE_OPTIONS,
        "extract_flat": "in_playlist",
        "playlistend": 5,  # 每個來源最多檢查前 5 筆結果
    }
    with yt_dlp.YoutubeDL(search_opts) as ydl:
        for target in candidates:
            try:
                info = ydl.extract_info(target, download=False)
            except Exception as exc:
                # 單一搜尋來源失敗時記錄除錯訊息，繼續嘗試下一個備援來源
                logger.debug("Search candidate %s failed: %s", target, exc)
                continue

            entry = _pick_valid_entry(info)
            if entry:
                entry_id = str(entry.get("id") or "")
                webpage_url = (
                    f"https://www.youtube.com/watch?v={entry_id}"
                    if len(entry_id) == 11
                    else entry.get("webpage_url") or entry.get("url")
                )
                if webpage_url:
                    return {
                        "title": entry.get("title") or "未知曲目",
                        "webpage_url": webpage_url,
                    }

    raise ValueError(f"找不到符合「{query}」的音樂")


def download_audio(query: str) -> dict:
    """由 yt-dlp 將純音訊下載到系統暫存資料夾，回傳本機檔案路徑與歌曲資訊"""
    query = query.strip()
    if not query:
        raise ValueError("請輸入音樂網址或歌名")

    # 若輸入為關鍵字而非網址，先呼叫 resolve_track 轉換成實際影片網址
    target_url = query
    if not query.startswith(("http://", "https://")):
        resolved = resolve_track(query)
        target_url = resolved["webpage_url"]

    # 確保暫存資料夾存在
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    # 加上隨機 UUID 前綴，避免多伺服器同時播放同一首歌時發生檔名衝突
    unique_prefix = uuid.uuid4().hex
    dl_opts = {
        **YDL_BASE_OPTIONS,
        "format": "bestaudio/best",  # 優先下載最高音質純音訊，若無則退回最佳可用格式
        "outtmpl": str(TEMP_DIR / f"{unique_prefix}_%(id)s.%(ext)s"),  # 輸出檔名樣板
        "overwrites": True,  # 若同名檔案存在則覆蓋
        "match_filter": _reject_live,  # 過濾進行中的直播
    }

    with yt_dlp.YoutubeDL(dl_opts) as ydl:
        info = ydl.extract_info(target_url, download=True)
        if not info:
            raise ValueError("無法取得音樂資訊")

        # 若結果仍包在 entries 中，取出第一筆非空項目
        if "entries" in info:
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                raise ValueError("找不到符合的影片")
            info = entries[0]

        if info.get("is_live"):
            raise ValueError("不支援播放進行中的直播")

        # 優先從 requested_downloads 取得實際落盤路徑，否則依樣板推算檔名
        requested = info.get("requested_downloads") or []
        if requested and requested[0].get("filepath"):
            filepath = Path(requested[0]["filepath"])
        else:
            filepath = Path(ydl.prepare_filename(info))

    # 最後確認檔案確實已下載至磁碟
    if not filepath.exists():
        raise ValueError("音訊下載失敗，找不到暫存檔案")

    return {
        "filepath": filepath,
        "title": info.get("title") or "未知曲目",
        "webpage_url": info.get("webpage_url") or target_url,
    }


def _cleanup_stale_temp_files() -> None:
    """啟動時清掉上次異常中斷可能殘留的暫存音訊檔"""
    if not TEMP_DIR.exists():
        return
    for item in TEMP_DIR.iterdir():
        if item.is_file():
            try:
                item.unlink(missing_ok=True)
            except OSError:
                # 若個別檔案無法刪除（例如仍被鎖定），直接略過不影響啟動
                pass


class Music(commands.Cog):
    """Discord 音樂播放功能的 Cog 類別，管理各伺服器的語音連線、佇列與指令"""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # 載入 Cog 時清理先前殘留的暫存音訊檔
        _cleanup_stale_temp_files()
        # 每個伺服器各自的播放清單（Python list，索引就是 0, 1, 2, ...）
        self.queues: dict[int, list[dict[str, str]]] = {}
        # 每個伺服器目前正在播放的歌曲資訊
        self.current: dict[int, dict[str, str] | None] = {}
        # 記住各伺服器最後操作音樂指令的文字頻道，自動播下一首時可在這裡發通知
        self.text_channels: dict[int, discord.abc.Messageable] = {}
        # 播放序號權杖：每次主動切歌或離開時遞增，避免舊歌的 after 回呼或過期下載誤觸自動播下一首
        self._play_tokens: dict[int, int] = {}

    def get_queue(self, guild_id: int) -> list[dict[str, str]]:
        """取得指定伺服器的播放清單，若尚未建立則初始化為空 list"""
        return self.queues.setdefault(guild_id, [])

    def _bump_token(self, guild_id: int) -> int:
        """遞增並回傳指定伺服器的播放權杖，使先前尚未完成的播放任務或回呼失效"""
        token = self._play_tokens.get(guild_id, 0) + 1
        self._play_tokens[guild_id] = token
        return token

    def _check_channel_permissions(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel,
        *,
        need_connect: bool = True,
    ) -> str | None:
        """檢查 Bot 在目標語音頻道是否具備連線與發言權限；缺少時回傳錯誤訊息，否則回傳 None"""
        bot_member = guild.me
        if bot_member is None:
            return "無法取得 Bot 的伺服器成員資料。"

        permissions = channel.permissions_for(bot_member)
        missing = []
        if need_connect and not permissions.connect:
            missing.append("連線")
        if not permissions.speak:
            missing.append("發言")
        if missing:
            return f"Bot 在 {channel.mention} 缺少「{'」和「'.join(missing)}」權限。"
        return None

    def _resolve_voice_target(
        self, interaction: discord.Interaction
    ) -> tuple[discord.VoiceChannel | None, str | None]:
        """決定要播放的語音頻道並檢查權限；Bot 已連線則沿用原頻道，否則加入使用者所在頻道"""
        guild = interaction.guild
        vc = guild.voice_client
        # 若 Bot 已經在某個語音頻道內，沿用該頻道並僅檢查發言權限
        if vc is not None and vc.is_connected():
            err = self._check_channel_permissions(guild, vc.channel, need_connect=False)
            return (None, err) if err else (vc.channel, None)

        # Bot 尚未連線時，確認發起指令的使用者是否正身處語音頻道
        if (
            not isinstance(interaction.user, discord.Member)
            or interaction.user.voice is None
            or interaction.user.voice.channel is None
        ):
            return None, "請先加入語音頻道，或先使用 `/connect` 讓 Bot 加入語音房！"

        # 檢查 Bot 在使用者所在語音頻道的連線與發言權限
        channel = interaction.user.voice.channel
        err = self._check_channel_permissions(guild, channel, need_connect=True)
        return (None, err) if err else (channel, None)

    async def _send_notice(self, guild_id: int, message: str) -> None:
        """向已記錄的文字頻道發送狀態通知（自動播下一首或錯誤提示）"""
        channel = self.text_channels.get(guild_id)
        if channel is None:
            return
        try:
            await channel.send(message)
        except discord.HTTPException:
            logger.warning("Failed to send music notice in guild %s", guild_id)

    def _start_audio(
        self,
        guild: discord.Guild,
        vc: discord.VoiceClient,
        audio: dict,
        display_link: str,
        token: int,
    ) -> None:
        """建立音訊來源並啟動語音播放，同時註冊播畢後的非同步回呼"""
        source = TempFileAudio(audio["filepath"], options=FFMPEG_OPTIONS["options"])
        try:
            # 更新目前正在播放的曲目資訊
            self.current[guild.id] = {
                "title": audio["title"],
                "link": display_link,
                "webpage_url": audio["webpage_url"],
            }

            # 若目前仍有歌曲在播放或暫停中，先停止它再啟動新音訊
            if vc.is_playing() or vc.is_paused():
                vc.stop()

            loop = asyncio.get_running_loop()

            # after 回呼會在語音播放背景執行緒中觸發，因此必須透過 call_soon_threadsafe 排程回主事件迴圈
            def after_playback(error: Exception | None):
                if error is not None:
                    logger.error("Music playback failed: %s", error)
                loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(self._on_track_end(guild, token, error))
                )

            vc.play(source, after=after_playback)
        except Exception:
            # 若啟動播放過程出錯，立即清理音訊來源以釋放行程並刪除暫存檔
            source.cleanup()
            raise

    async def _on_track_end(
        self, guild: discord.Guild, expected_token: int, error: Exception | None
    ) -> None:
        """單曲播放結束後的處理流程：檢查權杖並依序從播放清單自動續播下一首"""
        if error is not None:
            await self._send_notice(guild.id, f"播放時發生錯誤：{error}")

        # 若 token 已變更，表示是被 /play、/next、/disconnect 主動中斷，不自動播下一首
        if self._play_tokens.get(guild.id) != expected_token:
            return

        # 清空目前播放狀態並檢查語音連線是否仍存在
        self.current[guild.id] = None
        vc = guild.voice_client
        if vc is None or not vc.is_connected():
            return

        queue = self.get_queue(guild.id)
        while queue:
            track = queue.pop(0)
            # 為即將開始的下一首發放新 token，防止下載期間其他操作介入造成重複播放
            new_token = self._bump_token(guild.id)
            try:
                # 在背景執行緒下載音訊，避免阻塞 Discord 心跳與事件迴圈
                audio = await asyncio.to_thread(download_audio, track["webpage_url"])
            except Exception as e:
                await self._send_notice(guild.id, f"播放失敗（{track['title']}）：{e}")
                # 若下載失敗期間有新的手動操作介入，立即中止續播迴圈
                if self._play_tokens.get(guild.id) != new_token:
                    return
                continue

            # 下載完成後再次確認 token 未被新操作覆蓋，否則刪除剛下載的暫存檔並退出
            if self._play_tokens.get(guild.id) != new_token:
                await asyncio.to_thread(_safe_unlink, audio["filepath"])
                return

            # 下載期間若 Bot 已離開語音頻道，刪除暫存檔並退出
            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                await asyncio.to_thread(_safe_unlink, audio["filepath"])
                return

            self._start_audio(guild, vc, audio, track["link"], new_token)
            await self._send_notice(
                guild.id, f"正在播放下一首：{audio['title']}\n連結：{track['link']}"
            )
            return

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """監聽成員語音狀態異動：當 Bot 被踢出或手動移出語音房時清理播放狀態"""
        if self.bot.user and member.id == self.bot.user.id:
            if before.channel is not None and after.channel is None:
                self._bump_token(member.guild.id)
                self.current[member.guild.id] = None

    # ==================== 指令 ====================

    @app_commands.command(name="connect", description="加入指定的語音房")
    @app_commands.guild_only()  # 僅限伺服器內使用，不開放私訊
    @app_commands.rename(channel="語音房")  # 將斜線指令顯示的參數名稱改為中文
    @app_commands.describe(channel="選擇要加入的語音頻道")
    async def connect(
        self, interaction: discord.Interaction, channel: discord.VoiceChannel
    ) -> None:
        """讓 Bot 加入或移動至使用者指定的語音頻道"""
        err = self._check_channel_permissions(interaction.guild, channel, need_connect=True)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return

        # 延遲回應，避免連線語音頻道耗時超過 Discord 3 秒互動逾時限制
        await interaction.response.defer()

        try:
            vc = interaction.guild.voice_client
            if vc and vc.channel == channel:
                await interaction.followup.send(f"我已經在 {channel.mention} 了")
                return

            if vc is None:
                await channel.connect()
            else:
                await vc.move_to(channel)

            await interaction.followup.send(f"已加入 {channel.mention}")
        except Exception as e:
            await interaction.followup.send(f"加入失敗：{e}")

    @app_commands.command(name="play", description="播放音樂")
    @app_commands.guild_only()
    @app_commands.describe(link="輸入音樂網址或歌名（不填則繼續播放或播放清單）")
    async def play(
        self, interaction: discord.Interaction, link: str | None = None
    ) -> None:
        """播放指定音樂、恢復暫停中的歌曲，或從播放清單第 0 首開始播放"""
        guild = interaction.guild
        vc = guild.voice_client

        # 情況 1：沒有填 link
        if link is None:
            # 暫停中 → 直接繼續播放
            if vc and vc.is_paused():
                vc.resume()
                current = self.current.get(guild.id)
                title_info = f"：{current['title']}" if current else ""
                await interaction.response.send_message(f"繼續播放{title_info}")
                return

            # 已在播放中 → 提示使用者操作方式
            if vc and vc.is_playing():
                await interaction.response.send_message(
                    "目前正在播放中，若要切換歌曲請輸入連結，或用 `/add` 加入清單。",
                    ephemeral=True,
                )
                return

            # 沒在播放 → 從播放清單第 0 首開始播
            queue = self.get_queue(guild.id)
            if not queue:
                await interaction.response.send_message(
                    "請輸入音樂網址或歌名，或先使用 `/add` 加入播放清單！",
                    ephemeral=True,
                )
                return

            target_channel, err = self._resolve_voice_target(interaction)
            if err:
                await interaction.response.send_message(err, ephemeral=True)
                return

            await interaction.response.defer()
            self.text_channels[guild.id] = interaction.channel
            track = queue.pop(0)
            token = self._bump_token(guild.id)
            audio = None

            try:
                vc = guild.voice_client
                if vc is None:
                    vc = await target_channel.connect()

                audio = await asyncio.to_thread(download_audio, track["webpage_url"])
                # 若下載期間已被其他播放或離開指令取代，清理暫存檔並取消此次播放
                if self._play_tokens.get(guild.id) != token:
                    await asyncio.to_thread(_safe_unlink, audio["filepath"])
                    await interaction.followup.send("播放已取消")
                    return

                # 確認下載完成時 Bot 仍在語音頻道內
                vc = guild.voice_client
                if vc is None or not vc.is_connected():
                    await asyncio.to_thread(_safe_unlink, audio["filepath"])
                    await interaction.followup.send("Bot 已離開語音頻道")
                    return

                self._start_audio(guild, vc, audio, track["link"], token)
                audio = None  # 已交由 TempFileAudio 接管刪除，避免 except 重複清理
                await interaction.followup.send(
                    f"正在播放：{self.current[guild.id]['title']}\n連結：{track['link']}"
                )
            except Exception as e:
                # 若在交給 TempFileAudio 之前發生例外且檔案已下載，手動刪除暫存檔
                if audio is not None:
                    await asyncio.to_thread(_safe_unlink, audio["filepath"])
                await interaction.followup.send(f"播放失敗：{e}")
            return

        # 情況 2：有填 link → 直接下載並播放該首（會直接切斷目前播放中的歌曲）
        target_channel, err = self._resolve_voice_target(interaction)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return

        await interaction.response.defer()
        self.text_channels[guild.id] = interaction.channel
        audio = None

        try:
            vc = guild.voice_client
            if vc is None:
                vc = await target_channel.connect()

            audio = await asyncio.to_thread(download_audio, link)

            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                await asyncio.to_thread(_safe_unlink, audio["filepath"])
                await interaction.followup.send("Bot 已離開語音頻道")
                return

            # 在啟動前遞增 token，使舊歌曲被 stop 後不會觸發自動續播
            token = self._bump_token(guild.id)
            self._start_audio(guild, vc, audio, link, token)
            audio = None  # 已交由 TempFileAudio 接管刪除
            await interaction.followup.send(
                f"正在播放：{self.current[guild.id]['title']}\n連結：{link}"
            )
        except Exception as e:
            if audio is not None:
                await asyncio.to_thread(_safe_unlink, audio["filepath"])
            await interaction.followup.send(f"播放失敗：{e}")

    @app_commands.command(name="pause", description="暫停播放音樂")
    @app_commands.guild_only()
    async def pause(self, interaction: discord.Interaction) -> None:
        """暫停目前正在播放的音訊"""
        vc = interaction.guild.voice_client
        if vc and vc.is_playing():
            vc.pause()
            await interaction.response.send_message("已暫停播放（輸入 `/play` 可繼續播放）")
        elif vc and vc.is_paused():
            await interaction.response.send_message(
                "目前已經是暫停狀態（輸入 `/play` 可繼續播放）", ephemeral=True
            )
        else:
            await interaction.response.send_message("目前沒有正在播放的音樂", ephemeral=True)

    @app_commands.command(name="next", description="播放下一首音樂")
    @app_commands.guild_only()
    async def next_song(self, interaction: discord.Interaction) -> None:
        """跳過目前歌曲並播放佇列中的下一首；若佇列為空則停止目前播放"""
        guild = interaction.guild
        queue = self.get_queue(guild.id)

        # 清單為空時，若正在播放或暫停中則直接停止
        if not queue:
            vc = guild.voice_client
            if vc and (vc.is_playing() or vc.is_paused()):
                self._bump_token(guild.id)
                vc.stop()
                self.current[guild.id] = None
                await interaction.response.send_message("已停止目前歌曲，播放清單已經沒有下一首了")
            else:
                await interaction.response.send_message("播放清單裡沒有下一首歌", ephemeral=True)
            return

        target_channel, err = self._resolve_voice_target(interaction)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return

        await interaction.response.defer()
        self.text_channels[guild.id] = interaction.channel
        track = queue.pop(0)
        token = self._bump_token(guild.id)
        audio = None

        try:
            vc = guild.voice_client
            if vc is None:
                vc = await target_channel.connect()

            audio = await asyncio.to_thread(download_audio, track["webpage_url"])
            if self._play_tokens.get(guild.id) != token:
                await asyncio.to_thread(_safe_unlink, audio["filepath"])
                await interaction.followup.send("播放已取消")
                return

            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                await asyncio.to_thread(_safe_unlink, audio["filepath"])
                await interaction.followup.send("Bot 已離開語音頻道")
                return

            self._start_audio(guild, vc, audio, track["link"], token)
            audio = None  # 已交由 TempFileAudio 接管刪除
            await interaction.followup.send(
                f"正在播放下一首：{self.current[guild.id]['title']}\n連結：{track['link']}"
            )
        except Exception as e:
            if audio is not None:
                await asyncio.to_thread(_safe_unlink, audio["filepath"])
            await interaction.followup.send(f"播放失敗：{e}")

    @app_commands.command(name="add", description="加入音樂到播放清單中")
    @app_commands.guild_only()
    @app_commands.describe(link="輸入要加入播放清單的音樂網址或歌名")
    async def add(self, interaction: discord.Interaction, link: str) -> None:
        """解析曲目資訊並加入該伺服器的播放清單尾端（不立即下載音訊檔）"""
        await interaction.response.defer()

        try:
            # 在背景執行緒進行網路解析，避免阻塞事件迴圈
            track = await asyncio.to_thread(resolve_track, link)
            queue = self.get_queue(interaction.guild.id)
            queue.append(
                {
                    "title": track["title"],  # 顯示用的歌曲標題
                    "link": link,  # 保留使用者原始輸入內容以便顯示
                    "webpage_url": track["webpage_url"],  # 實際下載用的標準網址
                }
            )
            index = len(queue) - 1
            await interaction.followup.send(
                f"已加入播放清單（編號 `{index}`）：{track['title']}\n連結：{link}"
            )
        except Exception as e:
            await interaction.followup.send(f"加入失敗：{e}")

    @app_commands.command(name="musiclist", description="顯示播放清單")
    @app_commands.guild_only()
    async def musiclist(self, interaction: discord.Interaction) -> None:
        """顯示目前正在播放的歌曲與待播清單（索引從 0 開始）"""
        guild_id = interaction.guild.id
        current = self.current.get(guild_id)
        queue = self.get_queue(guild_id)

        lines: list[str] = []
        if current:
            lines.append(f"**目前播放：** {current['title']}")
        else:
            lines.append("**目前播放：** 無")

        if not queue:
            lines.append("\n播放清單目前是空的")
        else:
            lines.append(f"\n**播放清單（共 {len(queue)} 首）：**")
            for i, track in enumerate(queue):
                line = f"`{i}.` {track['title']}"
                # 控制總字數不超過 1900 字元，預留空間避免超過 Discord 單則訊息 2000 字上限
                if sum(len(x) + 1 for x in lines) + len(line) > 1900:
                    remaining = len(queue) - i
                    lines.append(f"...還有 {remaining} 首")
                    break
                lines.append(line)

        await interaction.response.send_message("\n".join(lines))

    @app_commands.command(name="delmusic", description="從播放清單刪除指定編號的音樂")
    @app_commands.guild_only()
    @app_commands.describe(index="要刪除的歌曲編號（從 0 開始，例如 0, 1, 2...）")
    async def delmusic(
        self,
        interaction: discord.Interaction,
        index: app_commands.Range[int, 0, None],  # 限制斜線指令參數為大於等於 0 的整數
    ) -> None:
        """依指定索引編號從播放清單移除歌曲"""
        queue = self.get_queue(interaction.guild.id)
        if not queue:
            await interaction.response.send_message("播放清單目前是空的", ephemeral=True)
            return

        if index < 0 or index >= len(queue):
            await interaction.response.send_message(
                f"編號超出範圍！目前可輸入 `0` 到 `{len(queue) - 1}`",
                ephemeral=True,
            )
            return

        removed = queue.pop(index)
        await interaction.response.send_message(
            f"已刪除編號 `{index}`：{removed['title']}"
        )

    @app_commands.command(name="disconnect", description="離開語音房")
    @app_commands.guild_only()
    async def disconnect(self, interaction: discord.Interaction) -> None:
        """中斷目前播放並讓 Bot 離開語音頻道"""
        guild_id = interaction.guild.id
        vc = interaction.guild.voice_client
        if vc:
            # 先遞增 token 再斷線，防止斷線觸發的播放結束回呼嘗試自動播下一首
            self._bump_token(guild_id)
            self.current[guild_id] = None
            await vc.disconnect()
            await interaction.response.send_message("已離開語音頻道")
        else:
            await interaction.response.send_message("我不在語音頻道裡", ephemeral=True)


# main.py 執行 load_extension("cogs.music") 時會呼叫這個函式以註冊 Cog
async def setup(bot: commands.Bot):
    await bot.add_cog(Music(bot))