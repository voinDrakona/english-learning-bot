import asyncio
import hashlib
import json
import sys
from pathlib import Path

from english_bot.domain import UserError, normalize, phrase_pattern
from english_bot.services.processes import inside, run_process

# Piper accepts raw IPA blocks. These are local, fixed pronunciations, not commands.
IPA = {
    "read_present": ("read", "ɹˈiːd"),
    "read_past": ("read", "ɹˈɛd"),
    "record_noun": ("record", "ɹˈɛkɚd"),
    "record_verb": ("record", "ɹɪkˈɔːɹd"),
}
# Without verified stress/context information, do not guess an isolated heteronym.
AMBIGUOUS = {
    "lead",
    "tear",
    "wind",
    "live",
    "close",
    "bow",
    "row",
    "bass",
    "minute",
    "object",
    "present",
    "produce",
    "refuse",
    "desert",
    "content",
    "wound",
    "use",
}


def speech_text(card, target):
    text = card.expression if target == "word" else card.example_en
    if target == "word" and normalize(text) in AMBIGUOUS:
        raise UserError("У этого слова несколько вариантов произношения. Послушайте его в примере.")
    # Never interpret user/model bracket strings as raw phonemes.
    text = text.replace("[[", "").replace("]]", "")
    if card.pronunciation_hint in IPA:
        word, ipa = IPA[card.pronunciation_hint]
        text = phrase_pattern(word).sub(lambda _: "[[" + ipa + "]]", text)
    return text


class SpeechService:
    def __init__(self, repo, config):
        self.repo, self.config = repo, config
        self.lock = asyncio.Lock()
        self.worker = None
        self.folder = config.data_dir.resolve() / "audio"
        self.folder.mkdir(parents=True, exist_ok=True)

    async def _stop_worker(self):
        if self.worker and self.worker.returncode is None:
            self.worker.kill()
            await self.worker.wait()
        self.worker = None

    async def close(self):
        await self._stop_worker()

    async def warmup(self):
        if not self.config.piper_model.is_file():
            return False
        async with self.lock:
            try:
                async with asyncio.timeout(self.config.tts_timeout):
                    await self._start_worker()
                return True
            except (TimeoutError, OSError, UserError):
                await self._stop_worker()
                return False

    async def _start_worker(self):
        if self.worker and self.worker.returncode is None:
            return
        self.worker = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "english_bot.tts_worker",
            str(self.config.piper_model.resolve()),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        reply = await self.worker.stdout.readline()
        if reply != b'{"ready": true}\n':
            raise UserError("Локальная модель озвучки недоступна. Попробуйте позже.")

    async def get_pronunciation(self, user_id, card_id, target):
        if target not in {"word", "example"}:
            raise UserError("Выберите слово или пример для озвучки.")
        card = await self.repo.get_card(user_id, card_id)
        text = speech_text(card, target)
        # Cache identity includes voice, meaning, text and explicit pronunciation.
        model = self.config.piper_model.resolve()
        model_stamp = str(model.stat().st_mtime_ns) if model.exists() else "missing"
        key = hashlib.sha256(
            json.dumps(
                [
                    str(model),
                    model_stamp,
                    card.expression,
                    card.translation_ru,
                    card.pronunciation_hint,
                    text,
                ],
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        cached = await self.repo.get_audio(user_id, card_id, target, key)
        if cached:
            path = inside(self.folder, Path(cached))
            if path.is_file():
                return path
        if not model.is_file():
            raise UserError("Локальная модель голоса пока не установлена. Текст карточки доступен.")
        # Include the wait for the single TTS worker in the total deadline.
        wav = None
        try:
            async with asyncio.timeout(self.config.tts_timeout):
                async with self.lock:
                    try:
                        path = self.folder / (key + ".ogg")
                        if not path.is_file():
                            await self._start_worker()
                            wav = self.folder / (key + ".wav")
                            request = (
                                json.dumps(
                                    {"text": text, "path": str(wav)}, ensure_ascii=False
                                ).encode()
                                + b"\n"
                            )
                            self.worker.stdin.write(request)
                            await self.worker.stdin.drain()
                            reply = await self.worker.stdout.readline()
                            if reply != b'{"ok": true}\n':
                                raise UserError(
                                    "Не удалось создать произношение. Текст доступен; попробуйте позже."
                                )
                            tmp = path.with_suffix(".tmp.ogg")
                            try:
                                await run_process(
                                    "ffmpeg",
                                    "-nostdin",
                                    "-y",
                                    "-loglevel",
                                    "error",
                                    "-i",
                                    str(wav),
                                    "-c:a",
                                    "libopus",
                                    "-b:a",
                                    "32k",
                                    "-ac",
                                    "1",
                                    str(tmp),
                                    timeout=self.config.tts_timeout,
                                )
                                tmp.replace(path)
                            finally:
                                tmp.unlink(missing_ok=True)
                        await self.repo.save_audio(
                            user_id,
                            card_id,
                            target,
                            card.expression if target == "word" else card.example_en,
                            path,
                            card.revision,
                            cache_key=key,
                        )
                        return path
                    except BaseException:
                        # Cancellation must not leave a half-written file or a stale
                        # reply in the protocol stream for the next caller.
                        await self._stop_worker()
                        raise
        except TimeoutError:
            # Killing a worker is safe only while holding the lock. A timed-out waiter
            # must not terminate another user's active synthesis.
            raise UserError("Озвучка сейчас занята. Текст доступен; попробуйте позже.") from None
        finally:
            if wav:
                wav.unlink(missing_ok=True)
